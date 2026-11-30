"""Small explicit experiment contract, separate from paper/live settings."""
from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path

from .catalog import valid_id

ENGINES = {"cached_cases", "entry_replay"}
ENTRY_FIELDS = {"strategy", "rule", "side", "odds", "delayMs", "publicationLagMs", "split"}


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    unknown = set(config) - {"schema_version", "id", "title", "hypothesis", "engine", "dataset",
                             "cases", "baseline", "acceptance", "notes"}
    if unknown:
        raise ValueError(f"未知配置字段: {sorted(unknown)}")
    if config.get("schema_version") != 1 or config.get("engine") not in ENGINES:
        raise ValueError("schema_version 必须为 1，engine 必须为 cached_cases/entry_replay")
    valid_id(config["id"])
    if not config.get("title") or not config.get("hypothesis"):
        raise ValueError("需要记录 title 和 hypothesis")
    dataset = config.get("dataset", {})
    if set(dataset) - {"path", "include_open_hour"} or not isinstance(dataset.get("path"), str) or not dataset["path"]:
        raise ValueError("dataset 仅允许 path/include_open_hour；路径相对于 arbitrage-research")
    if type(dataset.get("include_open_hour", False)) is not bool:
        raise ValueError("include_open_hour 必须为布尔值")
    cases = config.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("至少需要一个 case")
    ids = []
    for case in cases:
        if config["engine"] == "cached_cases":
            from dataclasses import fields
            from ..experiments.live_strategy_cache import CachedStrategyCase
            if set(case) - {f.name for f in fields(CachedStrategyCase)}:
                raise ValueError("cached_cases 包含未知字段")
            parsed = CachedStrategyCase.from_dict(case)
            if any(isinstance(value, Decimal) and not value.is_finite() for value in vars(parsed).values()):
                raise ValueError("参数不能包含 NaN 或 Infinity")
            parsed.validate()
            if parsed.fee_rate < 0 or parsed.max_book_age_ms < 0 or parsed.min_trade_size < 0:
                raise ValueError("手续费、盘口年龄和主动成交量不能为负")
            if parsed.max_quote_gap_seconds <= 0 or not 0 < parsed.price_cap <= 1:
                raise ValueError("报价间隔和执行价格上限无效")
            if parsed.execution_price_cap is not None and parsed.execution_price_cap <= 0:
                raise ValueError("执行价格上限必须大于零")
            if parsed.fee_model not in {"none", "polymarket_crypto_taker"}:
                raise ValueError("未知手续费模型")
            ids.append(valid_id(parsed.case_id))
        else:
            if set(case) - {"case_id", "where", "rounds", "bankroll", "settlement_delay_seconds", "fee_multiplier"}:
                raise ValueError("entry_replay 包含未知字段")
            ids.append(valid_id(case["case_id"]))
            if not isinstance(case.get("where", {}), dict) or set(case.get("where", {})) - ENTRY_FIELDS:
                raise ValueError("where 仅可筛选信号、方向、赔率、延迟和原时间分段，禁止按输赢筛选")
            rounds = case.get("rounds", 1)
            if type(rounds) is not int or not 1 <= rounds <= 20:
                raise ValueError("rounds 必须为 1–20 的整数")
            for key, default in (("bankroll", 100), ("fee_multiplier", 1), ("settlement_delay_seconds", 60)):
                value = case.get(key, default)
                if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
                    raise ValueError(f"{key} 必须为有限非负数")
            if case.get("bankroll", 100) <= 0:
                raise ValueError("bankroll 必须大于零")
    if len(set(ids)) != len(ids):
        raise ValueError("case_id 不能重复")
    if config.get("baseline") not in ids:
        raise ValueError("baseline 必须指定一个已有 case_id")
    gate = config.get("acceptance", {})
    if not isinstance(gate, dict) or set(gate) - {"min_trades", "min_test_trades", "min_roi", "require_positive_test_pnl"}:
        raise ValueError("未知验收门槛字段")
    for key in ("min_trades", "min_test_trades"):
        if key in gate and (type(gate[key]) is not int or gate[key] < 0):
            raise ValueError(f"{key} 必须为非负整数")
    if "min_roi" in gate and (type(gate["min_roi"]) not in (int, float) or not math.isfinite(gate["min_roi"])):
        raise ValueError("min_roi 必须为有限数")
    if "require_positive_test_pnl" in gate and type(gate["require_positive_test_pnl"]) is not bool:
        raise ValueError("require_positive_test_pnl 必须为布尔值")
    return config
