from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import errno
import os
import socket
from pathlib import Path
import threading
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .combinations import CombinationObserver
from .analysis_process import AnalysisProcess
from .paper_analytics import PaperAnalyticsObserver
from .paper_quality import PaperQualityObserver
from .candidates.rulebook import build_rulebook
from .strategy_export import export_strategy
from .reconciliation.service import LiveComparisonObserver
from .data_hub.service import DataHub
from .data_hub import http as data_hub_http


STATIC_DIR = Path(__file__).with_name("static")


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
    ) -> None:
        self.state_provider = state_provider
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
        self.account_process = AnalysisProcess('paper') if isolate_analysis else None
        self.combination_process = AnalysisProcess('combinations') if isolate_analysis else None
        def observer(source, journal, definitions, fingerprint):
            if self.combination_process:
                return self.combination_process.register(source, journal, definitions, fingerprint)
            return CombinationObserver(journal, definitions, fingerprint)
        self.combination_observers = {}
        self.combination_sources: list[dict[str, Any]] = []
        if inventory_journal is not None:
            from .candidates.inventory import FINGERPRINT, REGISTRY
            self.combination_observers["inventory"] = observer('inventory',
                inventory_journal, REGISTRY["strategies"], FINGERPRINT)
            self.combination_sources.append(dict(source="inventory", label="原有81个候选策略",
                executionDelayMs=None, definitions=len(REGISTRY["strategies"])))
        for config in combination_sources or []:
            source = config.get("source")
            if not isinstance(source, str) or not source or source == "inventory" or source in self.combination_observers:
                raise ValueError("组合观察来源必须唯一，且不能覆盖原有策略")
            self.combination_observers[source] = observer(source,
                Path(config["journal"]), config["definitions"], config["fingerprint"])
            self.combination_sources.append(dict(source=source, label=config.get("label", source),
                executionDelayMs=config.get("executionDelayMs"), definitions=len(config["definitions"])))
        # Preserve the original observer alias for existing callers.
        self.combinations = self.combination_observers.get("inventory")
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
        self.execution_diagnostics_path = Path(data_dir) / 'execution_diagnostics/diagnostics.sqlite3' if data_dir else None
        from .candidates import inventory as inventory_definitions, engine as legacy_definitions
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
        combination_observers = self.combination_observers
        combination_sources = self.combination_sources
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
                    payload = dict(combinations=dashboard.combination_process.progress() if dashboard.combination_process
                                   else {key: item.progress() for key, item in combination_observers.items()},
                        accounts=dashboard.account_process.progress() if dashboard.account_process
                                 else {key: item.progress() for key, item in analytics.items()}, quality=quality.progress(),
                        runtime=(health_provider() or {}).get('runtime', {}) if health_provider else {},
                        labels={'legacy': '原策略', **{s['source']: s['label'] for s in combination_sources}})
                    self._send(json.dumps(payload, ensure_ascii=False).encode(), "application/json")
                    return
                if data_hub_http.get(self, data_hub, url):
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
                        payload, filename = export_strategy(scoped_state("candidates" if source == "legacy" else "inventory", source), source,
                                                            strategy_id, args.get("sizing", ["fixed"])[0])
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
                if url.path == "/api/combinations":
                    args = parse_qs(url.query, keep_blank_values=True)
                    value = lambda key, default="": args.get(key, [default])[0]
                    source = value("source", "inventory")
                    observer = combination_observers.get(source)
                    if observer is None:
                        if source != "inventory":
                            self._send(json.dumps({"error": "未配置该组合观察批次", "source": source,
                                "sources": combination_sources}, ensure_ascii=False).encode(), "application/json", 400)
                        else:
                            self._send(json.dumps({"meta": {"status": "disabled", "source": source},
                                "source": source, "sources": combination_sources, "rows": [], "total": 0},
                                ensure_ascii=False).encode(), "application/json")
                        return
                    source_info = next(item for item in combination_sources if item["source"] == source)
                    try:
                        payload = observer.query(sizing=value("sizing", "martin11"), mode=value("mode", "reverse"),
                            sort=value("sort", "offsetRate"), search=value("search"), rule=value("rule"), peer=value("peer"),
                            offset=int(value("offset", "0")), limit=int(value("limit", "30")),
                            favorites=set(value("favorites").split(",")) if "favorites" in args else None,
                            pair=value("pair"), since=max(0, int(value("since", "0"))),
                            filters=value("filters", value("filter", "[]")),
                            page=int(value("page")) if "page" in args else None,
                            page_size=int(value("pageSize")) if "pageSize" in args else None,
                            loss_page=int(value("lossPage", "1")), loss_page_size=int(value("lossPageSize", "50")),
                            market_page=int(value("marketPage", "1")), market_page_size=int(value("marketPageSize", "50")),
                            curve_limit=int(value("curveLimit", "400")), defer=value("async") == "1")
                    except (ValueError, KeyError) as exc:
                        self._send(json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json", 400)
                        return
                    payload.update(source=source, label=source_info["label"],
                        executionDelayMs=source_info["executionDelayMs"], sources=combination_sources)
                    payload["meta"].update(source=source, label=source_info["label"],
                        executionDelayMs=source_info["executionDelayMs"])
                    if source != "inventory":
                        payload["meta"]["scope"] = source
                    self._send(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), "application/json")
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
                            curve_limit=int(value("curveLimit", "400")), display_accounts=display_accounts, defer=value("async") == "1")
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
                name = "index.html" if self.path in {"/", "/index.html"} else self.path.lstrip("/")
                if name not in {"index.html", "monitor.css", "monitor.js", "analysis-ui.js", "state-poller.js", "traffic.js", "candidates.js", "inventory.js", "research.css", "combinations.js", "inventory-rules.js", "paper-ui.js", "data-quality.js", "live-comparison.js", "execution-diagnostics.js", "paper-entries.js", "data-hub.js", "data-hub.css", "vendor/echarts-5.6.0.min.js", "vendor/echarts-LICENSE.txt"}:
                    self.send_error(404)
                    return
                path = STATIC_DIR / name
                content_type = {
                    ".html": "text/html; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".js": "text/javascript; charset=utf-8",
                    ".txt": "text/plain; charset=utf-8",
                }[path.suffix]
                self._send(path.read_bytes(), content_type)

            def do_POST(self) -> None:  # noqa: N802
                if data_hub_http.post(self, data_hub):
                    return
                if self.path not in {"/api/book-audit", "/api/book-audit/cancel", "/api/live-comparison/link", "/api/live-comparison/unlink", '/api/combination-policy'}:
                    self.send_error(404)
                    return
                try:
                    if not self._local_request():
                        return
                    request_label = "实盘对照" if self.path.startswith("/api/live-comparison/") else "校对"
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError(f"{request_label}请求必须为JSON")
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 8192:
                        raise ValueError(f"{request_label}请求大小无效")
                    body = json.loads(self.rfile.read(length))
                    if self.path == '/api/combination-policy':
                        if (not isinstance(body, dict) or set(body) != {'source', 'policy'} or
                                body['source'] not in combination_observers or
                                body['policy'] not in ('paused', 'demand', 'continuous')):
                            raise ValueError('组合批次或同步模式无效')
                        payload = combination_observers[body['source']].set_policy(body['policy'])
                        self._send(json.dumps(payload, ensure_ascii=False).encode(), 'application/json')
                        return
                    if self.path.startswith("/api/live-comparison/"):
                        if self.path.endswith("/link"):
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
        comparison.start()
        if self.account_process:
            self.account_process.start()
            self.combination_process.start()
            return
        for observer in combination_observers.values():
            observer.set_policy('demand')
            observer.start(lazy=True)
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
        self.data_hub.stop()
        self.live_comparison.stop()
        self.paper_quality.stop()
        if self.account_process:
            self.account_process.stop()
            self.combination_process.stop()
        else:
            for observer in self.combination_observers.values():
                observer.stop()
            for reader in self.paper_analytics.values():
                reader.stop()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)
