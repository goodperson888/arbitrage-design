"""Low-frequency cached observer. Mutations are limited to its own link config."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import threading
import time

from .matcher import DETAIL_LABELS, LABELS, compare, number, _rejections
from .history import DecisionHistory
from .order_evidence import MOVES
from .sources import PaperJournalReader, read_v2, resolve_v2_path


BEIJING = timezone(timedelta(hours=8))


def _range(value, *, end=False):
    if not value:
        return None
    try:
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError()
        date = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=BEIJING)
    except (ValueError, TypeError) as exc:
        raise ValueError("日期须为YYYY-MM-DD，按北京时间筛选") from exc
    return int((date + (timedelta(days=1) if end else timedelta())).timestamp() * 1_000_000)


def _limits(rows, side):
    values = [row[side].get("decisionUs") for row in rows if row.get(side) and row[side].get("decisionUs") is not None]
    return dict(firstDecisionUs=min(values) if values else None, lastDecisionUs=max(values) if values else None)


def _summary(rows):
    counts = dict(total=len(rows), matched=0, paperOnly=0, liveOnly=0, ambiguous=0, pending=0,
                  accountMismatch=0, insufficientEvidence=0, comparable=0, settledComparable=0,
                  paperPnl=None, livePnl=None, pnlDelta=None,
                  paperSettledTotal=0, liveSettledTotal=0, paperAllSettledPnl=None, liveAllSettledPnl=None,
                  statusDetails={})
    names = dict(matched="matched", paper_only="paperOnly", live_only="liveOnly", ambiguous="ambiguous",
                 pending="pending", account_mismatch="accountMismatch", insufficient_evidence="insufficientEvidence")
    paired_p, paired_l, all_p, all_l = [], [], [], []
    seen_paper, seen_live = set(), set()
    seen_pairs = set()
    for row in rows:
        counts[names[row["status"]]] += 1
        for detail in row.get("match", {}).get("classifications", ()):
            counts["statusDetails"][detail] = counts["statusDetails"].get(detail, 0) + 1
        counts["comparable"] += int(row["match"]["executionComparable"])
        if row["match"]["settledComparable"]:
            pair = (row["paper"].get("recordId"), row["live"].get("recordId"))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                paired_p.append(number(row["paper"]["pnl"]))
                paired_l.append(number(row["live"]["pnl"]))
        for side, values in (("paper", all_p), ("live", all_l)):
            record = row.get(side)
            seen = seen_paper if side == "paper" else seen_live
            if record and record.get("recordId") not in seen and record.get("status") == "settled" and number(record.get("pnl")) is not None:
                seen.add(record.get("recordId"))
                values.append(number(record["pnl"]))
    counts["settledComparable"] = len(paired_p)
    if paired_p:
        counts.update(paperPnl=str(sum(paired_p, Decimal(0))), livePnl=str(sum(paired_l, Decimal(0))),
                      pnlDelta=str(sum(paired_l, Decimal(0)) - sum(paired_p, Decimal(0))))
    counts.update(paperSettledTotal=len(all_p), liveSettledTotal=len(all_l),
                  paperAllSettledPnl=str(sum(all_p, Decimal(0))) if all_p else None,
                  liveAllSettledPnl=str(sum(all_l, Decimal(0))) if all_l else None)
    return counts


def _page_evidence(rows, rounds):
    """Use already-indexed paper attempts, never read SQLite on the UI polling path."""
    index = {(r['instanceId'], r['startUs']): r for r in rounds if r.get('mode') == 'live'}
    page = []
    for row in rows:
        ids = row.get('instanceIds', [])
        cached = index.get((ids[0], row.get('startUs'))) if len(ids) == 1 else None
        paper = row.get('paper') or {}
        if (cached and row['status'] != 'ambiguous' and paper.get('decisionUs')
                and 'strategy_hash_mismatch' not in row['match'].get('classifications', ())
                and all(row.get(k) == cached.get(k) for k in ('strategyId', 'sizing'))):
            attempt = cached.get('paper', {}).get('attempt') or {}
            if attempt.get('side') == row.get('side') and attempt.get('decisionUs') == paper['decisionUs']:
                moves = {k: attempt[k] for k in ('move1', 'move3', 'move5') if attempt.get(k) in MOVES}
                row = dict(row, paper=dict(paper, **moves))
        page.append(row)
    return page


def select_rows(rows, instances, *, instance_id="", date_from="", date_to="", status=""):
    if not all(isinstance(value, str) and len(value) <= 256 for value in (instance_id, date_from, date_to, status)):
        raise ValueError("筛选条件无效")
    if status and status not in LABELS and status not in DETAIL_LABELS:
        raise ValueError("未知的比较状态")
    lower, upper = _range(date_from), _range(date_to, end=True)
    if lower is not None and upper is not None and (upper <= lower or upper - lower > 366 * 86400 * 1_000_000):
        raise ValueError("请选择不超过366天的连续日期范围")
    if instance_id and not any(instance["instanceId"] == instance_id for instance in instances):
        raise ValueError("所选实盘实例不存在")
    selected = []
    for row in rows:
        if instance_id and instance_id not in row.get("instanceIds", []):
            continue
        if status and status not in {row["status"], row.get("statusDetail"), *(row.get("match", {}).get("classifications") or ())}:
            continue
        at = (row.get("paper") or row.get("live") or {}).get("decisionUs") or row.get("startUs")
        if (lower is not None or upper is not None) and (at is None or (lower is not None and at < lower) or (upper is not None and at >= upper)):
            continue
        selected.append(row)
    return selected, lower, upper


def select_export(selected, ids):
    if not isinstance(ids, (list, tuple)) or len(ids) > 288 or any(
            not isinstance(value, str) or not 1 <= len(value) <= 128 for value in ids):
        raise ValueError("导出场次选择无效，最多288场")
    if ids:
        wanted = set(ids)
        selected = [row for row in selected if row['id'] in wanted]
        if len(selected) != len(wanted) or {row['id'] for row in selected} != wanted:
            raise ValueError('所选记录已变化或不唯一，请刷新后重选')
    if not 1 <= len(selected) <= 288:
        raise ValueError('请选择1至288条记录，请调整日期或实例范围')
    return selected


def report_file(selected, records, refreshed, *, instance_id, date_from, date_to, status):
    starts = [item.get('startUs') for item in selected if item.get('startUs')]
    label = datetime.fromtimestamp((min(starts) if starts else time.time_ns() // 1000) / 1e6,
                                   BEIJING).strftime('%Y%m%d-%H%M')
    if len(selected) > 1:
        label += '-batch'
    return dict(schemaVersion=1, application='arbitrage-research-paper-live-comparison',
                exportedAtUs=time.time_ns() // 1000, comparisonAtUs=refreshed, timezone='Asia/Shanghai',
                filters=dict(instanceScope='selected' if instance_id else 'all', **{'from': date_from, 'to': date_to},
                             status=status, selectedCount=len(records)), records=records,
                boundary='独立运行的候选关联，不代表同源决策或纯滑点；缺测不等于未触发，预检不代表提交。step从0起，level从1起。'), f'paper-live-comparison-{label}.json'


class LiveComparisonObserver:
    def __init__(self, data_dir: Path | None, paper_journals: dict[str, Path] | None = None):
        self.data_dir = Path(data_dir).resolve() if data_dir is not None else None
        self.directory = self.data_dir / "comparison" if self.data_dir is not None else None
        self.paper_journals = {str(key): Path(value) for key, value in (paper_journals or {}).items()}
        self.lock = threading.RLock()
        self.export_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.closed = threading.Event()
        self.thread = None
        self.path = None
        self.generation = 0
        self.readers = {}
        self.rows = []
        self.history, self.rounds = DecisionHistory(), []
        self.instances = []
        self.meta = self._empty_meta()
        if self.directory is not None:
            config = self.directory / "config.json"
            try:
                if config.is_file() and config.stat().st_size <= 8192:
                    raw = json.loads(config.read_text(encoding="utf-8"))
                    if raw.get("path") is not None:
                        self.path = resolve_v2_path(raw.get("path"))
                        self._validate_separation(self.path)
                        self.meta["status"] = "waiting"
            except (OSError, ValueError, TypeError):
                self.path = None
                self.meta.update(status="error", error="上次关联的本机实盘数据库不可用，请重新关联")

    @staticmethod
    def _empty_meta():
        return dict(status="unlinked", refreshedAtUs=None, refreshing=False, readOnly=True, complete=False,
                    error=None, warnings=[], coverage={})

    def _validate_separation(self, path):
        if self.directory is None:
            return
        directory, live_dir = self.directory.resolve(), path.parent.resolve()
        if directory == live_dir or directory in live_dir.parents or live_dir in directory.parents:
            raise ValueError("纸上比较缓存目录必须与实盘V2数据目录分开")
        if any(path == journal.resolve() for journal in self.paper_journals.values()):
            raise ValueError("实盘数据库不能与纸上日志使用同一文件")

    def start(self):
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self.closed.clear()
            self.thread = threading.Thread(target=self._loop, name="live-comparison", daemon=True)
            self.thread.start()

    def _loop(self):
        while not self.closed.is_set():
            self.refresh()
            self.closed.wait(10)

    def stop(self):
        self.closed.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _save_path(self, path):
        if self.directory is None:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / "config.json.tmp"
        temporary.write_text(json.dumps(dict(schemaVersion=1, path=str(path) if path else None), ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.directory / "config.json")

    def link(self, path: str):
        resolved = resolve_v2_path(path)
        self._validate_separation(resolved)
        try:
            snapshot = read_v2(resolved)  # Validate before replacing a previously valid selection.
        except Exception as exc:
            raise ValueError(f"无法只读打开实盘V2数据库：{type(exc).__name__}") from exc
        with self.lock:
            self._save_path(resolved)
            self.generation += 1
            generation = self.generation
            self.path = resolved
            self.history, self.rounds = DecisionHistory(), []
            self.readers = {key: PaperJournalReader(value) for key, value in self.paper_journals.items()}
            self.rows, self.instances = [], []
            self.meta = dict(self._empty_meta(), status="waiting")
        self.refresh(_snapshot=(resolved, generation, snapshot))
        return self.query()

    def unlink(self):
        with self.lock:
            self._save_path(None)
            self.generation += 1
            self.path = None
            self.history, self.rounds = DecisionHistory(), []
            self.rows, self.instances, self.readers = [], [], {}
            self.meta = self._empty_meta()
        return self.query()

    def refresh(self, *, _snapshot=None):
        if not self.refresh_lock.acquire(blocking=False):
            return
        try:
            with self.lock:
                path, generation = self.path, self.generation
                if path is None:
                    return
                self.meta["refreshing"] = True
                if not self.readers:
                    self.readers = {key: PaperJournalReader(value) for key, value in self.paper_journals.items()}
                readers = dict(self.readers)
                history = self.history
            try:
                if _snapshot is not None and _snapshot[:2] != (path, generation):
                    with self.lock:
                        if generation == self.generation:
                            self.meta["refreshing"] = False
                    return
                snapshot = _snapshot[2] if _snapshot is not None else read_v2(path)
                sources, paper_coverage = {}, {}
                # Only journals actually named by an instance's provenance can
                # participate in compare(). Never scan unrelated control ledgers.
                needed = {snapshot['bundles'].get(i.get('contentHash'), {}).get('provenance', {}).get('source')
                          for i in snapshot['instances'].values()}
                for source, reader in readers.items():
                    if source not in needed:
                        continue
                    sources[source], paper_coverage[source] = reader.read()
                rows, instances = compare(snapshot, sources)
                live_coverage = dict(snapshot["coverage"], **_limits(rows, "live"))
                warnings = list(snapshot["coverage"]["warnings"])
                try:
                    rounds = history.read(path, self.data_dir, instances, rows, _rejections(snapshot))
                    if history.invalid:
                        warnings.append(f'同场回放已排除 {history.invalid} 条无效或无法核对身份的证据')
                except Exception as exc:
                    rounds = []
                    warnings.append(f'同场回放暂不可用：{type(exc).__name__}；不影响逐单对照')
                for source, coverage in paper_coverage.items():
                    warnings.extend(f"{source}：{message}" for message in coverage["warnings"])
                unknown = [inst for inst in instances if not inst["coverageKnown"]]
                if unknown:
                    warnings.append("部分实例没有完整的实盘启用区间证据；未将其观察期或更早纸上记录视为漏单")
                complete = snapshot["coverage"]["complete"] and not unknown and all(item["complete"] for item in paper_coverage.values())
                if any(inst["source"] not in self.paper_journals for inst in instances):
                    warnings.append("部分策略来源没有配置纸上日志，无法证明纸上侧覆盖")
                    complete = False
                overlap = [row for row in rows if row.get("paper") and row.get("live")]
                cutoff = int(time.time() * 1_000_000)
                meta = dict(status="ready" if complete else "incomplete", refreshedAtUs=cutoff,
                            refreshing=False, readOnly=True, complete=complete, error=None,
                            warnings=list(dict.fromkeys(warnings)), coverage=dict(paper=paper_coverage,
                            live=live_coverage, overlap=_limits(overlap, "paper"), cutoffUs=cutoff))
                with self.lock:
                    if generation == self.generation:
                        self.rows, self.instances, self.meta = rows, instances, meta
                        self.rounds = rounds
            except Exception as exc:
                with self.lock:
                    if generation == self.generation:
                        # Do not expose SQL statements, source paths or arbitrary source text.
                        self.meta.update(status="error", refreshing=False, complete=False,
                                         error=f"比较读取失败：{type(exc).__name__}；保留上次快照，稍后自动重试")
        finally:
            self.refresh_lock.release()

    def export(self, *, instance_id="", date_from="", date_to="", status="", ids=()):
        """Return a bounded, redacted diagnostic bundle without the 24-round UI cap."""
        from .diagnostic_export import build

        with self.lock:
            if not self.path or self.meta['status'] not in ('ready', 'incomplete'):
                raise ValueError('请先关联并刷新实盘对照')
            selected, _, _ = select_rows(self.rows, self.instances, instance_id=instance_id, date_from=date_from,
                                                  date_to=date_to, status=status)
            selected = select_export(selected, ids)
            path, instances, generation = self.path, self.instances, self.generation
            refreshed = self.meta['refreshedAtUs']
        if not self.export_lock.acquire(blocking=False):
            raise ValueError('正在导出，请稍后重试')
        try:
            records = build(path, self.data_dir, selected, instances)
        finally:
            self.export_lock.release()
        with self.lock:
            if generation != self.generation:
                raise ValueError('关联已改变，请刷新后重选')
        return report_file(selected, records, refreshed, instance_id=instance_id,
                           date_from=date_from, date_to=date_to, status=status)

    def query(self, *, instance_id="", date_from="", date_to="", status="", page=1, page_size=30):
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError("页码须大于零，每页1至100条")
        with self.lock:
            instances, meta, path = self.instances, deepcopy(self.meta), self.path
            selected, lower, upper = select_rows(self.rows, self.instances, instance_id=instance_id, date_from=date_from,
                                                          date_to=date_to, status=status)
            total = len(selected)
            rounds = [r for r in self.rounds if (not instance_id or instance_id == r['instanceId'])
                      and (lower is None or lower <= r['startUs']) and (upper is None or r['startUs'] < upper)]
            total_pages = max(1, math.ceil(total / page_size))
            page = min(page, total_pages)
            return deepcopy(dict(link=dict(linked=path is not None, path=str(path) if path else "", readOnly=True),
                meta=meta, instances=instances, rounds=rounds[:24], roundCount=len(rounds),
                filters=dict(instanceId=instance_id, **{"from": date_from, "to": date_to}, status=status),
                summary=_summary(selected), rows=_page_evidence(selected[(page - 1) * page_size:page * page_size], rounds),
                total=total, page=page, pageSize=page_size, totalPages=total_pages))
