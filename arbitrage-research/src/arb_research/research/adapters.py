"""Configured experiments use shared kernels, never import an analysis script."""
from __future__ import annotations

import gzip
import json
import math
from pathlib import Path

from ..evaluation.ledger import ledger_metrics, temporal_metrics
from ..sizing.martingale import replay
from ..strategies.frozen_entries import select_entries


def entry_replay(path: Path, cases: list[dict]) -> tuple[dict, list[dict], dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        entries = json.load(stream)
    if not isinstance(entries, list) or not entries:
        raise ValueError("entry_replay 需要非空的冻结逐笔情景 JSON 数组")
    required = {"executionUs", "endUs", "marketId", "levels", "odds", "strategy", "side", "remaining", "won"}
    for entry in entries:
        if not required <= entry.keys() or type(entry["won"]) is not bool:
            raise ValueError("逐笔情景缺少成交深度、时间或布尔型结算标签")
        if entry["side"] not in {"UP", "DOWN"}:
            raise ValueError("无效方向")
        if "winner" in entry and entry["won"] != (entry["winner"] == entry["side"]):
            raise ValueError("输赢标记与官方结算方向不一致")
        if entry["odds"] not in {"gross_le_050", "net_cost_le_050"}:
            raise ValueError("只支持 T065 冻结的两种 0.50 赔率口径")
        if entry["executionUs"] >= entry["endUs"]:
            raise ValueError("入场时间必须早于收盘")
        for levels in (entry["levels"], entry.get("decisionLevels", entry["levels"])):
            if any(not all(math.isfinite(float(x)) for x in level) for level in levels):
                raise ValueError("盘口价格或深度含非有限数")
            if any(float(level[0]) > entry.get("priceCap", .5) + 1e-9 for level in levels):
                raise ValueError("冻结盘口包含超过决策上限的价格；需要重新提取情景")
    results, trades = {}, []
    for case in cases:
        selected = select_entries(entries, case.get("where", {}))
        summary, ledger = replay(selected, rounds=case.get("rounds", 1), bankroll=case.get("bankroll", 100.),
                                 settlement_delay=case.get("settlement_delay_seconds", 60),
                                 fee_mult=case.get("fee_multiplier", 1.))
        by_key = {(e["marketId"], e["executionUs"], e["side"]): e for e in selected}
        for trade in ledger:
            source = by_key[(trade["marketId"], trade["executionUs"], trade["side"])]
            trade.update({"caseId": case["case_id"], "split": source.get("split"),
                          "strategy": source["strategy"], "decisionUs": source.get("decisionUs"),
                          "endUs": source["endUs"]})
        results[case["case_id"]] = {**summary, "timeSegments": temporal_metrics(ledger),
                                   "selectedOpportunities": len(selected)}
        trades.extend(ledger)
    return results, trades, {"sourceOpportunities": len(entries), "sizingReplay": "full-causal-sequence",
                             "firstMarketStartUs": min(e.get("startUs", e["executionUs"]) for e in entries),
                             "lastMarketEndUs": max(e["endUs"] for e in entries)}


def cached_cases(connection, cases: list[dict]) -> tuple[dict, list[dict], dict]:
    from decimal import Decimal
    from ..experiments.live_strategy_cache import CachedStrategyCase, evaluate_cases_incrementally

    specs = [CachedStrategyCase.from_dict(case) for case in cases]
    summaries, fills, counters = evaluate_cases_incrementally(connection, specs)
    by_id = {spec.case_id: spec for spec in specs}
    markets = connection.execute("SELECT market_id,start_us,end_us FROM markets WHERE start_us IS NOT NULL "
                                 "AND end_us IS NOT NULL AND winner IN ('UP','DOWN') ORDER BY start_us,market_id").fetchall()
    segments = {m["market_id"]: ("train" if i < int(len(markets) * .6) else "validation" if i < int(len(markets) * .8) else "test")
                for i, m in enumerate(markets)}
    trades = []
    for fill in fills:
        quantity = by_id[fill["caseId"]].quantity
        fee = Decimal(fill["fee_per_share"]) * quantity
        cost = Decimal(fill["entry_vwap"]) * quantity + fee
        trades.append({"caseId": fill["caseId"], "marketId": fill["market_id"],
                       "executionUs": fill["execution_us"], "side": fill["outcome"],
                       "remaining": float(fill["remaining_seconds"]), "quantity": float(quantity),
                       "cost": float(cost), "fee": float(fee), "vwap": float(fill["entry_vwap"]),
                       "worst": float(fill["worst_price"]), "won": fill["outcome"] == fill["winner"],
                       "pnl": float(Decimal(fill["pnl_per_share"]) * quantity),
                       "split": segments[fill["market_id"]], "covered": bool(fill["covered"])})
    result = {}
    for raw in summaries:
        rows = [trade for trade in trades if trade["caseId"] == raw["case_id"]]
        result[raw["case_id"]] = {**ledger_metrics(rows), "timeSegments": temporal_metrics(rows),
                                  "coverageQualifiedMarketCount": raw["coverageQualifiedMarketCount"],
                                  "settledMarketCount": raw["settledMarketCount"],
                                  "fillsOutsideFullCoverage": sum(not row["covered"] for row in rows),
                                  "executionCase": raw}
    starts = [row["start_us"] for row in markets]
    counters.update({"firstMarketStartUs": min(starts) if starts else None,
                     "lastMarketStartUs": max(starts) if starts else None,
                     "lastMarketEndUs": max((row["end_us"] for row in markets), default=None),
                     "settledMarkets": len(markets)})
    return result, trades, counters
