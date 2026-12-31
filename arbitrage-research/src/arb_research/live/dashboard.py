from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import errno
import os
import socket
import sqlite3
from pathlib import Path
import threading
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from .dashboard_assets import dashboard_asset
from .legacy_pair_cache import LegacyPairCache
from .analysis_process import AnalysisProcess
from .paper_analytics import PaperAnalyticsObserver
from .paper_quality import PaperQualityObserver
from .candidates.rulebook import build_rulebook
from .strategy_export import export_strategy
from .reconciliation.service import LiveComparisonObserver
from .reconciliation import client_http
from .reconciliation.client_view import ClientComparison
from .data_hub.service import DataHub
from .data_hub import http as data_hub_http
from .strategy_family_index import StrategyFamilyIndex


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def load_gate_dashboard_state(state_path: Path | None) -> dict[str, Any] | None:
    if state_path is None or not state_path.exists():
        return None
    try:
        state = json.loads(state_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    runtime_path = state_path.with_name("runtime.json")
    try:
        runtime = json.loads(runtime_path.read_text()) if runtime_path.exists() else {}
    except (OSError, json.JSONDecodeError):
        runtime = {}
    signals = runtime.get("signals", {}) if isinstance(runtime.get("signals", {}), dict) else {}
    settled = runtime.get("settled", {}) if isinstance(runtime.get("settled", {}), dict) else {}
    events = [*signals.values(), *settled.values()]
    events.sort(key=lambda item: int(item.get("receivedTimeUs", 0)))
    state["recentPaperEvents"] = events[-50:]
    stats = dict(state.get("paperStats") or {})
    stats["openPositions"] = sum(1 for key in signals if key not in settled)
    state["paperStats"] = stats
    stats_by_outcome: dict[str, dict[str, Any]] = {}
    for outcome in ("UP", "DOWN"):
        outcome_signals = {
            key: value for key, value in signals.items()
            if value.get("outcome") == outcome
        }
        outcome_settlements = {
            key: value for key, value in settled.items()
            if value.get("outcome") == outcome
        }
        wins = sum(1 for value in outcome_settlements.values() if value.get("won") is True)
        closed = len(outcome_settlements)
        stats_by_outcome[outcome] = {
            "signals": len(outcome_signals),
            "openPositions": sum(1 for key in outcome_signals if key not in outcome_settlements),
            "closedTrades": closed,
            "wins": wins,
            "losses": closed - wins,
            "winRate": wins / closed if closed else None,
            "grossPnlPerShareTotal": sum(
                float(value.get("grossPnlPerShare", 0))
                for value in outcome_settlements.values()
            ),
        }
    state["paperStatsByOutcome"] = stats_by_outcome
    return state


class DashboardServer:
    def __init__(
        self,
        state_provider: Callable[[], dict[str, Any]],
        host: str = "127.0.0.1",
        port: int = 8765,
        gate_state_path: Path | None = None,
        inventory_journal: Path | None = None,
        legacy_journal: Path | None = None,
        paper_journals: dict[str, Path] | None = None,
        data_dir: Path | None = None,
        audit_reports_dir: Path | None = None,
        combination_sources: list[dict[str, Any]] | None = None,
        data_root: Path | None = None,
        view_provider=None,
        health_provider=None,
        execution_health_provider=None,
        isolate_analysis=False,
        candle_manager=None,
        inventory_engine=None,
        strategy_family_source: Path | None = None,
    ) -> None:
        self.state_provider = state_provider
        self.candle_manager = candle_manager
        from .ladder_lab.service import Lab
        self.ladder_lab = Lab(Path(data_dir) if data_dir else None, candle_manager)
        from .ladder_lab.funnel import Funnel
        self.funnel = Funnel(self.ladder_lab, inventory_engine, health_provider)
        self.view_provider = view_provider
        self.health_provider = health_provider
        self.traffic_root = data_root
        self.execution_health_provider = execution_health_provider
        self._gate_cache = None
        self._gate_loaded_at = 0
        self._gate_lock = threading.Lock()
        self.host = host
        self.port = port
        self.gate_state_path = gate_state_path
        # Built once for display; no extra per-tick work or journal changes.
        self._inventory_rules = json.dumps(build_rulebook(), ensure_ascii=False).encode()
        self.source_labels = {'legacy': '原策略', 'inventory': '原有81个候选策略'}
        for config in combination_sources or []:
            source = config.get('source')
            if not isinstance(source, str) or not source or source == 't121-v1' or source in self.source_labels:
                raise ValueError('组合观察来源必须唯一，且不能覆盖原有策略')
            self.source_labels[source] = config.get('label', source)
        self.account_process = AnalysisProcess() if isolate_analysis else None
        sources = dict(paper_journals or {})
        if inventory_journal is not None:
            sources["inventory"] = inventory_journal
        if legacy_journal is not None:
            sources["legacy"] = legacy_journal
        # Sources are supplied by the launcher, never resolved from URL paths.
        self.paper_analytics = {source: (self.account_process.register(source, path) if self.account_process
                                        else PaperAnalyticsObserver(path, source)) for source, path in sources.items()}
        self.paper_quality = PaperQualityObserver(data_dir, audit_reports_dir)
        self.live_comparison = LiveComparisonObserver(data_dir, sources)
        self.client_comparison = ClientComparison(data_dir, sources, candle_manager=candle_manager)
        self.execution_diagnostics_path = Path(data_dir) / 'execution_diagnostics/diagnostics.sqlite3' if data_dir else None
        # Strategy-family filtering is a read model of the same paper journals
        # used by the strategy pages.  A historical research CSV is accepted
        # only by explicit offline callers/tests, never by the live dashboard.
        self.strategy_family_index = StrategyFamilyIndex(
            data_dir, strategy_family_source, paper_journals=sources)
        from .candidates import inventory as inventory_definitions, engine as legacy_definitions
        from .partner_service import PartnerService
        partner_sources = list(combination_sources or [])
        if inventory_journal is not None:
            partner_sources.insert(0,dict(source='inventory',journal=inventory_journal,
                fingerprint=inventory_definitions.FINGERPRINT,definitions=inventory_definitions.REGISTRY['strategies']))
        self.partners = PartnerService(data_dir,partner_sources,getattr(candle_manager,'candle',None))
        self.legacy_cache = LegacyPairCache(data_dir, partner_sources)
        self.data_hub = DataHub(data_dir, data_root, contexts=[dict(
            kind="strategy-definitions", scope="current-at-export; match historical fingerprints before reuse",
            inventory=json.loads(self._inventory_rules), inventoryDefinitions=dict(
                fingerprint=inventory_definitions.FINGERPRINT, model=inventory_definitions.MODEL,
                registry=inventory_definitions.REGISTRY), legacyDefinitions=[
                    dict(fingerprint=legacy_definitions.FINGERPRINT, model=legacy_definitions.MODEL),
                    dict(fingerprint=legacy_definitions.LEGACY_FINGERPRINT, model=legacy_definitions.LEGACY_MODEL)], batches=[
                {key: config[key] for key in ("source", "label", "definitions", "fingerprint") if key in config}
                for config in combination_sources or []])])
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self, startup=None) -> None:
        provider = self.state_provider
        gate_state_path = self.gate_state_path
        inventory_rules = self._inventory_rules
        analytics = self.paper_analytics
        quality = self.paper_quality
        comparison = self.live_comparison
        data_hub = self.data_hub
        view_provider = self.view_provider
        health_provider = self.health_provider
        def scoped_state(view="overview", source="inventory"):
            return view_provider(view, source) if view_provider is not None else provider()
        dashboard = self
        allowed_host = self.host

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract.
                if self.path == '/api/startup':
                    self._send(b'{"ready":true}', 'application/json')
                    return
                url = urlsplit(self.path)
                if url.path == '/api/funnel':
                    if not self._local_request():
                        return
                    try:
                        args = parse_qs(url.query, max_num_fields=6)
                        payload = dashboard.funnel.listing({k:v[0] for k,v in args.items()})
                        self._send(json.dumps(payload,ensure_ascii=False,allow_nan=False).encode(), 'application/json')
                    except (ValueError,TypeError) as exc:
                        self._send(json.dumps(dict(error=str(exc))).encode(), 'application/json',400)
                    except (OSError,sqlite3.Error):
                        self._send(json.dumps(dict(error='漏斗配置暂不可读，请检查数据目录')).encode(), 'application/json',503)
                    return
                if url.path == '/api/ladder-lab':
                    if not self._local_request():
                        return
                    try:
                        args = parse_qs(url.query, max_num_fields=2)
                        payload = dashboard.ladder_lab.request({k:v[0] for k,v in args.items()})
                        self._send(json.dumps(payload,allow_nan=False).encode(), 'application/json')
                    except ValueError as exc:
                        self._send(json.dumps(dict(error=str(exc))).encode(), 'application/json',400)
                    return
                if url.path == '/api/partners/legacy':
                    if self._local_request():
                        ids = {c['source']: [s['id'] for s in c['definitions']] for c in dashboard.partners.configs}
                        self._send(json.dumps(ids).encode(), 'application/json')
                    return
                if url.path == '/api/partners':
                    if not self._local_request():
                        return
                    try:
                        args = parse_qs(url.query,max_num_fields=12)
                        if any(len(v)!=1 for v in args.values()):
                            raise ValueError('参数重复')
                        result = dashboard.partners.query({k:v[0] for k,v in args.items()})
                        self._send(json.dumps(result,ensure_ascii=False,allow_nan=False).encode(),'application/json')
                    except (ValueError,TypeError) as exc:
                        self._send(json.dumps(dict(error=str(exc)),ensure_ascii=False).encode(),'application/json',400)
                    return
                if url.path == '/api/t121':
                    if not self._local_request():
                        return
                    try:
                        from .candidates.candle_view import query
                        args = parse_qs(url.query,max_num_fields=12)
                        if any(len(v)!=1 for v in args.values()):
                            raise ValueError('参数重复')
                        payload, filename = query(dashboard.candle_manager,{k:v[0] for k,v in args.items()})
                    except (ValueError,TypeError,KeyError) as exc:
                        self._send(json.dumps(dict(error=str(exc)),ensure_ascii=False).encode(),'application/json',400)
                        return
                    headers = {'Content-Disposition':f'attachment; filename="{filename}"'} if filename else {}
                    self._send(json.dumps(payload,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode(),
                               'application/json; charset=utf-8',headers=headers)
                    return
                if url.path == "/api/strategy-families":
                    args = parse_qs(url.query, keep_blank_values=True, max_num_fields=24)
                    allowed = {"page", "pageSize", "search", "sort", "groupMode", "category", "minTrades", "minWinRate", "bothDelayOnly", "paperSource"}
                    if set(args) - allowed or any(len(values) != 1 for values in args.values()):
                        self._send(json.dumps({"error": "策略族筛选参数无效"}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    value = lambda key, default="": args.get(key, [default])[0]
                    try:
                        dashboard.strategy_family_index.ensure()
                        if dashboard.strategy_family_index.status().get("status") != "ready":
                            payload = {"ready": False, "rows": [], "total": 0, "page": 1, "pageSize": int(value("pageSize", "30") or 30),
                                       "totalPages": 0, "index": dashboard.strategy_family_index.status()}
                        else:
                            payload = dashboard.strategy_family_index.families(
                                page=int(value("page", "1") or 1), page_size=int(value("pageSize", "30") or 30),
                                search=value("search"), sort=value("sort", "variants"), group_mode=value("groupMode", "mirror"),
                                category=value("category"), minTrades=value("minTrades"), minWinRate=value("minWinRate"),
                                bothDelayOnly=value("bothDelayOnly", "1"), paperSource=value("paperSource"))
                    except (ValueError, RuntimeError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
                    return
                if url.path.startswith("/api/strategy-family/"):
                    family_id = unquote(url.path.removeprefix("/api/strategy-family/")).strip()
                    args = parse_qs(url.query, keep_blank_values=True, max_num_fields=24)
                    allowed = {"page", "pageSize", "groupMode", "category", "minTrades", "minWinRate", "bothDelayOnly", "includeFailed", "paperSource"}
                    if not family_id or set(args) - allowed or any(len(values) != 1 for values in args.values()):
                        self._send(json.dumps({"error": "策略族详情参数无效"}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    value = lambda key, default="": args.get(key, [default])[0]
                    try:
                        dashboard.strategy_family_index.ensure()
                        if dashboard.strategy_family_index.status().get("status") != "ready":
                            payload = {"ready": False, "familyId": family_id, "variants": [],
                                       "total": 0, "page": 1, "pageSize": int(value("pageSize", "30") or 30),
                                       "totalPages": 0, "index": dashboard.strategy_family_index.status()}
                        else:
                            payload = dashboard.strategy_family_index.family(
                                family_id, page=int(value("page", "1") or 1), page_size=int(value("pageSize", "30") or 30),
                                group_mode=value("groupMode", "mirror"), include_failed=value("includeFailed", "1") != "0",
                                category=value("category"), minTrades=value("minTrades"), minWinRate=value("minWinRate"),
                                bothDelayOnly=value("bothDelayOnly", "1"), paperSource=value("paperSource"))
                    except (ValueError, RuntimeError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
                    return
                if url.path == '/api/paper-entries':
                    if not self._local_request():
                        return
                    try:
                        from .entry_records import query_entries
                        args = parse_qs(url.query, max_num_fields=7, keep_blank_values=True)
                        if set(args) - {'source', 'account', 'date', 'minute', 'status', 'group', 'page'} or any(len(v) != 1 for v in args.values()):
                            raise ValueError('入场记录参数无效')
                        path = dashboard.execution_diagnostics_path
                        if path and (path.is_symlink() or path.parent.is_symlink()):
                            raise ValueError('诊断路径不能是符号链接')
                        params = {k: v[0] for k, v in args.items()}
                        params['page'] = int(params.get('page', 1))
                        if not {'source', 'account'} <= params.keys():
                            raise ValueError('请选择本机纸上账户')
                        payload = query_entries(path, **params)
                        if dashboard.execution_health_provider is not None:
                            payload['health'] = dashboard.execution_health_provider()
                        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
                    except (ValueError, TypeError) as exc:
                        self._send(json.dumps(dict(error=str(exc))).encode(), 'application/json', 400)
                        return
                    except Exception:
                        self._send(b'{"error":"Entry index unavailable"}', 'application/json', 503)
                        return
                    self._send(body, 'application/json')
                    return
                if url.path == '/api/execution-diagnostics':
                    if not self._local_request():
                        return
                    try:
                        from ..execution_telemetry.storage import query
                        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=5)
                        if set(args) - {'target', 'source', 'account', 'page', 'pageSize'} or any(len(v) != 1 for v in args.values()):
                            raise ValueError('执行诊断仅接受来源、账户和分页')
                        value = lambda key, default='': args.get(key, [default])[0]
                        target = value('target', 'paper')
                        if target not in ('paper', 'live'):
                            raise ValueError('未知诊断来源')
                        if target == 'live':
                            with comparison.lock:
                                linked = comparison.path
                            path = linked.parent / 'execution_diagnostics/diagnostics.sqlite3' if linked else None
                        else:
                            path = dashboard.execution_diagnostics_path
                        if path is not None and (path.is_symlink() or path.parent.is_symlink()):
                            raise ValueError('诊断路径不能是符号链接')
                        if not value('account') or len(value('account')) > 512 or len(value('source')) > 128:
                            raise ValueError('请先选择一个策略账户或实盘实例')
                        payload = query(path, source=value('source'), account=value('account'),
                            page=int(value('page', '1')), page_size=int(value('pageSize', '20'))) if path else dict(
                                status='not_started', groups=[], items=[], total=0, page=1, totalPages=1)
                        if target == 'paper' and dashboard.execution_health_provider is not None:
                            payload['runtimeHealth'] = dashboard.execution_health_provider()
                    except (ValueError, KeyError, TypeError) as exc:
                        self._send(json.dumps(dict(error=str(exc)), ensure_ascii=False).encode(), 'application/json', 400)
                        return
                    except Exception:
                        self._send(json.dumps(dict(error='诊断索引暂不可读，请稍后重试；交易账本不受影响'), ensure_ascii=False).encode(), 'application/json', 503)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), 'application/json')
                    return
                if url.path == "/api/analysis-status":
                    # This endpoint never acquires an observer's history lock.
                    payload = dict(
                        accounts=dashboard.account_process.progress() if dashboard.account_process
                                 else {key: item.progress() for key, item in analytics.items()}, quality=quality.progress(),
                        runtime=(health_provider() or {}).get('runtime', {}) if health_provider else {},
                        labels=dashboard.source_labels)
                    self._send(json.dumps(payload, ensure_ascii=False).encode(), "application/json")
                    return
                if data_hub_http.get(self, data_hub, url):
                    return
                if client_http.handle(self, dashboard.client_comparison, url):
                    return
                if url.path == "/api/live-comparison":
                    if not self._local_request():
                        return
                    try:
                        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=6)
                        if set(args) - {"instanceId", "from", "to", "status", "page", "pageSize"} or any(
                                len(value) != 1 for value in args.values()):
                            raise ValueError("实盘对照仅接受单个策略、日期、状态及分页条件")
                        value = lambda key, default="": args.get(key, [default])[0]
                        payload = comparison.query(instance_id=value("instanceId"), date_from=value("from"),
                            date_to=value("to"), status=value("status"), page=int(value("page", "1")),
                            page_size=int(value("pageSize", "30")))
                    except (ValueError, KeyError, TypeError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
                    return
                if url.path == "/api/strategy-export":
                    request_hostname = urlsplit("http://" + self.headers.get("Host", "")).hostname
                    origin = self.headers.get("Origin")
                    if request_hostname not in {"localhost", "127.0.0.1", "::1", allowed_host} or (
                            origin is not None and origin != "http://" + self.headers.get("Host", "")):
                        self._send(b'{"error":"local same-origin request required"}', "application/json", 403)
                        return
                    try:
                        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=3)
                        if set(args) - {"source", "strategyId", "sizing"} or any(len(v) != 1 for v in args.values()):
                            raise ValueError("仅允许单个source、strategyId、sizing参数")
                        strategy_id = args.get("strategyId", [""])[0]
                        if not strategy_id:
                            raise ValueError("请选择要导出的策略")
                        source = args.get("source", ["inventory"])[0]
                        state = {} if source == 't121-v1' else scoped_state(
                            'candidates' if source == 'legacy' else 'inventory', source)
                        payload, filename = export_strategy(state, source, strategy_id, args.get('sizing', ['fixed'])[0],
                                                            candle_manager=dashboard.candle_manager)
                    except LookupError as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 404)
                        return
                    except (ValueError, TypeError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode(),
                               "application/json; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{filename}"'})
                    return
                if url.path == "/api/paper-quality":
                    args = parse_qs(url.query, keep_blank_values=True)
                    value = lambda key, default="": args.get(key, [default])[0]
                    try:
                        account = None
                        if value("accountId"):
                            reader = analytics.get(value("source", "inventory"))
                            if reader is None:
                                raise KeyError("该账本来源未配置")
                            account = reader.execution_query(value("accountId"), trade_page=int(value("tradePage", "1")),
                                trade_page_size=int(value("tradePageSize", "30")))
                        payload = quality.query(scoped_state().get("dataQuality"), account)
                    except (ValueError, KeyError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
                    return
                if url.path == "/api/inventory-rules":
                    source = parse_qs(url.query).get("source", ["inventory"])[0]
                    if source in {"inventory", "existing-inventory"}:
                        payload = inventory_rules
                    else:
                        batch = next((batch for batch in scoped_state("inventory", source).get("paperBatches", {}).get("batches", [])
                                      if batch.get("batchId") == source), None)
                        if batch is None or not batch.get("definitions"):
                            self._send(json.dumps({"error": "该账本未配置规则说明"}, ensure_ascii=False).encode(), "application/json", 404)
                            return
                        book = build_rulebook(batch["definitions"], execution_profile=batch.get('executionProfile'),
                                              retry_policy=batch.get('retryPolicy'))
                        book.update(batchId=source, definitionVersion=batch.get("definitionVersion"),
                                    fingerprint=batch.get("fingerprint", book["fingerprint"]))
                        payload = json.dumps(book, ensure_ascii=False).encode()
                    self._send(payload, "application/json")
                    return
                if url.path == "/api/paper-analytics":
                    args = parse_qs(url.query, keep_blank_values=True)
                    value = lambda key, default="": args.get(key, [default])[0]
                    source = value("source", "inventory")
                    reader = analytics.get(source)
                    if reader is None:
                        payload = dict(meta=dict(status="disabled", source=source, readOnly=True,
                            error="该账本来源未配置", metricScope="complete_ledger"), rows=[], total=0,
                            page=1, pageSize=30, totalPages=1)
                        self._send(json.dumps(payload, ensure_ascii=False).encode(), "application/json", 404)
                        return
                    try:
                        state = scoped_state("candidates" if source == "legacy" else "inventory", source)
                        source_state = state.get("candidateInventory" if source == "inventory" else "candidates", {})
                        if source not in {"inventory", "legacy"}:
                            source_state = next((batch for batch in state.get("paperBatches", {}).get("batches", [])
                                                 if batch.get("batchId") == source), {})
                        display_accounts = {account["id"]: account for account in source_state.get("accounts", [])}
                        payload = reader.query(value("accountId"), sizing=value("sizing"),
                            page=int(value("page", "1")), page_size=int(value("pageSize", "30")),
                            filters=value("filters", value("filter", "[]")),
                            loss_page=int(value("lossPage", "1")), loss_page_size=int(value("lossPageSize", "50")),
                            trade_page=int(value("tradePage", "1")), trade_page_size=int(value("tradePageSize", "50")),
                            round_page=int(value("roundPage", "1")), round_page_size=int(value("roundPageSize", "50")),
                            curve_limit=int(value("curveLimit", "400")), display_accounts=display_accounts,
                            compact=value('compact') == '1', overview=value('overview') == '1',
                            known_view=value('knownView')[:32], defer=value("async") == "1")
                    except (ValueError, KeyError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
                    return
                if self.path == "/favicon.ico":
                    self.send_response(204)
                    self.end_headers()
                    return
                if url.path == "/api/traffic":
                    if not self._local_request():
                        return
                    from .traffic import traffic_report
                    paper = (health_provider() or {}).get('traffic') if health_provider else None
                    report = traffic_report(paper, dashboard.traffic_root)
                    self._send(json.dumps(report, ensure_ascii=False).encode(), "application/json")
                    return
                if url.path == "/api/health":
                    if health_provider is not None:
                        payload = health_provider()
                    else:
                        state = provider()
                        payload = {key: state["service"].get(key) for key in ("status", "lastMessageAtUs", "lastError", "runtime")}
                    self._send(json.dumps(payload, ensure_ascii=False).encode(), "application/json")
                    return
                if url.path == "/api/state":
                    from .state_views import project_state
                    try:
                        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=2)
                        if set(args) - {"view", "source"} or any(len(values) != 1 for values in args.values()):
                            raise ValueError("页面状态仅接受范围和观察批次")
                        view, source = args.get("view", ["full"])[0], args.get("source", ["inventory"])[0]
                        if len(source) > (8192 if view == 'inventory' and source.startswith('rank:') else 160):
                            raise ValueError("观察批次无效")
                        state = project_state(view_provider(view, source) if view_provider else provider(), view, source)
                    except (ValueError, KeyError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    gate_state = None
                    if view == "full" or source == "original":
                        import time
                        with dashboard._gate_lock:
                            if time.monotonic() - dashboard._gate_loaded_at >= 5:
                                dashboard._gate_cache = load_gate_dashboard_state(gate_state_path)
                                dashboard._gate_loaded_at = time.monotonic()
                            gate_state = dashboard._gate_cache
                    if gate_state is not None:
                        state = {**state, "gateMonitor": gate_state}
                    self._send(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode(), "application/json")
                    return
                asset = dashboard_asset(url.path)
                if asset is None:
                    self.send_error(404)
                    return
                self._send(*asset)

            def do_POST(self) -> None:  # noqa: N802
                if client_http.handle(self, dashboard.client_comparison):
                    return
                if data_hub_http.post(self, data_hub):
                    return
                replay = self.path == '/api/live-comparison/replay'
                if not replay and self.path not in {"/api/book-audit", "/api/book-audit/cancel", "/api/live-comparison/link", "/api/live-comparison/unlink", "/api/live-comparison/export", '/api/partners/legacy-cache', '/api/ladder-lab', '/api/funnel'}:
                    self.send_error(404)
                    return
                try:
                    if not self._local_request():
                        return
                    if (replay or self.path == "/api/live-comparison/export") and self.client_address[0] not in ('127.0.0.1', '::1'):
                        self._send(b'{"error":"local replay only"}', 'application/json', 403)
                        return
                    request_label = "实盘对照" if self.path.startswith("/api/live-comparison/") else "校对"
                    if self.path in ('/api/partners/legacy-cache','/api/ladder-lab','/api/funnel'):
                        if self.client_address[0] not in ('127.0.0.1', '::1'):
                            self._send(b'{"error":"local access only"}', 'application/json', 403)
                            return
                        request_label = '动量对照' if self.path == '/api/ladder-lab' else '旧组合缓存'
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError(f"{request_label}请求必须为JSON")
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= (4*1024*1024 if replay else 8192):
                        raise ValueError(f"{request_label}请求大小无效")
                    body = json.loads(self.rfile.read(length))
                    if self.path == '/api/funnel':
                        try:
                            payload = dashboard.funnel.change(body)
                            self._send(json.dumps(payload).encode(), 'application/json')
                        except (OSError,sqlite3.Error):
                            self._send(json.dumps(dict(error='漏斗配置保存失败，请检查数据目录')).encode(), 'application/json',503)
                        return
                    if self.path == '/api/ladder-lab':
                        incremental = isinstance(body,dict) and body.pop('incremental',False) is True
                        payload = dashboard.ladder_lab.request(body, run=True, incremental=incremental)
                        self._send(json.dumps(payload,allow_nan=False).encode(), 'application/json')
                        return
                    if self.path == '/api/partners/legacy-cache':
                        payload = dashboard.legacy_cache.request(body)
                        self._send(json.dumps(payload, ensure_ascii=False).encode(), 'application/json')
                        return
                    if self.path.startswith("/api/live-comparison/"):
                        if replay:
                            from .reconciliation.history import exported
                            payload = exported(comparison.data_dir, body)
                        elif self.path.endswith("/export"):
                            if not isinstance(body, dict) or set(body) - {'instanceId', 'from', 'to', 'status', 'ids'}:
                                raise ValueError('诊断导出仅接受实例、日期、状态及场次ID')
                            ids = body.get('ids', [])
                            if not isinstance(ids, list):
                                raise ValueError('场次ID必须为数组')
                            payload, filename = comparison.export(instance_id=body.get('instanceId', ''),
                                date_from=body.get('from', ''), date_to=body.get('to', ''),
                                status=body.get('status', ''), ids=ids)
                            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
                            self._send(raw, 'application/json; charset=utf-8', headers={
                                'Content-Disposition': f'attachment; filename="{filename}"',
                            })
                            return
                        elif self.path.endswith("/link"):
                            if not isinstance(body, dict) or set(body) != {"path"} or not isinstance(body["path"], str):
                                raise ValueError("连接实盘日志仅接受本机数据目录path")
                            payload = comparison.link(body["path"])
                        else:
                            if body != {}:
                                raise ValueError("解除实盘日志连接不接受其他参数")
                            payload = comparison.unlink()
                        self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
                        return
                    if self.path == "/api/book-audit/cancel":
                        if not isinstance(body, dict) or set(body) - {"jobId"}:
                            raise ValueError("停止校对仅允许当前任务jobId")
                        if "jobId" in body and (not isinstance(body["jobId"], str) or not body["jobId"]):
                            raise ValueError("jobId需要非空字符串")
                        job = quality.cancel_audit(body.get("jobId"))
                    else:
                        if not isinstance(body, dict) or set(body) != {"start", "end"}:
                            raise ValueError("仅允许开始和结束日期；输入/输出目录由服务固定配置")
                        job = quality.start_audit(body["start"], body["end"])
                except RuntimeError as exc:
                    self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 409)
                    return
                except (ValueError, TypeError) as exc:
                    self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                    return
                status = 202 if job.get("status") in {"running", "cancelling"} else 200
                self._send(json.dumps({"audit": job}, ensure_ascii=False).encode(), "application/json", status)

            def _local_request(self) -> bool:
                try:
                    request_hostname = urlsplit("http://" + self.headers.get("Host", "")).hostname
                except ValueError:
                    self._send(b'{"error":"invalid host"}', "application/json", 403)
                    return False
                if request_hostname not in {"localhost", "127.0.0.1", "::1", allowed_host}:
                    self._send(b'{"error":"local host required"}', "application/json", 403)
                    return False
                origin = self.headers.get("Origin")
                if origin is not None and origin != "http://" + self.headers.get("Host", ""):
                    self._send(b'{"error":"same-origin request required"}', "application/json", 403)
                    return False
                return True

            def _send(self, body: bytes, content_type: str, status: int = 200, *, headers: dict | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass  # A tab switch or request timeout can close the client first.

            def log_message(self, format: str, *args: Any) -> None:
                return

        if startup is not None:
            self._server = startup.server
            self._server.RequestHandlerClass = Handler
            self._thread = startup.thread
            startup.transferred = True
        else:
            try:
                self._server = LocalHTTPServer((self.host, self.port), Handler)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) not in {10048, 10013}:
                    raise
                self._server = LocalHTTPServer((self.host, 0), Handler)
        self.port = self._server.server_address[1]
        if os.environ.get("ARB_WEB_READY_FILE"):
            Path(os.environ["ARB_WEB_READY_FILE"]).write_text(str(self.port), encoding="ascii")
        if startup is None:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
        quality.start(lazy=True)
        self.funnel.start()
        comparison.start()
        if self.account_process:
            self.account_process.start()
            return
        # Stagger the main ledger and previously used sources. Avoid creating
        # databases for every experiment on machines that never open them.
        warm_after = 5
        for source in sorted(analytics, key=lambda key: key != 'inventory'):
            reader = analytics[source]
            warm = source == 'inventory' or reader.checkpoint.path.is_file()
            reader.start(lazy=True, warm_after=warm_after if warm else None, health_provider=health_provider)
            if warm:
                warm_after += 30

    def stop(self) -> None:
        self.funnel.stop()
        self.ladder_lab.stop()
        self.partners.stop()
        self.data_hub.stop()
        self.live_comparison.stop()
        self.paper_quality.stop()
        if self.account_process:
            self.account_process.stop()
        else:
            for reader in self.paper_analytics.values():
                reader.stop()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)
