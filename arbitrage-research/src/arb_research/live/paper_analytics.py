"""Read-only paper ledger analytics, kept entirely off the execution path.

Readers consume complete newline-delimited records and cache compact derived
data. They never repair, truncate or otherwise write a journal; disposable
analysis checkpoints are stored in separate sidecar files.
All metrics are calculated before chart sampling or response pagination.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque, OrderedDict
from copy import copy
from contextlib import nullcontext
from bisect import bisect_right
from decimal import Decimal as D
import json
import math
from pathlib import Path
import threading
from time import perf_counter
from uuid import uuid4

from .analysis_checkpoint import HISTORY_GATE, HISTORY_SLICE_SECONDS, restore_fields
from .analysis_index import AnalysisIndex, AnalysisViews, encode
from .round_review import fee_review, risk_review, summary as round_summary


DAY_US = 86_400_000_000
# Account lookups should not queue behind a combination matrix publication.
# Serialize foreground history across sources, and keep preheating on the
# lower-priority gate shared with other background analyses.
DETAIL_GATE = threading.Lock()
CHECKPOINT_BYTES = 16 * 1024 * 1024
CHECKPOINT_SECONDS = 8
# Publish the first slice promptly, then amortize large per-account state
# snapshots during catch-up. Keep both time and pending trade count bounded.
REPLAY_BYTES = 64 * 1024 * 1024
REPLAY_TRADES = 12_000
TRANSIENT = {'source', 'cache', 'persist_accounts', 'changed_sections'}
PREVIEW_BYTES = 1024 * 1024
FILTER_FIELDS = {
    "pnl", "returnRate", "roiPct", "initialCapital", "balance", "maxDrawdown",
    "maxDrawdownPct", "currentDrawdown", "maxNetLoss", "maxMarketLoss",
    "offsetRate", "offsetAmount", "oppositeMarkets", "oppositeRate",
    "exclusivePnl", "drawdownReduction", "markets", "settledTrades",
    "observationDays", "failures", "maxLossStreak", "balanceStatus", "batchId",
}
FILTER_ALIASES = {"drawdownU": "maxDrawdown", "drawdownPct": "maxDrawdownPct"}


def parse_filters(filters):
    if isinstance(filters, str):
        filters = json.loads(filters)
    if filters is None:
        return []
    if not isinstance(filters, list) or len(filters) > 20:
        raise ValueError("筛选条件必须是最多20项的数组")
    parsed = []
    operators = {">=": "gte", "<=": "lte", ">": "gt", "<": "lt", "=": "eq", "==": "eq", "!=": "ne"}
    for item in filters:
        if not isinstance(item, dict):
            raise ValueError("筛选条件格式不正确")
        if not isinstance(item.get("field"), str) or not isinstance(item.get("op"), str):
            raise ValueError("筛选字段和比较符必须是字符串")
        field = FILTER_ALIASES.get(item.get("field"), item.get("field"))
        op = operators.get(item.get("op"), item.get("op"))
        if field not in FILTER_FIELDS or op not in {"gte", "lte", "gt", "lt", "eq", "ne"}:
            raise ValueError("不支持的筛选字段或比较符")
        value = item.get("value")
        if field in {"balanceStatus", "batchId"}:
            if op not in {"eq", "ne"} or not isinstance(value, str) or len(value) > 200:
                raise ValueError("状态与批次仅支持字符串相等或不等筛选")
        else:
            try:
                if isinstance(value, bool):
                    raise ValueError
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError("数值筛选需要有限数字") from None
        parsed.append((field, op, value))
    return parsed


def filter_rows(rows, filters):
    parsed = parse_filters(filters)
    comparisons = dict(gte=lambda a, b: a >= b, lte=lambda a, b: a <= b,
                       gt=lambda a, b: a > b, lt=lambda a, b: a < b,
                       eq=lambda a, b: a == b, ne=lambda a, b: a != b)
    def matches(row):
        for field, op, expected in parsed:
            value = row.get(field)
            # Missing history and the fixed-1U failure concept are not zero.
            if value is None:
                return False
            if field not in {"balanceStatus", "batchId"}:
                value = float(value)
            if not comparisons[op](value, expected):
                return False
        return True
    return [row for row in rows if matches(row)]


def paginate(rows, page=1, page_size=50):
    page_size = min(100, max(1, int(page_size)))
    total = len(rows)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(total_pages, max(1, int(page)))
    offset = (page - 1) * page_size
    return rows[offset:offset + page_size], dict(page=page, pageSize=page_size,
        total=total, totalPages=total_pages, offset=offset)


def loss_runs(trades, gaps=()):
    """Ledger loss streaks continue across feed gaps; abstention is not a win."""
    settled = sorted((t for t in trades if t.get("pnl") is not None),
                     key=lambda t: (t["releaseUs"], t.get("sequence", 0), t.get("marketId", "")))
    gaps = sorted(set(gaps))
    runs, active = [], None
    for trade in settled:
        at = trade["releaseUs"]
        losing = not trade["won"] if "won" in trade else D(str(trade["pnl"])) < 0
        if losing:
            if active is None:
                active = dict(startTs=at, endTs=at, startUs=at, endUs=at,
                    startExecutionUs=trade.get("executionUs", at), endExecutionUs=trade.get("executionUs", at),
                    length=0, lossU=0.0, pnl=0.0, open=True, completed=False,
                    closedByTs=None, firstMarketId=trade.get("marketId"), lastMarketId=trade.get("marketId"))
                runs.append(active)
            active["endTs"] = active["endUs"] = at
            active["endExecutionUs"] = trade.get("executionUs", at)
            active["lastMarketId"] = trade.get("marketId")
            active["length"] += 1
            active["pnl"] += float(trade["pnl"])
            active["lossU"] += max(0.0, -float(trade["pnl"]))
        elif active is not None:
            active.update(open=False, completed=True, closedByTs=at)
            active = None
    for run in runs:
        # A gap after the latest loss still belongs to the unfinished streak.
        end = run["closedByTs"] if run["closedByTs"] is not None else float("inf")
        run["gapCount"] = bisect_right(gaps, end) - bisect_right(gaps, run["startExecutionUs"])
        run["crossesGap"] = bool(run["gapCount"])
    histogram = Counter(run["length"] for run in runs)
    summary = dict(total=len(runs), completed=sum(run["completed"] for run in runs),
                   unfinished=sum(run["open"] for run in runs),
                   maxLength=max(histogram, default=0),
                   currentLength=active["length"] if active else 0,
                   crossesGap=sum(run["crossesGap"] for run in runs),
                   countsByLength={str(k): histogram[k] for k in sorted(histogram)})
    return runs, summary


def sample_curve(points, keys=("pnl",), limit=400):
    """Bound the chart while retaining extrema and max-drawdown endpoints.

    Buckets keep their low/high points rather than taking an arbitrary stride.
    Exact global extrema and drawdown peak/trough points always take priority.
    """
    limit = min(2000, max(20, int(limit)))
    if len(points) <= limit:
        return points
    required = {0, len(points) - 1}
    for key in keys:
        required.add(min(range(len(points)), key=lambda i: points[i][key]))
        required.add(max(range(len(points)), key=lambda i: points[i][key]))
        peak, peak_index, drawdown = 0.0, 0, 0.0
        for i, point in enumerate(points):
            value = point[key]
            if value > peak:
                peak, peak_index = value, i
            if peak - value > drawdown:
                drawdown = peak - value
                dd_pair = peak_index, i
        if drawdown:
            required.update(dd_pair)
    selected = set(required)
    buckets = max(1, (limit - len(required)) // (2 * len(keys)))
    for bucket in range(buckets):
        start, end = bucket * len(points) // buckets, (bucket + 1) * len(points) // buckets
        for key in keys:
            selected.add(min(range(start, end), key=lambda i: points[i][key]))
            selected.add(max(range(start, end), key=lambda i: points[i][key]))
    # Fill remaining capacity evenly without displacing any required event.
    for i in range(limit):
        if len(selected) >= limit:
            break
        selected.add(i * (len(points) - 1) // (limit - 1))
    return [points[i] for i in sorted(selected)]


def equity_curve(trades, capital, started_us=None, *, accumulator=None):
    changes = defaultdict(lambda: D(0))
    for trade in trades:
        if trade.get("pnl") is not None:
            changes[trade["releaseUs"]] += D(str(trade["pnl"]))
    pnl = peak = trough = max_dd = D(0)
    peak_at = started_us
    dd_start = dd_end = None
    points = []
    if accumulator:
        points, pnl, peak, trough, max_dd, peak_at, dd_start, dd_end = accumulator['state']
    elif started_us is not None:
        points.append(dict(ts=started_us, atUs=started_us, pnl=0.0, equity=float(capital), drawdown=0.0))
    for at, delta in sorted(changes.items()):
        pnl += delta
        if pnl > peak:
            peak, peak_at = pnl, at
        trough = min(trough, pnl)
        if peak - pnl > max_dd:
            max_dd, dd_start, dd_end = peak - pnl, peak_at, at
        point = dict(ts=at, atUs=at, pnl=float(pnl), equity=float(capital + pnl), drawdown=float(peak - pnl))
        if points and points[-1]["ts"] == at:
            points[-1] = point
        else:
            points.append(point)
    if accumulator is not None:
        accumulator['state'] = points, pnl, peak, trough, max_dd, peak_at, dd_start, dd_end
    return points, dict(pnl=float(pnl), maxDrawdown=float(max_dd), currentDrawdown=float(peak - pnl),
        maxNetLoss=float(max(D(0), -trough)), peakPnl=float(peak), troughPnl=float(trough),
        maxDrawdownEvent=dict(startTs=dd_start, endTs=dd_end, lossU=float(max_dd)))


def account_status(account, failures=0):
    cash = D(str(account.get("cash", account.get("initialCapital") or "2047")))
    reason = account.get("stopReason")
    if account.get("failureStopped") or reason == "11档失败":
        return "failure_stopped"
    if account.get("stopped") or reason == "余额不足":
        return "insufficient_balance"
    if cash <= 0 and not account.get("position"):
        return "depleted"
    if failures:
        return "historical_failure"
    return "active"


class AccountHistory:
    """Small per-open-account projection. Evidence and full orders remain in SQLite."""
    def __init__(self):
        self.events = 0
        self.trades = {}
        self.accumulator = {}
        self.basis = self.last_release = self.gaps = None
        self.samples = {}

    def update(self, rows, events, gaps, capital, started):
        new = []
        rebuild = self.basis != (capital, started)
        for row in rows:
            trade = {field: row.get(field) for field in ('marketId', 'executionUs', 'releaseUs', 'sequence',
                                                        'cost', 'won', 'pnl')}
            old = self.trades.get(row['marketId'])
            self.trades[row['marketId']] = trade
            if old and old['pnl'] is not None:
                rebuild = True
            if trade['pnl'] is not None:
                new.append(trade)
                # Group simultaneous settlements before measuring drawdown.
                if self.last_release is not None and trade['releaseUs'] <= self.last_release:
                    rebuild = True
        if rebuild:
            self.accumulator.clear()
            self.basis = capital, started
        if rebuild or new:
            self.curve, self.metrics = equity_curve(self.trades.values() if rebuild else new, capital,
                                                     started, accumulator=self.accumulator)
            self.last_release = max((t['releaseUs'] for t in self.trades.values() if t['pnl'] is not None), default=None)
            self.samples.clear()
        if rebuild or new or self.gaps != gaps:
            self.gaps = set(gaps)
            self.runs, self.summary = loss_runs(self.trades.values(), gaps)
        self.events = events

    def sample(self, limit):
        if limit not in self.samples:
            self.samples.clear()
            self.samples[limit] = list(sample_curve(self.curve, ('pnl',), limit))
        return self.samples[limit]


class PaperLedgerIndex:
    """Compact source-specific ledger, not the dashboard's recent-events tail."""
    def __init__(self, source):
        self.source = source
        self.accounts = {}
        self.trades = defaultdict(dict)
        self.gaps = defaultdict(set)
        self.failures = defaultdict(list)
        self.rounds = defaultdict(list)
        self.active_round = {}
        self.metadata = {}
        self.gap_evidence = []
        self.gap_version = 0
        self.coverage_at = None
        self.missed_decisions = 0
        self.account_first = {}
        self.account_last = {}
        self.cache = {}
        self.execution_diagnostics = defaultdict(lambda: deque(maxlen=200))
        self.execution_counts = defaultdict(Counter)
        self.versions = Counter()
        self.events = 0
        self.first_us = self.last_us = None
        self.fingerprints = set()
        self.persist_accounts = set()
        self.changed_sections = {'execution_diagnostics': set(), 'rounds': set()}

    def consume(self, row):
        at = int(row["atUs"])
        self.events += 1
        self.first_us = at if self.first_us is None else min(self.first_us, at)
        self.last_us = at if self.last_us is None else max(self.last_us, at)
        if row.get("fingerprint"):
            self.fingerprints.add(row["fingerprint"])
        coverage = row.get("coverage") or {}
        if self.source == "legacy" and "missedDecisionSeconds" in coverage:
            missed = int(coverage["missedDecisionSeconds"])
            if missed > self.missed_decisions:
                # The checkpoint proves missed decisions inside this range;
                # it does not locate a precise gap or reset a loss streak.
                self.gap_evidence.append(dict(startUs=self.coverage_at or self.first_us, endUs=at,
                    missedSeconds=missed - self.missed_decisions, exact=False,
                    evidence="coverage_checkpoint"))
                self.gap_version += 1
            self.coverage_at, self.missed_decisions = at, missed
        account = row.get("account")
        if not account:
            return
        key = row.get("accountId") or account.get("id")
        if not key:
            raise ValueError("账户事件缺少accountId")
        previous = self.accounts.get(key, {})
        self.persist_accounts.add(key)
        self.accounts[key] = account
        self.account_first[key] = min(self.account_first.get(key, at), at)
        self.account_last[key] = max(self.account_last.get(key, at), at)
        self.versions[key] += 1
        if isinstance(row.get("metadata"), dict):
            self.metadata[key] = {**self.metadata.get(key, {}), **row["metadata"]}
        kind = row.get("type")
        market = row.get("marketId")
        trades = self.trades[key]
        if kind in {"FILLED", "NO_FILL", "DATA_GAP", "FAILURE_STOP"}:
            self.changed_sections['execution_diagnostics'].add(key)
            evidence = row.get("executionEvidence") or (account.get("position") or {}).get("executionEvidence")
            self.execution_diagnostics[key].append(dict(kind=kind, atUs=at, marketId=market,
                side=row.get("side"), reason=row.get("reason"), executionEvidence=evidence))
            self.execution_counts[key][kind] += 1
            if kind == "FILLED":
                self.execution_counts[key][(evidence or {}).get("status", "undetermined")] += 1
        if kind == "DATA_GAP":
            self.gaps[key].add(at)
        elif kind == "FILLED":
            position = account.get("position") or {}
            trade = dict(marketId=market, executionUs=int(position.get("executionUs", at)),
                side=row.get("side"), cost=row.get("cost", position.get("cost", "0")),
                quantity=row.get("quantity", position.get("quantity", "0")),
                fee=row.get("fee", position.get("fee")), pnl=None,
                decisionUs=position.get("decisionUs"),
                executionEvidence=row.get("executionEvidence") or position.get("executionEvidence"),
                releaseUs=None, sequence=self.events)
            plan = position.get('executionOrder') or {}
            if plan.get('amountMode') == 'principal':
                trade['principalPlan'] = {k: plan.get(k) for k in ('principal', 'feeReserve', 'budget', 'minimumWarning')}
            if position.get('retry'):
                trade['retry'] = position['retry']
            if market in trades and any(trades[market].get(k) != trade[k]
                                       for k in ("executionUs", "side", "cost", "quantity")):
                raise ValueError("同账户同场存在冲突成交，分析已暂停")
            trades.setdefault(market, trade)
        elif kind == "SETTLED":
            old = trades.get(market)
            if old is None:
                raise ValueError("结算缺少原始成交，不能用最近订单补算")
            closed = dict(old, pnl=str(row["pnl"]), won=bool(row["won"]),
                          winner=row.get("winner"), releaseUs=at, sequence=self.events)
            if closed["winner"] in {"UP", "DOWN"} and closed["won"] != (closed["side"] == closed["winner"]):
                raise ValueError("结算胜负与原始成交方向不一致")
            expected = (D(str(old["quantity"])) if closed["won"] else D(0)) - D(str(old["cost"]))
            if abs(D(closed["pnl"]) - expected) > D("1e-12"):
                raise ValueError("结算金额与原始成交不一致")
            if old.get("pnl") is not None:
                if any(old.get(k) != closed[k] for k in ("pnl", "won", "winner", "releaseUs")):
                    raise ValueError("同场重复结算内容不一致")
                return
            trades[market] = closed
            active = self.active_round.setdefault(key, dict(startTs=closed["executionUs"],
                endTs=at, trades=0, pnl=0.0, open=True, kind="unfinished"))
            if closed['won']:
                active.update(before=active['pnl'], lastCost=closed['cost'], lastFee=closed.get('fee'),
                              payout=closed['quantity'], lastMarket=market)
            active.update(endTs=at, trades=active["trades"] + 1, pnl=active["pnl"] + float(closed["pnl"]))
        prior_failures = int(previous.get("capLossCycles", 0))
        current_failures = int(account.get("capLossCycles", 0))
        failed = current_failures > prior_failures
        if failed:
            self.failures[key].append(dict(atUs=at, ts=at, marketId=market,
                count=current_failures - prior_failures,
                stopped=bool(account.get("failureStopped")), reason=account.get("stopReason") or "11档失败"))
        if account.get("failureStopped") and not previous.get("failureStopped") and self.failures[key]:
            self.failures[key][-1].update(stopped=True, stoppedAtUs=account.get("failureStoppedAtUs") or at)
        ended = None
        if failed:
            ended = "failure"
        elif int(account.get("gapRounds", 0)) > int(previous.get("gapRounds", 0)):
            ended = "gap"
        elif kind == "SETTLED" and row.get("won"):
            ended = "win"
        elif kind == "SETTLED" and account.get("sizing") == "fixed":
            ended = "fixed_trade"
        elif account.get("stopped") and not previous.get("stopped"):
            ended = "stop"
        if ended and key in self.active_round:
            self.changed_sections['rounds'].add(key)
            active = self.active_round.pop(key)
            self.rounds[key].append(dict(active, endTs=at, open=False, kind=ended))

    def derived(self, key):
        if key not in self.accounts:
            raise ValueError("未知账户，完整原账本中未找到该账户")
        cached = self.cache.get(key)
        version = self.versions[key], self.gap_version
        if cached and cached[0] == version:
            return cached[1]
        account = self.accounts[key]
        capital = D(str(account.get("initialCapital") or ("100" if self.source == "legacy" and account.get("sizing") == "fixed" else "2047")))
        started = int(account.get("startedUs") or self.account_first[key])
        trades = list(self.trades[key].values())
        history = getattr(self, 'history', None)
        if history is not None:
            curve, metrics = history.curve, dict(history.metrics)
            runs, run_summary = [dict(r) for r in history.runs], history.summary
        else:
            curve, metrics = equity_curve(trades, capital, started)
            runs, run_summary = loss_runs(trades, self.gaps[key])
        evidence_starts = sorted(evidence["startUs"] for evidence in self.gap_evidence)
        evidence_ends = sorted(evidence["endUs"] for evidence in self.gap_evidence)
        for run in runs:
            end = run["closedByTs"] if run["closedByTs"] is not None else (self.last_us or run["endTs"])
            run["possibleGapCount"] = max(0, bisect_right(evidence_starts, end) - bisect_right(evidence_ends, run["startExecutionUs"] - 1))
            run["possibleGap"] = bool(run["possibleGapCount"])
            run["gapCoverageComplete"] = self.source != "legacy"
            run["accountStopped"] = bool(run["open"] and (account.get("stopped") or account.get("failureStopped")))
            run["stopReason"] = account.get("stopReason") if run["accountStopped"] else None
        settled = [trade for trade in trades if trade.get("pnl") is not None]
        failures = int(account.get("capLossCycles", 0)) if account.get("sizing") != "fixed" else None
        cash = D(str(account.get("cash", 0)))
        locked = sum((D(str(t["cost"])) for t in trades if t["pnl"] is None), D(0))
        metadata = self.metadata.get(key, {})
        batch_id = account.get("batchId") or metadata.get("batchId") or f"existing-{self.source}"
        metrics.update(id=key, accountId=key, source=self.source, rule=account.get("rule"),
            name=account.get("name") or account.get("rule"), sizing=account.get("sizing"),
            capital=float(capital), initialCapital=float(capital), balance=float(cash), cash=float(cash),
            equity=float(capital) + metrics["pnl"], lockedCost=float(locked),
            returnRate=metrics["pnl"] / float(capital) if capital else None,
            roiPct=metrics["pnl"] / float(capital) * 100 if capital else None,
            maxDrawdownPct=metrics["maxDrawdown"] / float(capital) * 100 if capital else None,
            settledTrades=len(settled), fills=len(trades), pendingTrades=len(trades) - len(settled),
            wins=sum(t.get("won", False) for t in settled), losses=sum(not t.get("won", False) for t in settled),
            maxLossStreak=run_summary["maxLength"], currentLossStreak=run_summary["currentLength"],
            failures=failures, failureConcept="none" if failures is None else "martin11_cap",
            failureStopped=bool(account.get("failureStopped")), failureStoppedAtUs=account.get("failureStoppedAtUs"),
            stopReason=account.get("stopReason"), balanceStatus=account_status(account, failures or 0),
            stopped=bool(account.get("stopped") or account.get("failureStopped")),
            batchId=batch_id, batchIds=[batch_id], metadata=metadata,
            metadataInferred=not bool(account.get("batchId") or metadata.get("batchId")),
            observationStartUs=started, observationEndUs=self.account_last[key],
            firstFillUs=min((t["executionUs"] for t in trades), default=None),
            lastSettlementUs=max((t["releaseUs"] for t in settled), default=None),
            maxMarketLoss=max((max(0.0, -float(t["pnl"])) for t in settled), default=0.0),
            lossRunCount=run_summary["total"], ledgerPnl=account.get("pnl"), metricScope="complete_ledger")
        metrics["lossStreakBasis"] = "settled_trade_outcome"
        metrics.update(gapCoverageComplete=self.source != "legacy",
                       gapEvidence="coverage_checkpoint_ranges" if self.source == "legacy" else "explicit_data_gap_events",
                       dataGapCount=len(self.gaps[key]) if self.source != "legacy" else None,
                       explicitDataGapCount=len(self.gaps[key]), possibleGapCount=len(self.gap_evidence))
        rounds = [*self.rounds[key]]
        metrics['recovery'] = round_summary(rounds, account)
        if key in self.active_round:
            rounds.append(dict(self.active_round[key]))
        derived = dict(metrics=metrics, curve=curve, lossRuns=runs, lossRunSummary=run_summary,
                       trades=[] if history else sorted(trades, key=lambda t: t["executionUs"], reverse=True),
                       rounds=list(reversed(rounds)), failures=list(reversed(self.failures[key])))
        self.cache[key] = version, derived
        return derived


class PaperAnalyticsObserver:
    def __init__(self, journal: Path, source):
        self.journal = Path(journal)
        self.index = PaperLedgerIndex(source)
        self.offset = 0
        self.identity = None
        self.status = "waiting"
        self.error = None
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.demand = threading.Event()
        self.focus_until = 0
        self.last_commit = perf_counter()
        self.throttled = False
        self.isolated = False
        self.histories = OrderedDict()
        # Publish only committed versions, never a worker's uncommitted tail.
        self.published = None
        self.history_lock = threading.Lock()
        self.checkpoint = AnalysisIndex(journal, "paper", dict(version="paper-index-2", source=source))
        self.views = AnalysisViews()

    def _publish(self):
        self.published = (self.offset, dict(self.index.versions), self.index.gap_version,
                          self.index.last_us, tuple(sorted(self.index.fingerprints)), self.index.events)

    def _checkpoint_state(self):
        return {key: value for key, value in vars(self.index).items() if key not in TRANSIENT}

    def refresh(self):
        with self.lock:
            if self.status == "error":
                return
            try:
                if not self.journal.exists():
                    return
                if not self.checkpoint.attempted:
                    cached = self.checkpoint.load()
                    if cached is not None:
                        try:
                            restored = PaperLedgerIndex(self.index.source)
                            fields = tuple(key for key in vars(restored) if key not in TRANSIENT)
                            restore_fields(restored, cached[1], fields)
                        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                            self.checkpoint.reset("账户分析索引结构不匹配，正在重建")
                        else:
                            self.index, self.offset = restored, cached[0]
                            self._publish()
                            self.checkpoint.mode = "indexed"
                    self.checkpoint.attach(self.index)
                stat = self.journal.stat()
                identity = stat.st_dev, stat.st_ino
                if self.identity is not None and (identity != self.identity or stat.st_size < self.offset):
                    raise ValueError("原账本被替换或截断，分析暂停；原数据未修改")
                self.identity = identity
                if stat.st_size == self.offset:
                    self.status = "ready"
                    self.checkpoint.note("ready", self.offset, self.index.events)
                    return
                with self.journal.open("rb") as stream, self.checkpoint.replay_reads():
                    self.checkpoint.note("reading", self.offset, self.index.events)
                    stream.seek(self.offset)
                    limit = self.offset + 8 * 1024 * 1024
                    deadline = perf_counter() + (HISTORY_SLICE_SECONDS / 4 if self.throttled else HISTORY_SLICE_SECONDS)
                    if self.isolated:
                        deadline = perf_counter() + .12
                    while self.offset < limit and not self.stop_event.is_set():
                        line = stream.readline(2 * 1024 * 1024)
                        if len(line) == 2 * 1024 * 1024 and not line.endswith(b"\n"):
                            raise ValueError("账本单行超过2MiB，分析暂停")
                        if not line or not line.endswith(b"\n"):
                            break
                        self.index.consume(json.loads(line))
                        self.offset += len(line)
                        if perf_counter() >= deadline:
                            break
                self.status = "replaying" if self.offset < stat.st_size else "ready"
                self.error = None
                # The original journal is durable. Bound uncommitted deltas by
                # bytes and time; flush on catch-up and on graceful shutdown.
                committed = (self.checkpoint.header or {}).get('offset', 0)
                threshold = REPLAY_BYTES if self.isolated else CHECKPOINT_BYTES
                if self.offset > committed and (self.status == 'ready' or
                        (self.isolated and (not committed or len(self.checkpoint.pending) >= REPLAY_TRADES)) or
                        self.offset - committed >= threshold or
                        perf_counter() - self.last_commit >= CHECKPOINT_SECONDS):
                    self.checkpoint.note("saving_index", self.offset, self.index.events)
                    self._save_index()
                self.checkpoint.note("ready" if self.status == "ready" else "reading", self.offset, self.index.events)
            except Exception as exc:
                self.status, self.error = "error", f"{type(exc).__name__}: {exc}"
                self.checkpoint.note("error", self.offset, self.index.events, error=self.error)

    def _save_index(self):
        if self.offset == (self.checkpoint.header or {}).get('offset', 0):
            return
        if self.checkpoint.save(self.offset, self._checkpoint_state(), force=True, accounts=self.index.persist_accounts,
                                changed=self.index.changed_sections):
            self._publish()
            self.index.persist_accounts.clear()
            for keys in self.index.changed_sections.values():
                keys.clear()
            self.last_commit = perf_counter()

    def progress(self):
        return dict(self.checkpoint.status(), status=self.status, error=self.error, throttled=self.throttled)

    def _request(self):
        self.focus_until = perf_counter() + 10
        self.demand.set()

    def start(self, *, lazy=False, warm_after=None, health_provider=None):
        if not lazy:
            self._request()
        def run():
            if not self.demand.is_set():
                warm_at = perf_counter() + warm_after if warm_after is not None else None
                while not self.demand.wait(.2):
                    if self.stop_event.is_set():
                        return
                    if warm_at is not None and perf_counter() >= warm_at:
                        break
            while not self.stop_event.is_set():
                focused = perf_counter() < self.focus_until
                runtime = (health_provider() or {}).get('runtime', {}) if health_provider else {}
                self.throttled = bool(runtime.get('stale') or (runtime.get('eventLoopLagMs') or 0) > 100
                                      or (runtime.get('heartbeatAgeSeconds') or 0) > 2)
                previous = self.offset
                gate = DETAIL_GATE if focused and not self.throttled else HISTORY_GATE
                if not gate.acquire(timeout=.2):
                    continue
                try:
                    if self.stop_event.is_set():
                        break
                    self.refresh()
                finally:
                    gate.release()
                delay = .25 if self.throttled else .02 if focused or self.isolated else .12
                if self.status != 'replaying':
                    delay = 2
                elif previous == self.offset:
                    delay = .5  # Incomplete final line, wait for the journal writer.
                self.stop_event.wait(delay)
        self.thread = threading.Thread(target=run, daemon=True, name=f"paper-analytics-{self.index.source}")
        self.thread.start()

    def stop(self):
        self.views.stop()
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
        if not self.thread or not self.thread.is_alive():
            with self.lock:
                if self.status in {"ready", "replaying"}:
                    self._save_index()

    def execution_query(self, account_id, *, trade_page=1, trade_page_size=30):
        """Evidence-only view avoids re-sampling the full equity chart."""
        self._request()
        if self.isolated:
            if self.checkpoint.header and self.status in ('ready', 'replaying'):
                return self._committed(account_id, evidence=True, trade_page=trade_page, trade_page_size=trade_page_size)
            return dict(meta=dict(status=self.status, complete=False, error=self.error, accountPending=True),
                        metrics=dict(accountId=account_id), trades=[], executionDiagnostics=[], executionCounts={})
        with self.lock:
            if account_id not in self.index.accounts and self.status in {"waiting", "replaying"}:
                return dict(meta=dict(status=self.status, complete=False, error=self.error, accountPending=True),
                    metrics=dict(accountId=account_id), trades=[], executionDiagnostics=[], executionCounts={})
            frozen = self._freeze(account_id)
        derived = frozen.derived(account_id)
        self._remember(frozen, account_id)
        trades, paging = paginate(derived["trades"], trade_page, trade_page_size)
        return dict(meta=dict(frozen.read_meta), metrics=dict(accountId=account_id), trades=trades, tradesPage=paging,
            executionDiagnostics=list(reversed(frozen.execution_diagnostics[account_id])),
            executionCounts=dict(frozen.execution_counts[account_id]))

    def _freeze(self, key):
        """Copy one account quickly; curves/sorting never hold the reader lock."""
        view = copy(self.index)
        view.read_meta = dict(status=self.status, complete=self.status == "ready", error=self.error, sourceBytes=self.offset)
        view.accounts = dict(self.index.accounts)
        view.versions = Counter(self.index.versions)
        view.account_first, view.account_last = dict(self.index.account_first), dict(self.index.account_last)
        view.gap_evidence = list(self.index.gap_evidence)
        view.fingerprints = set(self.index.fingerprints)
        for field in ("gaps", "failures", "rounds", "active_round", "metadata", "execution_diagnostics", "execution_counts"):
            value = getattr(self.index, field).get(key)
            if field == "gaps":
                frozen = set(value or ())
            elif field in {"failures", "rounds", "execution_diagnostics"}:
                frozen = [dict(item) for item in (value or ())]
            else:
                frozen = dict(value or {})
            setattr(view, field, defaultdict(dict if field in {"active_round", "metadata", "execution_counts"} else list,
                {key: frozen}) if field != "active_round" or value is not None else {})
        cached = self.index.cache.get(key)
        valid = cached and cached[0] == (self.index.versions[key], self.index.gap_version)
        # A concurrent reader may replace the shared cache after this freeze.
        # Keep the captured result together with its version and trade snapshot.
        view.cache = {key: cached} if valid else {}
        view.trades = {key: {} if valid else dict(self.index.trades[key].items())}
        return view

    def _remember(self, frozen, key):
        cached = frozen.cache.get(key)
        with self.lock:
            if cached and cached[0] == (self.index.versions[key], self.index.gap_version):
                self.index.cache[key] = cached

    def _recent_events(self):
        """One bounded, read-only tail preview shared by accounts in a source."""
        result = defaultdict(list)
        with self.journal.open('rb') as stream:
            start = max(0, stream.seek(0, 2) - PREVIEW_BYTES)
            stream.seek(start)
            lines = stream.read(PREVIEW_BYTES).split(b'\n')
        # Ignore a possibly cut first line and a writer's unfinished last line.
        for line in reversed(lines[int(start > 0):-1]):
            if b'FILLED' not in line and b'SETTLED' not in line:
                continue
            row = json.loads(line)
            key = row.get('accountId')
            if key and row.get('type') in ('FILLED', 'SETTLED') and len(result[key]) < 5:
                result[key].append({name: row.get(name) for name in
                                    ('type', 'atUs', 'marketId', 'side', 'cost', 'pnl')})
        return dict(result)

    def _committed(self, key, *, evidence=False, **options):
        """Read just this owner from a stable commit, independently of ongoing replay."""
        started_at = perf_counter()
        with self.history_lock:
            if key not in self.histories:
                self.checkpoint.ensure_trade_order(encode(key))
            with self.checkpoint.account_snapshot(key, compact=options.get('compact', False)) as (db, owner, offset, state):
                view = PaperLedgerIndex(self.index.source)
                for field, value in state.items():
                    current = getattr(view, field)
                    if isinstance(current, dict):
                        current.update(value)
                    else:
                        setattr(view, field, value)
                complete = self.status == 'ready' and offset == self.offset == self.journal.stat().st_size
                view.read_meta = dict(status='ready' if complete else 'replaying', complete=complete,
                                      sourceBytes=offset, error=self.error, metricScope='complete_ledger' if complete else 'indexed_prefix')
                if key not in view.accounts:
                    if complete and key not in (options.get('display_accounts') or {}) and not evidence:
                        raise ValueError('未知账户，完整原账本中未找到该账户')
                    return dict(meta=dict(view.read_meta, accountPending=True, complete=False, progress=self.progress()),
                                metrics=dict(accountId=key), trades=[], executionDiagnostics=[], executionCounts={},
                                curve=[], lossRuns=[], rounds=[])
                count = db.execute('SELECT count(*) FROM trade_order WHERE owner=?', (owner,)).fetchone()[0]
                _, paging = paginate(range(count), options['trade_page'], options['trade_page_size'])
                view.trade_page = ([] if options.get('overview') and not evidence else
                                   list(self.checkpoint.trade_rows(db, owner, page=paging))), paging
                if evidence:
                    return dict(meta=view.read_meta, metrics=dict(accountId=key), trades=view.trade_page[0],
                                tradesPage=paging, executionDiagnostics=list(reversed(view.execution_diagnostics[key])),
                                executionCounts=dict(view.execution_counts[key]))
                history = self.histories.pop(key, None) or AccountHistory()
                indexed_at = perf_counter()
                a = view.accounts[key]
                capital = D(str(a.get('initialCapital') or ('100' if view.source == 'legacy' and a.get('sizing') == 'fixed' else '2047')))
                version = (view.versions[key], view.gap_version)
                if getattr(history, 'version', None) != version:
                    history.update(self.checkpoint.trade_rows(db, owner, after=history.events), view.events,
                                   view.gaps[key], capital, int(a.get('startedUs') or view.account_first[key]))
                    history.version = version
                    history.derived_cache = {}
                view.cache = history.derived_cache
                if len(history.trades) != count:
                    raise ValueError('成交索引笔数不符，请重新读取')
                self.histories[key] = view.history = history
                while len(self.histories) > 4:
                    self.histories.popitem(last=False)
                view.trades[key] = history.trades
            result = self.query(key, _frozen=view, **options)
            result['meta']['timingMs'] = dict(index=round((indexed_at-started_at)*1000, 2),
                                               aggregate=round((perf_counter()-indexed_at)*1000, 2))
            return result

    def query(self, account_id="", *, page=1, page_size=30, filters=None, sizing="", defer=False,
              loss_page=1, loss_page_size=50, trade_page=1, trade_page_size=50,
              round_page=1, round_page_size=50, curve_limit=400, display_accounts=None, compact=False, overview=False,
              known_view='', _frozen=None):
        overview = bool(compact and overview and account_id)
        self._request()
        if defer:
            if account_id and self.status == 'error':
                # Never attempt a full, uncommitted in-memory fallback after a
                # real replay failure. Keep the specific cause visible.
                return dict(meta=dict(status='error', error=self.error, accountPending=True,
                                      complete=False, progress=self.progress()),
                            metrics=dict(accountId=account_id), curve=[], trades=[], rounds=[], lossRuns=[])
            committed = self.isolated and account_id and self.checkpoint.header and self.status in ('ready', 'replaying')
            if account_id and self.status in {'waiting', 'replaying'} and not committed:
                # Don't keep computing curves from an obsolete prefix. Show
                # current account state and recent events until caught up.
                progress = self.progress()
                recent, pending = {}, False
                if progress['totalBytes']:
                    done, recent = self.views.get(('preview', int(perf_counter() // 30)),
                                                   self._recent_events, resource='preview')
                    pending = not done
                return dict(meta=dict(status=progress['status'], complete=False, accountPending=True,
                                      previewPending=pending, progress=progress),
                            metrics=dict(accountId=account_id), recentEvents=(recent or {}).get(account_id, []),
                            curve=[], trades=[], rounds=[], lossRuns=[])
            options = dict(page=page, page_size=page_size, filters=filters, sizing=sizing,
                loss_page=loss_page, loss_page_size=loss_page_size, trade_page=trade_page, trade_page_size=trade_page_size,
                round_page=round_page, round_page_size=round_page_size, curve_limit=curve_limit, display_accounts=display_accounts,
                compact=compact, overview=overview)
            display = (display_accounts or {}).get(account_id, {})
            labels = {key: display.get(key) for key in ("batchId", "batchLabel", "name", "definitionVersion",
                "executionModelVersion", "feeModelVersion", "executionPolicyVersion", "enabledAtUs")}
            published = self.published if committed and self.status == 'ready' else None
            if published and published[0] != self.checkpoint.header['offset']:
                published = None
            revision = (('owner', published[1].get(account_id), published[2]) if published else
                        ('offset', self.checkpoint.header['offset']) if committed else ('live', self.index.versions[account_id]))
            key = (account_id, revision, self.index.gap_version if not committed else 0, self.status,
                   json.dumps({**options, "display_accounts": labels}, sort_keys=True, default=str))
            queued = perf_counter()
            def calculate():
                start = perf_counter()
                value = self.query(account_id, **options)
                value['meta'].setdefault('timingMs', {})['queue'] = round((start-queued)*1000, 2)
                if compact and published and value['meta'].get('complete'):
                    value['meta']['viewId'] = uuid4().hex
                return value
            ready, value = self.views.get(key, calculate, resource=(account_id, key[-1]),
                                          wait_seconds=.035 if committed and compact else 0)
            if ready:
                # Financial data stays pinned to its own cursor. Progress is a
                # live measurement, not the snapshot from a cached calculation.
                progress = self.progress()
                value = dict(value, meta=dict(value['meta'], progress=progress))
                if published and not value['meta'].get('complete'):
                    # The next append can land between scheduling and reading SQLite.
                    # A prefix must not stay cached forever under a ready owner key.
                    self.views.forget_completed(key)
                if published and value['meta'].get('complete') and published[0] >= value['meta']['sourceBytes']:
                    # Different accounts can advance the observation clock without changing this ledger.
                    end = published[3]
                    value['meta'].update(sourceBytes=published[0], lastUs=end, fingerprints=list(published[4]),
                                         accountVersion=published[1].get(account_id), events=published[5])
                    if end and 'observationStartUs' in value['metrics']:
                        days = max(0, end - value['metrics']['observationStartUs']) / DAY_US
                        value['metrics'] = dict(value['metrics'], lastObservedAtUs=end, observationEndUs=end,
                                                observationDays=days, observationSpanDays=days)
                if self.isolated and value['meta'].get('complete') and progress['totalBytes'] > value['meta']['sourceBytes']:
                    return dict(value, meta=dict(value['meta'], complete=False, status='replaying',
                                metricScope='indexed_prefix'),
                                metrics=dict(value['metrics'], metricScope='indexed_prefix'))
                if compact and known_view and value['meta'].get('complete') and known_view == value['meta'].get('viewId'):
                    return dict(meta=dict(value['meta'], unchanged=True), metrics=value['metrics'])
                return value
            return dict(meta=dict(status=self.status, complete=False, accountPending=True,
                detailPending=True, progress=dict(self.checkpoint.status(), detailPhase="calculating")),
                metrics=dict(accountId=account_id), curve=[], trades=[], rounds=[], lossRuns=[])
        if account_id and _frozen is None:
            if self.isolated and self.checkpoint.header and self.status in ('ready', 'replaying'):
                return self._committed(account_id, loss_page=loss_page, loss_page_size=loss_page_size,
                    trade_page=trade_page, trade_page_size=trade_page_size, round_page=round_page,
                    round_page_size=round_page_size, curve_limit=curve_limit, display_accounts=display_accounts, compact=compact, overview=overview)
            with self.lock:
                frozen = self._freeze(account_id)
            result = self.query(account_id, page=page, page_size=page_size, filters=filters, sizing=sizing,
                loss_page=loss_page, loss_page_size=loss_page_size, trade_page=trade_page, trade_page_size=trade_page_size,
                round_page=round_page, round_page_size=round_page_size, curve_limit=curve_limit,
                display_accounts=display_accounts, compact=compact, overview=overview, _frozen=frozen)
            self._remember(frozen, account_id)
            return result
        with nullcontext() if _frozen is not None else self.lock:
            index = _frozen or self.index
            meta = dict(source=index.source, status=self.status, error=self.error,
                sourceBytes=self.offset, events=index.events, firstUs=index.first_us,
                progress=self.checkpoint.status(),
                lastUs=index.last_us, complete=self.status == "ready", readOnly=True,
                resumeMode=self.checkpoint.mode,
                metricScope="complete_ledger", fingerprints=sorted(index.fingerprints))
            if _frozen is not None:
                meta.update(index.read_meta)
            def public_metrics(derived):
                metrics = dict(derived["metrics"])
                metrics['metricScope'] = meta['metricScope']
                # The live state's additive display metadata also describes
                # accounts whose historical journal predates metadata fields.
                display = (display_accounts or {}).get(metrics["accountId"], {})
                metadata_keys = ("batchId", "batchLabel", "definitionVersion", "executionModelVersion",
                                 "feeModelVersion", "executionPolicyVersion", "enabledAtUs")
                metadata = {**metrics["metadata"], **{key: display[key] for key in metadata_keys if key in display}}
                metrics["metadata"] = metadata
                metrics.update({key: value for key, value in metadata.items() if key in metadata_keys})
                if display.get("name"):
                    metrics["name"] = display["name"]
                metrics["batchIds"] = [metrics["batchId"]]
                if display.get("batchId"):
                    metrics["metadataInferred"] = False
                end = index.last_us or metrics["observationEndUs"]
                metrics["observationEndUs"] = end
                metrics["observationDays"] = max(0, end - metrics["observationStartUs"]) / DAY_US
                metrics["observationSpanDays"] = metrics["observationDays"]
                metrics["lastObservedAtUs"] = end
                metrics["observationCoverage"] = "span_only"
                return metrics
            if not account_id:
                rows = [public_metrics(index.derived(key)) for key in index.accounts]
                if sizing:
                    if sizing not in {"fixed", "martin11"}:
                        raise ValueError("不支持的账本")
                    rows = [row for row in rows if row["sizing"] == sizing]
                rows = filter_rows(rows, filters)
                rows.sort(key=lambda row: row["id"])
                rows, paging = paginate(rows, page, page_size)
                return dict(meta=meta, rows=rows, **paging)
            if account_id not in index.accounts and (
                    meta["status"] in {"waiting", "replaying"} or account_id in (display_accounts or {})):
                return dict(meta=dict(meta, accountPending=True, complete=False), metrics=dict(accountId=account_id),
                    curve=[], trades=[], rounds=[], lossRuns=[])
            derived = index.derived(account_id)
            # Only for a requested ladder account, not for the ranking or trade pages.
            if derived['metrics']['sizing'] == 'martin11' and 'risk' not in derived:
                derived['risk'] = risk_review(index.trades[account_id].values(), derived['rounds'],
                                              derived['metrics']['maxDrawdownEvent'])
            loss, loss_paging = paginate(list(reversed(derived["lossRuns"])), loss_page, loss_page_size)
            trades, trade_paging = index.trade_page if hasattr(index, 'trade_page') else paginate(derived["trades"], trade_page, trade_page_size)
            audits = []
            if overview:
                trades = []
                meta['overview'] = True
            elif compact:
                audits = [fee_review(trade) for trade in trades]
                trades = [{k: v for k, v in trade.items() if k != 'executionEvidence'} for trade in trades]
            rounds, round_paging = paginate(derived["rounds"], round_page, round_page_size)
            failures, failure_paging = paginate(derived["failures"], loss_page, loss_page_size)
            evidence, evidence_paging = paginate(list(reversed(index.gap_evidence)), loss_page, loss_page_size)
            sampled = index.history.sample(curve_limit) if hasattr(index, 'history') else sample_curve(derived["curve"], ("pnl",), curve_limit)
            return dict(meta=meta, metrics=public_metrics(derived), curve=sampled, feeAudits=audits,
                risk=derived.get('risk'),
                curveInfo=dict(totalPoints=len(derived["curve"]), returnedPoints=len(sampled),
                    sampled=len(sampled) < len(derived["curve"]), preserves="extrema_and_max_drawdown"),
                lossRuns=[] if overview else loss, lossRunsPage=loss_paging, lossRunSummary=derived["lossRunSummary"],
                lossRunBasis="settled_trade_outcome",
                trades=trades, tradesPage=trade_paging, rounds=[] if overview else rounds, roundsPage=round_paging,
                failures=failures, failuresPage=failure_paging,
                executionDiagnostics=[] if compact else list(reversed(index.execution_diagnostics[account_id])),
                executionCounts=dict(index.execution_counts[account_id]),
                gapEvidence=evidence, gapEvidencePage=evidence_paging)
