"""Read-only, incremental pair observation over the existing inventory journal.

No orders, account mutations, extra feeds or per-pair market-data files. Each
monetary event updates only pairs containing its strategy, within one sizing.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import Future
from copy import copy
from decimal import Decimal as D
from itertools import combinations
import json
from pathlib import Path
import threading
from time import perf_counter

from .analysis_checkpoint import HISTORY_GATE, HISTORY_SLICE_SECONDS, restore_fields
from .analysis_index import AnalysisIndex, AnalysisViews
from .paper_analytics import (DAY_US, FILTER_FIELDS, account_status, equity_curve, filter_rows,
                              loss_runs, paginate, parse_filters, sample_curve)


VERSION = "combinations-v1"
PAIR_CAPITAL = D(4094)  # Two original paper accounts, each funded with 2047U.
COUNTS = ("markets", "legAMarkets", "legBMarkets", "bothMarkets", "oppositeMarkets",
          "sameSideMarkets", "nonOverlapMarkets", "onlyAMarkets", "onlyBMarkets",
          "pendingMarkets", "settledMarkets", "bothWon", "bothLost", "aWonBLost", "aLostBWon")
AMOUNTS = ("aPnl", "bPnl", "pnl", "onlyAPnl", "onlyBPnl", "aLoss", "bLoss",
           "aOffset", "bOffset", "pairedNetPnl", "matchedQuantity", "oppositeNetPnl", "lockedCost")


def contribution(a, b):
    """One market; abstention and unsettled positions are never losses."""
    r = dict.fromkeys(COUNTS, 0) | dict.fromkeys(AMOUNTS, D(0))
    if not a and not b:
        return r
    r["markets"] = 1
    r["legAMarkets"], r["legBMarkets"] = int(bool(a)), int(bool(b))
    closed = all(t.get("pnl") is not None for t in (a, b) if t)
    r["settledMarkets"], r["pendingMarkets"] = int(closed), int(not closed)
    for prefix, trade in (("a", a), ("b", b)):
        if trade:
            pnl = trade.get("pnl")
            if pnl is None:
                r["lockedCost"] += trade["cost"]
            else:
                r[f"{prefix}Pnl"] = pnl
                r[f"{prefix}Loss"] = max(D(0), -pnl)
    r["pnl"] = r["aPnl"] + r["bPnl"]
    if not a or not b:
        key = "A" if a else "B"
        r[f"only{key}Markets"] = 1
        r[f"only{key}Pnl"] = r["aPnl" if a else "bPnl"]
        return r
    r["bothMarkets"] = 1
    overlap = max(a["executionUs"], b["executionUs"]) < min(
        a.get("releaseUs") or float("inf"), b.get("releaseUs") or float("inf"))
    opposite = overlap and a["side"] != b["side"]
    r["oppositeMarkets"] = int(opposite)
    r["sameSideMarkets"] = int(overlap and not opposite)
    r["nonOverlapMarkets"] = int(not overlap)
    if closed:
        if a["winner"] != b["winner"]:
            raise ValueError("同场两腿官方结算方向不一致")
        outcome = ("bothWon" if a["won"] and b["won"] else "bothLost" if not a["won"] and not b["won"]
                   else "aWonBLost" if a["won"] else "aLostBWon")
        r[outcome] = 1
        if opposite:
            r["oppositeNetPnl"] = r["pnl"]
            r["aOffset"] = min(r["aLoss"], max(D(0), r["bPnl"]))
            r["bOffset"] = min(r["bLoss"], max(D(0), r["aPnl"]))
    if opposite:
        q = min(a["quantity"], b["quantity"])
        r["matchedQuantity"] = q
        r["pairedNetPnl"] = q * (1 - a["cost"] / a["quantity"] - b["cost"] / b["quantity"])
    return r


def performance(pnl, peak, trough, drawdown, market_loss):
    """Settled returns only; committed position costs are not realized losses."""
    return dict(capital=float(PAIR_CAPITAL), returnRate=float(pnl / PAIR_CAPITAL),
                currentDrawdown=float(peak - pnl), maxDrawdown=float(drawdown),
                maxNetLoss=float(max(D(0), -trough)), maxMarketLoss=float(market_loss))


class Pair:
    def __init__(self):
        self.totals = contribution(None, None)
        self.peak = self.trough = self.drawdown = self.max_locked = D(0)
        self.market_losses = {}
        self.max_market_loss = D(0)
        self.last_at = None
        self.prior = (D(0), D(0), D(0), D(0))

    def change(self, before, after):
        for key in self.totals:
            self.totals[key] += after[key] - before[key]
        # A late peer fill can turn an exclusive, settled market back into a
        # pending pair. Keep loss counts so its provisional maximum is removed.
        old_loss, new_loss = (max(D(0), -r["pnl"]) if r["settledMarkets"] else D(0)
                              for r in (before, after))
        if old_loss != new_loss:
            if old_loss:
                remaining = self.market_losses[old_loss] - 1
                if remaining:
                    self.market_losses[old_loss] = remaining
                else:
                    del self.market_losses[old_loss]
            if new_loss:
                self.market_losses[new_loss] = self.market_losses.get(new_loss, 0) + 1
            if old_loss == self.max_market_loss and old_loss not in self.market_losses:
                self.max_market_loss = max(self.market_losses, default=D(0))
            else:
                self.max_market_loss = max(self.max_market_loss, new_loss)

    def observe(self, at):
        # A journal batch can be split during a concurrent append. Re-observing
        # the same timestamp replaces its sample rather than inventing a dip
        # between two legs settled together.
        at = max(at, self.last_at or at)
        if self.last_at == at:
            self.peak, self.trough, self.drawdown, self.max_locked = self.prior
        else:
            self.prior = (self.peak, self.trough, self.drawdown, self.max_locked)
        self.peak = max(self.peak, self.totals["pnl"])
        self.trough = min(self.trough, self.totals["pnl"])
        self.drawdown = max(self.drawdown, self.peak - self.totals["pnl"])
        self.max_locked = max(self.max_locked, self.totals["lockedCost"])
        self.last_at = at


class CombinationIndex:
    cache_fields = ("accounts", "trades", "account_metadata", "account_first", "gaps", "failure_events",
                    "fingerprint", "first_us", "last_us", "pending_at", "events", "fills", "settlements", "account_versions")

    def __init__(self, definitions, expected_fingerprint=None):
        self.definitions = {s["id"]: s for s in definitions}
        self.rules = sorted(self.definitions)
        self.pairs = {(sizing, a, b): Pair() for sizing in ("fixed", "martin11")
                      for a, b in combinations(self.rules, 2)}
        self.accounts, self.trades = {}, defaultdict(dict)
        self.account_metadata, self.account_first = {}, {}
        self.gaps, self.failure_events = defaultdict(set), defaultdict(list)
        self.fingerprint = expected_fingerprint
        self.first_us = self.last_us = None
        self.pending_at, self.dirty = None, set()
        self.row_cache, self.changed_rows = {}, set(self.pairs)
        self.events = self.fills = self.settlements = 0
        self.account_versions = Counter()
        self.persist_accounts, self.persist_pairs = set(), set()

    def checkpoint_state(self):
        self.flush()
        return dict(fields={key: getattr(self, key) for key in self.cache_fields},
                    pairs={key: vars(pair) for key, pair in self.pairs.items()})

    def restore_checkpoint(self, state):
        if set(state) != {"fields", "pairs"} or set(state["pairs"]) != set(self.pairs):
            raise ValueError("组合缓存的策略集合已改变")
        for key, values in state["pairs"].items():
            pair = Pair()
            restore_fields(pair, values, tuple(vars(pair)))
            if set(pair.totals) != set(contribution(None, None)):
                raise ValueError("组合缓存的金额字段已改变")
            self.pairs[key] = pair
        restore_fields(self, state["fields"], self.cache_fields)

    def flush(self):
        self.changed_rows.update(self.dirty)
        for key in self.dirty:
            self.pairs[key].observe(self.pending_at)
        self.dirty.clear()

    def consume(self, row):
        fingerprint = row.get("fingerprint")
        if not fingerprint or (self.fingerprint and fingerprint != self.fingerprint):
            raise ValueError("组合观察发现混合规则指纹，保留原策略账本并停止汇总")
        self.fingerprint = fingerprint
        at = int(row["atUs"])
        if self.pending_at is not None and at != self.pending_at:
            self.flush()
        self.pending_at = at
        previous_first = self.first_us
        self.first_us = min(self.first_us or at, at)
        if self.first_us != previous_first:
            # Untraded pairs use the global observation start as a fallback.
            self.changed_rows.update(self.pairs)
        self.last_us = max(self.last_us or at, at)
        self.events += 1
        a = row.get("account")
        if not a:
            return
        rule, sizing = a["rule"], a["sizing"]
        if rule not in self.definitions or sizing not in ("fixed", "martin11"):
            raise ValueError("组合观察发现未知策略或账本")
        previous = self.accounts.get((sizing, rule), {})
        account_key = sizing, rule
        self.persist_accounts.add(account_key)
        prior_metadata = self.account_metadata.get(account_key, {})
        prior_first = self.account_first.get(account_key)
        self.account_first[account_key] = min(self.account_first.get(account_key, at), at)
        if isinstance(row.get("metadata"), dict):
            self.account_metadata[account_key] = {**self.account_metadata.get(account_key, {}), **row["metadata"]}
        if row.get("type") == "DATA_GAP":
            self.gaps[account_key].add(at)
        if int(a.get("capLossCycles", 0)) > int(previous.get("capLossCycles", 0)):
            self.failure_events[account_key].append(dict(atUs=at, ts=at, marketId=row.get("marketId"),
                count=int(a["capLossCycles"]) - int(previous.get("capLossCycles", 0)),
                stopped=bool(a.get("failureStopped")), reason=a.get("stopReason") or "11档失败"))
        if a.get("failureStopped") and not previous.get("failureStopped") and self.failure_events[account_key]:
            self.failure_events[account_key][-1].update(stopped=True, stoppedAtUs=a.get("failureStoppedAtUs") or at)
        fields = ("maxDrawdown", "capLossCycles", "stopped", "maxLossStreak", "failureStopped",
                  "failureStoppedAtUs", "stopReason", "cash", "startedUs", "initialCapital", "batchId", "position")
        if (not previous or row.get('type') in {'DATA_GAP', 'FILLED', 'SETTLED', 'FAILURE_STOP'} or
                prior_first != self.account_first[account_key] or prior_metadata != self.account_metadata.get(account_key, {}) or
                any(previous.get(k) != a.get(k) for k in fields)):
            self.account_versions[account_key] += 1
            self.changed_rows.update((sizing, *sorted((rule, other))) for other in self.rules if other != rule)
        self.accounts[sizing, rule] = a
        kind = row["type"]
        if kind not in ("FILLED", "SETTLED"):
            return
        market = row["marketId"]
        old = self.trades[sizing, rule].get(market)
        if kind == "FILLED":
            p = a["position"]
            trade = dict(marketId=market, side=row["side"], quantity=D(row["quantity"]),
                         cost=D(row["cost"]), fee=D(row["fee"]), executionUs=int(p["executionUs"]),
                         endUs=int(p["market"]["endUs"]), pnl=None, releaseUs=None)
            if trade["side"] not in ("UP", "DOWN") or trade["quantity"] <= 0 or trade["cost"] <= 0:
                raise ValueError("成交方向、份额或成本无效")
            if old:
                if all(old[k] == v for k, v in trade.items() if k not in ("pnl", "releaseUs")):
                    return
                raise ValueError("同账户同场有重复成交，组合汇总已暂停")
            self.fills += 1
        else:
            if not old:
                raise ValueError("结算缺少原始成交，不能用页面最近订单补算")
            trade = dict(old, pnl=D(row["pnl"]), releaseUs=at,
                         winner=row["winner"], won=bool(row["won"]))
            if trade["won"] != (trade["side"] == trade["winner"]):
                raise ValueError("结算胜负与方向不一致")
            expected = (trade["quantity"] if trade["won"] else D(0)) - trade["cost"]
            if abs(expected - trade["pnl"]) > D("1e-12"):
                raise ValueError("结算金额与原始成交不一致")
            if old["pnl"] is not None:
                if old == trade:
                    return
                raise ValueError("同场重复结算内容不一致")
            self.settlements += 1
        unpaired = {}
        for other in self.rules:
            if other == rule:
                continue
            left, right = sorted((rule, other))
            peer = self.trades[sizing, other].get(market)
            is_left = rule == left
            if peer is None:
                # Most rules abstain in a market. The same one-leg amounts can
                # be reused for every absent peer on this side of the pair.
                if is_left not in unpaired:
                    unpaired[is_left] = ((contribution(old, None), contribution(trade, None)) if is_left
                        else (contribution(None, old), contribution(None, trade)))
                before, after = unpaired[is_left]
            else:
                before = contribution(old, peer) if is_left else contribution(peer, old)
                after = contribution(trade, peer) if is_left else contribution(peer, trade)
            key = sizing, left, right
            self.pairs[key].change(before, after)
            self.dirty.add(key)
        self.trades[sizing, rule][market] = trade

    def rows(self):
        self.flush()
        self.persist_pairs.update(self.changed_rows)
        for sizing, left, right in self.changed_rows:
            pair = self.pairs[sizing, left, right]
            r = {k: float(v) if isinstance(v, D) else v for k, v in pair.totals.items()}
            loss, offset = r["aLoss"] + r["bLoss"], r["aOffset"] + r["bOffset"]
            aa, bb = (self.accounts.get((sizing, rule), {}) for rule in (left, right))
            accounts = aa, bb
            starts = [int(a.get("startedUs") or self.account_first.get((sizing, rule)) or self.first_us or 0)
                      for a, rule in zip(accounts, (left, right))]
            batch_ids = sorted({a.get("batchId") or self.account_metadata.get((sizing, rule), {}).get("batchId")
                                or "existing-inventory" for a, rule in zip(accounts, (left, right))})
            capitals = [D(str(a.get("initialCapital") or "2047")) for a in accounts]
            capital = sum(capitals)
            failures = sum(int(a.get("capLossCycles", 0)) for a in accounts) if sizing != "fixed" else None
            statuses = [account_status(a, int(a.get("capLossCycles", 0))) for a in accounts]
            status_priority = ("failure_stopped", "insufficient_balance", "depleted", "historical_failure", "active")
            r.update(id=f"{left}~{right}", sizing=sizing, ruleA=left, ruleB=right,
                     nameA=self.definitions[left]["name"], nameB=self.definitions[right]["name"],
                     maxLockedCost=float(pair.max_locked),
                     aMaxDrawdown=float(aa.get("maxDrawdown", 0)), bMaxDrawdown=float(bb.get("maxDrawdown", 0)),
                     offsetAmount=offset, offsetRate=offset / loss if loss else None,
                     aOffsetRate=r["aOffset"] / r["aLoss"] if r["aLoss"] else None,
                     bOffsetRate=r["bOffset"] / r["bLoss"] if r["bLoss"] else None,
                     oppositeRate=r["oppositeMarkets"] / r["markets"] if r["markets"] else None,
                     exclusivePnl=r["onlyAPnl"] + r["onlyBPnl"],
                     exclusiveMarkets=r["onlyAMarkets"] + r["onlyBMarkets"],
                     failures=failures, failureConcept="none" if sizing == "fixed" else "martin11_cap",
                     stopped=any(a.get("stopped") or a.get("failureStopped") for a in accounts),
                     failureStopped=any(a.get("failureStopped") for a in accounts),
                     failureStoppedAtUs=min((a["failureStoppedAtUs"] for a in accounts if a.get("failureStoppedAtUs") is not None), default=None),
                     balanceStatus=next(status for status in status_priority if status in statuses),
                     balance=sum(float(a.get("cash", c)) for a, c in zip(accounts, capitals)),
                     initialCapital=float(capital), batchId=batch_ids[0] if len(batch_ids) == 1 else "+".join(batch_ids),
                     batchIds=batch_ids, observationStartUs=min(starts), comparableStartUs=max(starts),
                     observationEndUs=self.last_us, settledTrades=r["settledMarkets"],
                     dataGapCount=len(self.gaps[sizing, left] | self.gaps[sizing, right]),
                     maxLossStreak=max(aa.get("maxLossStreak", 0), bb.get("maxLossStreak", 0)))
            r.update(performance(pair.totals["pnl"], pair.peak, pair.trough,
                                 pair.drawdown, pair.max_market_loss))
            r.update(capital=float(capital), returnRate=r["pnl"] / float(capital) if capital else None,
                     roiPct=r["pnl"] / float(capital) * 100 if capital else None,
                     maxDrawdownPct=r["maxDrawdown"] / float(capital) * 100 if capital else None,
                     observationDays=max(0, (self.last_us or 0) - min(starts)) / DAY_US,
                     observationSpanDays=max(0, (self.last_us or 0) - min(starts)) / DAY_US,
                     lastObservedAtUs=self.last_us, observationCoverage="span_only",
                     maxLegLossStreak=r["maxLossStreak"], lossStreakBasis="max_leg_outcome_streak")
            r["drawdownReduction"] = min(r["aMaxDrawdown"], r["bMaxDrawdown"]) - r["maxDrawdown"]
            r["detailVersion"] = self.account_versions[sizing, left] + self.account_versions[sizing, right]
            self.row_cache[sizing, left, right] = r
        self.changed_rows.clear()
        return [self.row_cache[key] for key in self.pairs]

    def detail_view(self, sizing, left, right):
        """Freeze only two legs while the writer is locked, then calculate outside it.

        Trades are replaced on settlement, never edited in place. Failure-event
        dictionaries can be updated later and therefore need their own copies.
        """
        view = copy(self)
        keys = [(sizing, rule) for rule in (left, right)]
        view.trades = {key: dict(self.trades.get(key, {}).items()) for key in keys}
        view.accounts = {key: dict(self.accounts.get(key, {})) for key in keys}
        view.account_first = {key: self.account_first[key] for key in keys if key in self.account_first}
        view.gaps = {key: set(self.gaps.get(key, ())) for key in keys}
        view.failure_events = {key: [dict(event) for event in self.failure_events.get(key, ())] for key in keys}
        return view

    def detail(self, sizing, left, right, since=0, *, loss_page=1, loss_page_size=50,
               market_page=1, market_page_size=50, curve_limit=400):
        if (sizing, left, right) not in self.pairs:
            raise ValueError("未知组合")
        legs = [self.trades[sizing, rule] for rule in (left, right)]
        if since:
            legs = [{m: t for m, t in leg.items() if t["executionUs"] >= since} for leg in legs]
        markets, events = [], defaultdict(lambda: [D(0), D(0)])
        market_loss = D(0)
        for market in legs[0].keys() | legs[1].keys():
            a, b = (leg.get(market) for leg in legs)
            totals = contribution(a, b)
            if totals["settledMarkets"]:
                market_loss = max(market_loss, -totals["pnl"])
            for i, t in enumerate((a, b)):
                if t and t["pnl"] is not None:
                    events[t["releaseUs"]][i] += t["pnl"]
            def public(t):
                return {k: float(v) if isinstance(v, D) else v for k, v in t.items()} if t else None
            markets.append(dict(marketId=market, a=public(a), b=public(b),
                                atUs=max(t["executionUs"] for t in (a, b) if t),
                                executionUs=min(t["executionUs"] for t in (a, b) if t),
                                releaseUs=max((t["releaseUs"] or 0) for t in (a, b) if t) if totals["settledMarkets"] else None,
                                pnl=float(totals["pnl"]), pending=bool(totals["pendingMarkets"]),
                                kind="反向对冲" if totals["oppositeMarkets"] else "同向叠加" if totals["sameSideMarkets"]
                                else "先后参与" if a and b else "仅A" if a else "仅B"))
        curves, a_pnl, b_pnl, peak, trough, drawdown = [], D(0), D(0), D(0), D(0), D(0)
        peak_at, dd_start, dd_end = None, None, None
        for at, (da, db) in sorted(events.items()):
            a_pnl, b_pnl = a_pnl + da, b_pnl + db
            pnl = a_pnl + b_pnl
            if pnl > peak or (peak_at is None and pnl == peak):
                peak, peak_at = pnl, at
            if peak - pnl > drawdown:
                drawdown, dd_start, dd_end = peak - pnl, peak_at, at
            trough = min(trough, pnl)
            curves.append(dict(atUs=at, ts=at, a=float(a_pnl), b=float(b_pnl), combined=float(pnl),
                               pnl=float(pnl), drawdown=float(peak - pnl)))
        if curves and curves[0]["combined"] != 0:
            baseline_at = min(t["executionUs"] for leg in legs for t in leg.values())
            curves.insert(0, dict(atUs=baseline_at, ts=baseline_at, a=0.0, b=0.0, combined=0.0, pnl=0.0, drawdown=0.0))
            if dd_start is None and drawdown:
                dd_start = baseline_at
        sampled = sample_curve(curves, ("a", "b", "combined"), curve_limit)
        accounts = [self.accounts.get((sizing, rule), {}) for rule in (left, right)]
        fields = ("pnl", "completedPnl", "gapPnl", "failurePnl", "stopPnl", "cyclePnl",
                  "completedRounds", "gapRounds", "capLossCycles", "maxLossStreak", "maxDrawdown", "cash", "step", "stopped")
        all_gaps = set().union(*(self.gaps[sizing, rule] for rule in (left, right)))
        settled_markets = [market for market in markets if not market["pending"]]
        runs, run_summary = loss_runs(settled_markets, all_gaps)
        for run in runs:
            run["accountStopped"] = bool(run["open"] and all(a.get("stopped") or a.get("failureStopped") for a in accounts))
        run_rows, run_paging = paginate(list(reversed(runs)), loss_page, loss_page_size)
        market_rows, market_paging = paginate(sorted(markets, key=lambda x: x["atUs"], reverse=True), market_page, market_page_size)
        per_leg = []
        for rule, account, leg in zip((left, right), accounts, legs):
            capital = D(str(account.get("initialCapital") or "2047"))
            start = max(since, int(account.get("startedUs") or self.account_first.get((sizing, rule)) or self.first_us or 0))
            _, leg_metrics = equity_curve(leg.values(), capital, start)
            leg_runs, leg_summary = loss_runs(leg.values(), self.gaps[sizing, rule])
            for run in leg_runs:
                run["accountStopped"] = bool(run["open"] and (account.get("stopped") or account.get("failureStopped")))
                run["stopReason"] = account.get("stopReason") if run["accountStopped"] else None
            leg_run_rows, leg_run_paging = paginate(list(reversed(leg_runs)), loss_page, loss_page_size)
            failures, failure_paging = paginate(list(reversed(self.failure_events[sizing, rule])), loss_page, loss_page_size)
            leg_metrics.update(rule=rule, accountId=account.get("id"), name=self.definitions[rule]["name"],
                initialCapital=float(capital), roiPct=leg_metrics["pnl"] / float(capital) * 100 if capital else None,
                maxDrawdownPct=leg_metrics["maxDrawdown"] / float(capital) * 100 if capital else None,
                balance=float(account.get("cash", capital)), balanceStatus=account_status(account, int(account.get("capLossCycles", 0))),
                failures=None if sizing == "fixed" else int(account.get("capLossCycles", 0)),
                failureStopped=bool(account.get("failureStopped")), failureStoppedAtUs=account.get("failureStoppedAtUs"),
                stopReason=account.get("stopReason"), maxLossStreak=leg_summary["maxLength"],
                observationStartUs=start, observationEndUs=self.last_us,
                observationDays=max(0, (self.last_us or start) - start) / DAY_US,
                observationSpanDays=max(0, (self.last_us or start) - start) / DAY_US,
                lastObservedAtUs=self.last_us, dataGapCount=len(self.gaps[sizing, rule]),
                observationCoverage="span_only")
            per_leg.append(dict(metrics=leg_metrics, lossRuns=leg_run_rows, lossRunsPage=leg_run_paging,
                lossRunSummary=leg_summary, failureEvents=failures, failureEventsPage=failure_paging))
        capital = sum(D(str(account.get("initialCapital") or "2047")) for account in accounts)
        perf = performance(a_pnl + b_pnl, peak, trough, drawdown, market_loss)
        perf.update(capital=float(capital), returnRate=float((a_pnl + b_pnl) / capital) if capital else None)
        observation_start = min((leg["metrics"]["observationStartUs"] for leg in per_leg), default=self.first_us or 0)
        return dict(markets=market_rows, marketsPage=market_paging,
                    marketCount=len(markets), curve=sampled, sinceUs=since,
                    pnl=float(a_pnl + b_pnl),
                    **perf,
                    initialCapital=float(capital), roiPct=float((a_pnl + b_pnl) / capital * 100) if capital else None,
                    maxDrawdownPct=float(drawdown / capital * 100) if capital else None,
                    maxDrawdownEvent=dict(startTs=dd_start, endTs=dd_end, lossU=float(drawdown)),
                    curveInfo=dict(totalPoints=len(curves), returnedPoints=len(sampled), sampled=len(sampled) < len(curves), preserves="extrema_and_max_drawdown"),
                    lossRuns=run_rows, lossRunsPage=run_paging, lossRunSummary=run_summary,
                    lossRunBasis="settled_market_net",
                    netMaxLossStreak=run_summary["maxLength"], perLeg=per_leg,
                    observationStartUs=observation_start, observationEndUs=self.last_us,
                    observationDays=max(0, (self.last_us or observation_start) - observation_start) / DAY_US,
                    observationSpanDays=max(0, (self.last_us or observation_start) - observation_start) / DAY_US,
                    lastObservedAtUs=self.last_us, dataGapCount=len(all_gaps), observationCoverage="span_only",
                    metricScope="entry_window" if since else "complete_ledger",
                    accounts=[{k: a.get(k) for k in fields} for a in accounts])


class CombinationObserver:
    """A separate reader thread; journal replay never runs on the order path."""
    # Amortize rebuilding thousands of pair rows while bounding detail-copy waits.
    replay_slice_seconds = HISTORY_SLICE_SECONDS
    detail_cache_limit = 16

    def __init__(self, journal: Path, definitions, expected_fingerprint=None):
        self.journal = journal
        self.index = CombinationIndex(definitions, expected_fingerprint)
        self.offset = 0
        self.identity = None
        self.error = None
        self.status = "waiting"
        self.last_ms = 0
        self.lock = threading.RLock()
        self.snapshot_lock = threading.Lock()
        self.detail_lock = threading.Lock()
        self.detail_cache = OrderedDict()
        self.views = AnalysisViews()
        self.revision = 0
        self.reader_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.demand = threading.Event()
        self.policy = 'continuous'
        self.request_until = 0
        self.batch_updates = False
        self.last_publish = perf_counter()
        self.checkpoint = AnalysisIndex(journal, "combinations", dict(
            version="combinations-index-2", definitions=list(self.index.definitions.values()), fingerprint=expected_fingerprint))
        self.snapshot = self.index.rows()
        self._publish()
        if self.checkpoint.path.is_file():
            # Validate just the small header. Published lists can be queried
            # before the background worker restores account/pair state.
            self.checkpoint.prepare()

    def _publish(self):
        """Replace a complete read model; list queries never acquire the writer lock."""
        published = {}
        last = self.index.last_us
        reuse = self.batch_updates and not self.index.persist_pairs and self.checkpoint.header is not None
        for sizing in ("fixed", "martin11"):
            if reuse:
                # The SQL list refreshes the observation span at query time.
                # Don't copy thousands of rows for an unchanged book.
                old = self._read(sizing)
                meta = dict(old['meta'], revision=self.revision, status=self.status, error=self.error,
                            lastUs=last, sourceBytes=self.offset, events=self.index.events,
                            complete=self.status == 'ready', progress=self.checkpoint.status())
                published[sizing] = dict(old, revision=self.revision, meta=meta)
                continue
            rows = tuple(dict(r, observationEndUs=last, lastObservedAtUs=last,
                observationDays=max(0, (last or 0) - r["observationStartUs"]) / DAY_US,
                observationSpanDays=max(0, (last or 0) - r["observationStartUs"]) / DAY_US)
                for r in self.snapshot if r["sizing"] == sizing)
            meta = dict(version=VERSION, revision=self.revision, status=self.status, error=self.error,
                fingerprint=self.index.fingerprint, firstUs=self.index.first_us, lastUs=last,
                sourceBytes=self.offset, events=self.index.events, fills=self.index.fills,
                settlements=self.index.settlements, updateMs=round(self.last_ms, 2),
                definitions=len(self.index.rules), totalPairs=len(rows),
                reversePairs=sum(r["oppositeMarkets"] > 0 for r in rows),
                exclusivePairs=sum(r["exclusiveMarkets"] > 0 for r in rows),
                failedPairs=sum((r["failures"] or 0) > 0 for r in rows),
                failureAccounts=sum(int(a.get("capLossCycles", 0)) > 0
                    for (s, _), a in self.index.accounts.items() if s == sizing),
                scope="existing-inventory", resumeMode=self.checkpoint.mode,
                progress=self.checkpoint.status(), complete=self.status == "ready",
                batchIds=sorted({batch for r in rows for batch in r["batchIds"]}))
            published[sizing] = dict(revision=self.revision, rows=rows,
                pairs={r["id"]: r for r in rows}, meta=meta)
        with self.snapshot_lock:
            self.published = published

    def _read(self, sizing):
        with self.snapshot_lock:
            return self.published[sizing]

    def refresh(self):
        with self.reader_lock:
            started = perf_counter()
            changed = False
            try:
                if not self.journal.exists():
                    return
                if not self.checkpoint.attempted:
                    self.checkpoint.note("restoring_index", self.offset, self.index.events)
                    cached = self.checkpoint.load()
                    if cached is not None:
                        try:
                            restored = CombinationIndex(list(self.index.definitions.values()), self.index.fingerprint)
                            restored.restore_checkpoint(cached[1])
                        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                            self.checkpoint.reset("组合分析索引结构不匹配，正在重建")
                        else:
                            self.index, self.offset = restored, cached[0]
                            self.checkpoint.mode = "indexed"
                            changed = True
                    self.checkpoint.attach(self.index)
                stat = self.journal.stat()
                identity = (stat.st_dev, stat.st_ino)
                if self.identity is not None and (identity != self.identity or stat.st_size < self.offset):
                    raise ValueError("原账本被替换或截断；请重启组合观察重新核对")
                self.identity = identity
                with self.lock, self.journal.open("rb") as stream, self.checkpoint.replay_reads():
                    self.checkpoint.note("reading", self.offset, self.index.events)
                    stream.seek(self.offset)
                    limit = self.offset + 8 * 1024 * 1024
                    deadline = perf_counter() + self.replay_slice_seconds
                    while stream.tell() < limit and not self.stop_event.is_set():
                        line = stream.readline(2 * 1024 * 1024)
                        if len(line) == 2 * 1024 * 1024 and not line.endswith(b"\n"):
                            raise ValueError("账本单行超过2MiB，组合观察暂停以避免占用过多内存")
                        if not line or not line.endswith(b"\n"):
                            break  # Writer may still be appending this record.
                        self.index.consume(json.loads(line))
                        self.offset = stream.tell()
                        changed = True
                        if perf_counter() >= deadline:
                            break
                    # In the isolated worker, merge short CPU slices before
                    # recomputing and committing thousands of pair summaries.
                    changed = changed or self.index.events != self._read('fixed')['meta']['events']
                    if (self.batch_updates and changed and self.offset < stat.st_size and
                            perf_counter() - self.last_publish < 2 and
                            len(self.checkpoint.pending) < 8192 and self.active()):
                        self.status = 'replaying'
                        self.checkpoint.note('reading', self.offset, self.index.events)
                        return
                    if changed:
                        self.checkpoint.note("summarizing", self.offset, self.index.events)
                        self.snapshot = self.index.rows()
                        self.revision += 1
                    self.error = None
                    self.status = "replaying" if self.offset < stat.st_size else "ready"
                    if changed:
                        self.last_ms = (perf_counter() - started) * 1000
                    previous = self._read("fixed")["meta"]
                    if changed or previous["status"] != self.status or previous["error"] != self.error:
                        self._publish()
                    if changed:
                        self.checkpoint.note("saving_index", self.offset, self.index.events)
                        self._save_index()
                        self.last_publish = perf_counter()
                    self.checkpoint.note("ready" if self.status == "ready" else "reading", self.offset, self.index.events)
            except Exception as exc:
                with self.lock:
                    self.error = f"{type(exc).__name__}: {exc}"
                    self.status = "error"
                    self.checkpoint.note("error", self.offset, self.index.events, error=self.error)
                    # Preserve the last complete publication if replay fails.
                    with self.snapshot_lock:
                        self.published = {s: dict(p, meta=dict(p["meta"],
                            status=self.status, error=self.error)) for s, p in self.published.items()}

    def _save_index(self):
        if self.checkpoint.save(self.offset, self.index.checkpoint_state(), force=True,
                accounts=self.index.persist_accounts, pairs=self.index.persist_pairs,
                rows=(self.index.row_cache[key] for key in self.index.persist_pairs),
                meta={s: p["meta"] for s, p in self.published.items()}):
            self.index.persist_accounts.clear()
            self.index.persist_pairs.clear()

    def progress(self):
        progress = self.checkpoint.status()
        if not self.checkpoint.attempted and self.checkpoint.header:
            offset = self.checkpoint.header['offset']
            progress.update(readBytes=offset, backlogBytes=max(0, progress['totalBytes'] - offset))
        return dict(progress, status=self.status, error=self.error, policy=self.policy, active=self.active())

    def active(self):
        return self.policy == 'continuous' or (self.policy == 'demand' and perf_counter() < self.request_until)

    def set_policy(self, policy):
        if policy not in ('paused', 'demand', 'continuous'):
            raise ValueError('未知组合同步模式')
        self.policy = policy
        if policy == 'continuous':
            self.demand.set()
        return self.progress()

    def start(self, *, lazy=False, warm_after=None):
        if not lazy:
            self.demand.set()
        def run():
            warm_at = perf_counter() + warm_after if warm_after is not None else None
            while not self.stop_event.is_set():
                if not self.demand.wait(.2):
                    if warm_at is None or perf_counter() < warm_at:
                        continue
                    self.demand.set()
                if not self.active():
                    try:
                        self._flush_batch()
                    except Exception as exc:
                        self.error, self.status = f'{type(exc).__name__}: {exc}', 'error'
                        self.checkpoint.note('error', self.offset, self.index.events, error=self.error)
                    self.stop_event.wait(.25)
                    continue
                previous_offset = self.offset
                with HISTORY_GATE:
                    self.refresh()
                delay = (.04 if self.batch_updates else .1) if self.offset > previous_offset else .5
                self.stop_event.wait(delay if self.status == "replaying" else 2)
        self.thread = threading.Thread(target=run, daemon=True, name="combination-observer")
        self.thread.start()

    def _flush_batch(self):
        with self.lock:
            if self.status == 'replaying' and self.index.events != self._read('fixed')['meta']['events']:
                self.snapshot = self.index.rows()
                self.revision += 1
                self._publish()
                self._save_index()
                self.last_publish = perf_counter()

    def stop(self):
        self.views.stop()
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
        if not self.thread or not self.thread.is_alive():
            with self.lock:
                self._flush_batch()
                if self.status in {"ready", "replaying"} and self.offset != (self.checkpoint.header or {}).get('offset'):
                    self._save_index()

    def _detail(self, sizing, left, right, published, since, **options):
        def cache_key(state):
            row = state["pairs"].get(f"{left}~{right}", {})
            return (row.get("detailVersion", state["revision"]), sizing, left, right, since, tuple(sorted(options.items())))

        key = cache_key(published)
        with self.detail_lock:
            future = self.detail_cache.get(key)
            if future is not None:
                self.detail_cache.move_to_end(key)
        if future is not None:
            return published, future.result()
        # A miss captures a consistent pair and ledger version. Only copying
        # the two legs holds the writer lock; curves and streaks run outside it.
        with self.lock:
            if self.batch_updates:
                self._flush_batch()
            published = self._read(sizing)
            if self.index.events != published["meta"]["events"]:
                raise ValueError(self.error or "组合账本尚未完成校验，请等待后台汇总")
            key = cache_key(published)
            with self.detail_lock:
                future = self.detail_cache.get(key)
                owner = future is None
                if owner:
                    future = Future()
                    self.detail_cache[key] = future
                    while len(self.detail_cache) > self.detail_cache_limit:
                        self.detail_cache.popitem(last=False)
                else:
                    self.detail_cache.move_to_end(key)
            if owner:
                try:
                    view = self.index.detail_view(sizing, left, right)
                except Exception as exc:
                    future.set_exception(exc)
                    raise
        if owner:
            try:
                future.set_result(view.detail(sizing, left, right, since, **options))
            except Exception as exc:
                future.set_exception(exc)
        return published, future.result()

    @staticmethod
    def _detail_response(published, pair, detail, progress):
        # Monetary detail is cached by the two legs' versions. Observation
        # span still advances when an unrelated strategy appends a record.
        end = published["meta"]["lastUs"]
        def observed(values):
            days = max(0, (end or 0) - values["observationStartUs"]) / DAY_US
            return dict(values, observationEndUs=end, lastObservedAtUs=end,
                observationDays=days, observationSpanDays=days)
        detail = observed(detail)
        detail["perLeg"] = [dict(leg, metrics=observed(leg["metrics"])) for leg in detail["perLeg"]]
        return dict(meta=dict(published["meta"], progress=progress), pair=dict(published["pairs"][pair]), detail=detail)

    def query(self, *, sizing="martin11", mode="reverse", sort="offsetRate", search="", rule="", peer="",
              offset=0, limit=30, favorites=None, pair=None, since=0, filters=None, page=None, page_size=None,
              loss_page=1, loss_page_size=50, market_page=1, market_page_size=50, curve_limit=400, defer=False):
        self.request_until = perf_counter() + 15
        self.demand.set()
        if sizing not in ("fixed", "martin11") or mode not in ("reverse", "exclusive", "all"):
            raise ValueError("不支持的账本或榜单")
        published = self._read(sizing)
        if pair:
            parts = pair.split("~")
            if len(parts) != 2:
                raise ValueError("组合格式不正确")
            left, right = sorted(parts)
            pair = f"{left}~{right}"
            if pair not in published["pairs"]:
                raise ValueError("未知组合")
            if defer and (not self.checkpoint.attempted or self.checkpoint.status()['phase'] == 'restoring_index'):
                return dict(meta=dict(published["meta"], progress=self.checkpoint.status()),
                    pair=dict(published["pairs"][pair]), detailPending=True)
            if defer:
                options = dict(loss_page=loss_page, loss_page_size=loss_page_size, market_page=market_page,
                    market_page_size=market_page_size, curve_limit=curve_limit)
                key = (sizing, pair, since, published["pairs"][pair].get("detailVersion"), tuple(sorted(options.items())))
                ready, value = self.views.get(key, lambda: self.query(sizing=sizing, pair=pair, since=since, **options),
                    resource=(sizing, pair, since, key[-1]))
                if ready:
                    current = self._read(sizing)
                    if value["pair"].get("detailVersion") == current["pairs"][pair].get("detailVersion"):
                        return self._detail_response(current, pair, value["detail"], self.checkpoint.status())
                    return value
                return dict(meta=dict(published["meta"], progress=self.checkpoint.status()),
                    pair=dict(published["pairs"][pair]), detailPending=True)
            published, detail = self._detail(sizing, left, right, published, since,
                loss_page=loss_page, loss_page_size=loss_page_size, market_page=market_page,
                market_page_size=market_page_size, curve_limit=curve_limit)
            return self._detail_response(published, pair, detail, self.checkpoint.status())
        meta = dict(published["meta"])
        meta["progress"] = self.checkpoint.status()
        allowed = {"offsetRate", "offsetAmount", "oppositeMarkets", "oppositeRate", "exclusivePnl", "pnl", "maxDrawdown", "currentDrawdown", "maxMarketLoss", "maxNetLoss", "drawdownReduction", "markets", "roiPct", "maxDrawdownPct", "settledTrades", "observationDays", "failures", "maxLossStreak", "balance"}
        if sort not in allowed:
            raise ValueError("不支持的排序")
        if self.checkpoint.header is not None and self.status != "error":
            # HTTP requests query committed SQLite rows; no history replay or
            # details calculation runs on the list/filter path.
            result = self.checkpoint.query_rows(sizing=sizing, mode=mode, sort=sort, search=search,
                rule=rule, peer=peer, favorites=favorites, filters=parse_filters(filters),
                page=page, page_size=page_size if page_size is not None else limit, offset=offset,
                fields=FILTER_FIELDS | allowed | {"exclusiveMarkets", "observationStartUs"}, last_us=meta["lastUs"])
            committed = result["meta"].get("sourceBytes") == self.offset
            result["meta"].update(progress=self.checkpoint.status(),
                status="replaying" if self.status == "ready" and not committed else self.status,
                complete=self.status == "ready" and committed, error=self.error)
            return result
        rows = list(published["rows"])
        if mode == "reverse":
            rows = [r for r in rows if r["oppositeMarkets"]]
        elif mode == "exclusive":
            rows = [r for r in rows if r["exclusiveMarkets"]]
        if favorites is not None:
            rows = [r for r in rows if r["id"] in favorites]
        if rule:
            rows = [r for r in rows if rule in (r["ruleA"], r["ruleB"])]
        if peer:
            rows = [r for r in rows if peer in (r["ruleA"], r["ruleB"])]
        if rule and rule == peer:
            rows = []
        if search:
            needle = search.casefold()
            rows = [r for r in rows if needle in f'{r["nameA"]} {r["nameB"]} {r["id"]}'.casefold()]
        rows = filter_rows(rows, filters)
        ascending = sort in {"maxDrawdown", "currentDrawdown", "maxMarketLoss", "maxNetLoss", "maxDrawdownPct"}
        rows.sort(key=lambda r: (r[sort] is not None, -r[sort] if ascending else r[sort] if r[sort] is not None else -float("inf"), r["markets"], r["id"]), reverse=True)
        limit = min(100, max(1, int(page_size if page_size is not None else limit)))
        if page is not None:
            selected, paging = paginate(rows, page, limit)
            return dict(meta=meta, rows=[dict(r) for r in selected], **paging)
        offset = max(0, offset)
        return dict(meta=meta, total=len(rows), offset=offset, limit=limit, page=offset // limit + 1,
                    pageSize=limit, totalPages=max(1, (len(rows) + limit - 1) // limit),
                    rows=[dict(r) for r in rows[offset:offset + limit]])
