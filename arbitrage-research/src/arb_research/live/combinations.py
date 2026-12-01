"""Read-only, incremental pair observation over the existing inventory journal.

No orders, account mutations, extra feeds or per-pair market-data files. Each
monetary event updates only pairs containing its strategy, within one sizing.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal as D
from itertools import combinations
import json
from pathlib import Path
import threading
from time import perf_counter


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
    def __init__(self, definitions, expected_fingerprint=None):
        self.definitions = {s["id"]: s for s in definitions}
        self.rules = sorted(self.definitions)
        self.pairs = {(sizing, a, b): Pair() for sizing in ("fixed", "martin11")
                      for a, b in combinations(self.rules, 2)}
        self.accounts, self.trades = {}, defaultdict(dict)
        self.fingerprint = expected_fingerprint
        self.first_us = self.last_us = None
        self.pending_at, self.dirty = None, set()
        self.row_cache, self.changed_rows = {}, set(self.pairs)
        self.events = self.fills = self.settlements = 0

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
        self.first_us = min(self.first_us or at, at)
        self.last_us = max(self.last_us or at, at)
        self.events += 1
        a = row.get("account")
        if not a:
            return
        rule, sizing = a["rule"], a["sizing"]
        if rule not in self.definitions or sizing not in ("fixed", "martin11"):
            raise ValueError("组合观察发现未知策略或账本")
        previous = self.accounts.get((sizing, rule), {})
        fields = ("maxDrawdown", "capLossCycles", "stopped", "maxLossStreak")
        if any(previous.get(k, 0) != a.get(k, 0) for k in fields):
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
        for other in self.rules:
            if other == rule:
                continue
            left, right = sorted((rule, other))
            peer = self.trades[sizing, other].get(market)
            before = contribution(old, peer) if rule == left else contribution(peer, old)
            after = contribution(trade, peer) if rule == left else contribution(peer, trade)
            key = sizing, left, right
            self.pairs[key].change(before, after)
            self.dirty.add(key)
        self.trades[sizing, rule][market] = trade

    def rows(self):
        self.flush()
        for sizing, left, right in self.changed_rows:
            pair = self.pairs[sizing, left, right]
            r = {k: float(v) if isinstance(v, D) else v for k, v in pair.totals.items()}
            loss, offset = r["aLoss"] + r["bLoss"], r["aOffset"] + r["bOffset"]
            aa, bb = (self.accounts.get((sizing, rule), {}) for rule in (left, right))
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
                     failures=aa.get("capLossCycles", 0) + bb.get("capLossCycles", 0),
                     stopped=bool(aa.get("stopped") or bb.get("stopped")),
                     maxLossStreak=max(aa.get("maxLossStreak", 0), bb.get("maxLossStreak", 0)))
            r.update(performance(pair.totals["pnl"], pair.peak, pair.trough,
                                 pair.drawdown, pair.max_market_loss))
            r["drawdownReduction"] = min(r["aMaxDrawdown"], r["bMaxDrawdown"]) - r["maxDrawdown"]
            self.row_cache[sizing, left, right] = r
        self.changed_rows.clear()
        return [self.row_cache[key] for key in self.pairs]

    def detail(self, sizing, left, right, since=0):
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
                                pnl=float(totals["pnl"]), pending=bool(totals["pendingMarkets"]),
                                kind="反向对冲" if totals["oppositeMarkets"] else "同向叠加" if totals["sameSideMarkets"]
                                else "先后参与" if a and b else "仅A" if a else "仅B"))
        curves, a_pnl, b_pnl, peak, trough, drawdown = [], D(0), D(0), D(0), D(0), D(0)
        for at, (da, db) in sorted(events.items()):
            a_pnl, b_pnl = a_pnl + da, b_pnl + db
            pnl = a_pnl + b_pnl
            peak, drawdown = max(peak, pnl), max(drawdown, max(peak, pnl) - pnl)
            trough = min(trough, pnl)
            curves.append(dict(atUs=at, a=float(a_pnl), b=float(b_pnl), combined=float(pnl)))
        # Bounded chart, exact totals and market list are calculated before sampling.
        stride = max(1, (len(curves) + 398) // 399)
        sampled = curves[::stride]
        if curves and sampled[-1] != curves[-1]:
            sampled.append(curves[-1])
        accounts = [self.accounts.get((sizing, rule), {}) for rule in (left, right)]
        fields = ("pnl", "completedPnl", "gapPnl", "failurePnl", "stopPnl", "cyclePnl",
                  "completedRounds", "gapRounds", "capLossCycles", "maxLossStreak", "maxDrawdown", "cash", "step", "stopped")
        return dict(markets=sorted(markets, key=lambda x: x["atUs"], reverse=True)[:50],
                    marketCount=len(markets), curve=sampled, sinceUs=since,
                    pnl=float(a_pnl + b_pnl),
                    **performance(a_pnl + b_pnl, peak, trough, drawdown, market_loss),
                    accounts=[{k: a.get(k) for k in fields} for a in accounts])


class CombinationObserver:
    """A separate reader thread; journal replay never runs on the order path."""
    def __init__(self, journal: Path, definitions, expected_fingerprint=None):
        self.journal = journal
        self.index = CombinationIndex(definitions, expected_fingerprint)
        self.offset = 0
        self.identity = None
        self.error = None
        self.status = "waiting"
        self.last_ms = 0
        self.lock = threading.RLock()
        self.reader_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.snapshot = self.index.rows()

    def refresh(self):
        started = perf_counter()
        changed = False
        with self.reader_lock:
            try:
                if not self.journal.exists():
                    return
                stat = self.journal.stat()
                identity = (stat.st_dev, stat.st_ino)
                if self.identity is not None and (identity != self.identity or stat.st_size < self.offset):
                    raise ValueError("原账本被替换或截断；请重启组合观察重新核对")
                self.identity = identity
                with self.lock, self.journal.open("rb") as stream:
                    stream.seek(self.offset)
                    limit = self.offset + 8 * 1024 * 1024
                    while stream.tell() < limit:
                        line = stream.readline(2 * 1024 * 1024)
                        if len(line) == 2 * 1024 * 1024 and not line.endswith(b"\n"):
                            raise ValueError("账本单行超过2MiB，组合观察暂停以避免占用过多内存")
                        if not line or not line.endswith(b"\n"):
                            break  # Writer may still be appending this record.
                        self.index.consume(json.loads(line))
                        self.offset = stream.tell()
                        changed = True
                    if changed:
                        self.snapshot = self.index.rows()
                    self.error = None
                    self.status = "replaying" if self.offset < stat.st_size else "ready"
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                self.status = "error"
            if changed:
                self.last_ms = (perf_counter() - started) * 1000

    def start(self):
        def run():
            while not self.stop_event.is_set():
                self.refresh()
                self.stop_event.wait(.5 if self.status == "replaying" else 2)
        self.thread = threading.Thread(target=run, daemon=True, name="combination-observer")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)

    def query(self, *, sizing="martin11", mode="reverse", sort="offsetRate", search="", rule="", peer="",
              offset=0, limit=30, favorites=None, pair=None, since=0):
        if sizing not in ("fixed", "martin11") or mode not in ("reverse", "exclusive", "all"):
            raise ValueError("不支持的账本或榜单")
        with self.lock:
            rows = [r for r in self.snapshot if r["sizing"] == sizing]
            meta = dict(version=VERSION, status=self.status, error=self.error, fingerprint=self.index.fingerprint,
                        firstUs=self.index.first_us, lastUs=self.index.last_us, sourceBytes=self.offset,
                        events=self.index.events, fills=self.index.fills, settlements=self.index.settlements,
                        updateMs=round(self.last_ms, 2), definitions=len(self.index.rules), totalPairs=len(rows),
                        reversePairs=sum(r["oppositeMarkets"] > 0 for r in rows),
                        exclusivePairs=sum(r["exclusiveMarkets"] > 0 for r in rows))
            if pair:
                parts = pair.split("~")
                if len(parts) != 2:
                    raise ValueError("组合格式不正确")
                left, right = sorted(parts)
                result = next((r for r in rows if r["ruleA"] == left and r["ruleB"] == right), None)
                if result is None:
                    raise ValueError("未知组合")
                return dict(meta=meta, pair=result, detail=self.index.detail(sizing, left, right, since))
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
        allowed = {"offsetRate", "offsetAmount", "oppositeMarkets", "oppositeRate", "exclusivePnl", "pnl", "maxDrawdown", "currentDrawdown", "maxMarketLoss", "maxNetLoss", "drawdownReduction", "markets"}
        if sort not in allowed:
            raise ValueError("不支持的排序")
        ascending = sort in {"maxDrawdown", "currentDrawdown", "maxMarketLoss", "maxNetLoss"}
        rows.sort(key=lambda r: (r[sort] is not None, -r[sort] if ascending else r[sort] if r[sort] is not None else -float("inf"), r["markets"], r["id"]), reverse=True)
        offset, limit = max(0, offset), min(100, max(1, limit))
        return dict(meta=meta, total=len(rows), offset=offset, rows=rows[offset:offset + limit])
