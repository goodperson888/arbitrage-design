"""Comparable trade-level metrics; each case is an independent account."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from .statistics import wilson


def ledger_metrics(rows: list[dict]) -> dict:
    ordered = sorted(rows, key=lambda row: row["executionUs"])
    wins = sum(row["won"] for row in ordered)
    pnl = spent = fees = peak = drawdown = 0.
    streak = longest = 0
    daily = defaultdict(lambda: {"n": 0, "pnl": 0., "spent": 0.})
    for row in ordered:
        pnl += row["pnl"]
        spent += row["cost"]
        fees += row["fee"]
        peak = max(peak, pnl)
        drawdown = max(drawdown, peak - pnl)
        streak = 0 if row["won"] else streak + 1
        longest = max(longest, streak)
        day = datetime.fromtimestamp(row["executionUs"] / 1e6, ZoneInfo("Asia/Shanghai")).date().isoformat()
        daily[day]["n"] += 1
        daily[day]["pnl"] += row["pnl"]
        daily[day]["spent"] += row["cost"]
    n = len(ordered)
    return {"n": n, "wins": wins, "losses": n - wins, "winRate": wins / n if n else None,
            "winRateCI95": wilson(wins, n), "netPnl": pnl, "spent": spent, "fees": fees,
            "roi": pnl / spent if spent else None, "maxDrawdown": drawdown,
            "maxConsecutiveLosses": longest, "daily": dict(daily),
            "firstExecutionUs": ordered[0]["executionUs"] if n else None,
            "lastExecutionUs": ordered[-1]["executionUs"] if n else None}


def temporal_metrics(rows: list[dict]) -> dict:
    # Retain the original causal train/validation/test labels. Never randomly split.
    return {split: ledger_metrics([row for row in rows if row.get("split") == split])
            for split in ("train", "validation", "test")
            if any(row.get("split") == split for row in rows)}
