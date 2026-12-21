"""Counterfactual *execution* checks; this is not a strategy/backtest runner."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal as D
from typing import Any

from ..experiments.orderbook_depth import BookLevel, consume_asks, consume_bids
from .candidates.engine import buy_budget, fresh, FINGERPRINT, LEGACY_FINGERPRINT
from .candidates.inventory import FINGERPRINT as INVENTORY_FINGERPRINT
from .candidates.governance import EXECUTION_MODEL, FEE_MODEL
from .book_update_policy import decide_book_update, source_timestamp_us
from ..execution import principal_fok, venue_fok


REASON_DESCRIPTIONS = {
    "raw_book_or_price_change_stream_was_sampled": "历史原始盘口/增量按间隔采样，缺失事件无法补造。",
    "missing_explicit_connection_boundaries": "旧日志缺少连接标识，无法验证重连时水位重置。",
    "connection_start_not_captured": "未记录该连接的起点，首个可见完整盘口之前的水位未知。",
    "raw_recording_policy_unknown": "缺少可核验的原始WS记录策略，不能假定全量。",
    "raw_receive_sequence_missing": "原始行缺少接收序号，无法核验日志连续性。",
    "raw_receive_sequence_gap_or_duplicate": "该连接的接收序号存在缺口或重复，可能缺少执行前更新。",
    "raw_receive_sequence_regression": "接收时间排序与原始序号倒退，不能确定执行时帧的先后。",
    "interleaved_or_reused_raw_connection_id": "连接ID被交错或复用，无法确定单一监控接收顺序。",
    "complete_initial_book_snapshot_missing": "缺少该token完整初始盘口，增量不能独立恢复深度。",
    "no_raw_market_state_at_execution": "执行时未重建到该市场的原始盘口。",
    "token_to_outcome_mapping_missing": "缺少方向到token的映射，无法指定执行盘口。",
    "unsupported_account_rule_fingerprint": "账户规则指纹与支持的原冻结模型不符，禁止猜测执行规则。",
    "batch_execution_model_or_manifest_unverified": "新批次清单、定义哈希或执行/费用模型无法核验。",
    "fok_order_or_metadata_evidence_missing": "缺少FOK原编码份额、动态参数或执行时参数时间，不能用旧固定费率替代。",
    "fok_order_or_metadata_evidence_invalid": "FOK编码、限价、预算或动态参数证据不一致，禁止猜测成交。",
    "missing_order_budget_or_price_cap": "缺少原订单预算或限价，不能重建该笔IOC。",
    "monitor_execution_configuration_missing": "缺少成交当时的监控session执行配置。",
    "monitor_execution_configuration_incomplete": "监控session缺少本次执行所需的费用、价格或新鲜度参数。",
    "early_exit_execution_configuration_disabled": "session配置未启用原记录中的提前卖出行为。",
    "old_replay_does_not_reproduce_recorded_fill": "旧盘口重建不能逐项对上实际成交，不能归因于本次修复。",
    "worker_execution_source_timestamp_does_not_match_raw_replay": "worker实际执行盘口来源时间与重建盘口不符。",
    "worker_execution_received_timestamp_does_not_match_raw_replay": "worker实际执行盘口接收时间与重建盘口不符。",
    "recorded_execution_time_differs_from_journal_time": "执行时间与账本行时间不同，当前时点状态不足以验证。",
    "execution_and_raw_frame_share_receive_timestamp_without_intraframe_execution_order": "执行和原始帧共用接收时间，但缺少执行在帧内的精确位置。",
    "input_prefix_changed_during_audit": "扫描期间原始文件冻结前缀发生变化，本次执行验证已失效。",
    "book_source_timestamp_missing": "原始盘口更新缺少来源时间，无法验证水位。",
}


def coverage_details(reasons):
    return [dict(code=code, explanation=REASON_DESCRIPTIONS.get(code,
                 "输入读取不完整或记录格式不足，详见read_problems.ndjson及原日志证据。")) for code in sorted(set(reasons))]


def integer(value, default=0):
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return default


@dataclass
class Book:
    levels: dict[tuple[str, D], D] = field(default_factory=dict)
    source: int = 0
    updated: int = 0
    high: int = 0
    initialized: bool = False

    def apply(self, event: dict, received: int, changes: list[dict]):
        source = source_timestamp_us(event)
        if event.get("event_type") == "book":
            self.levels = {(side, D(str(level["price"]))): D(str(level["size"]))
                           for side, key in (("BID", "bids"), ("ASK", "asks"))
                           for level in event.get(key, []) if D(str(level["size"])) > 0}
            self.initialized = True
        else:
            for change in changes:
                side = "BID" if str(change.get("side", "")).upper() == "BUY" else "ASK"
                key, size = (side, D(str(change["price"]))), D(str(change["size"]))
                if size > 0:
                    self.levels[key] = size
                else:
                    self.levels.pop(key, None)
        self.source, self.updated = source, received
        self.high = max(self.high, source)

    def signature(self):
        return self.levels, self.source, self.updated, self.initialized

    def asks(self):
        return [[str(p), str(size)] for (side, p), size in sorted(self.levels.items()) if side == "ASK"]


class Replay:
    def __init__(self):
        self.market = None
        self.connection = None
        self.session = None
        self.old: dict[str, Book] = {}
        self.new: dict[str, Book] = {}
        self.last_received = 0
        self.sequence = None
        self.coverage_reasons: set[str] = set()
        self.explicit_connection = False
        self.last_updates: list[dict] = []

    def begin(self, envelope: dict, policy: dict | None) -> bool:
        market = str(envelope.get("marketId", ""))
        connection = envelope.get("connectionId")
        session = envelope.get("monitorSessionStartedUs")
        message = envelope.get("message")
        inferred = (not connection and isinstance(message, list) and message and
                    all(isinstance(event, dict) and event.get("event_type") == "book" for event in message))
        reset = (market != self.market or connection != self.connection or session != self.session or inferred)
        if reset:
            self.old, self.new, self.sequence = {}, {}, None
            self.coverage_reasons = set()
        self.market, self.connection, self.session = market, connection, session
        self.explicit_connection = bool(connection)
        self.last_received = integer(envelope.get("receivedTimeUs"))
        if not connection:
            self.coverage_reasons.add("missing_explicit_connection_boundaries")
        if reset and integer(envelope.get("connectionReceiveSequence", envelope.get("receiveSequence"))) != 1:
            self.coverage_reasons.add("connection_start_not_captured")
        if policy is None:
            self.coverage_reasons.add("raw_recording_policy_unknown")
        elif any(integer(policy.get(key), -1) != 0 for key in ("priceChangeIntervalMs", "bookIntervalMs")):
            self.coverage_reasons.add("raw_book_or_price_change_stream_was_sampled")
        sequence = envelope.get("receiveSequence")
        if sequence is None:
            self.coverage_reasons.add("raw_receive_sequence_missing")
        else:
            sequence = integer(sequence)
            if self.sequence is not None and sequence != self.sequence + 1:
                self.coverage_reasons.add("raw_receive_sequence_gap_or_duplicate")
            self.sequence = sequence
        return bool(reset)

    def apply(self, event: dict, received: int) -> list[dict]:
        self.last_updates = []
        kind = event.get("event_type")
        if kind not in {"book", "price_change"}:
            return []
        grouped = ({str(event.get("asset_id", "")): []} if kind == "book" else {})
        if kind == "price_change":
            for change in event.get("price_changes", []):
                grouped.setdefault(str(change.get("asset_id", "")), []).append(change)
        facts = []
        for token, changes in grouped.items():
            old, new = self.old.setdefault(token, Book()), self.new.setdefault(token, Book())
            source = source_timestamp_us(event)
            if not source:
                self.coverage_reasons.add("book_source_timestamp_missing")
            decision = decide_book_update(source, new.high)
            stale = not decision.accepted
            timing = dict(tokenId=token, sourceTimeUs=source, highWaterSourceUs=new.high,
                          previousAcceptedReceivedUs=new.updated, previousAcceptedSourceUs=new.source,
                          sourceToReceiveUs=received-source if source else None,
                          sincePreviousAcceptedReceiveUs=received-new.updated if new.updated else None,
                          accepted=decision.accepted, timestampMissing=decision.timestamp_missing)
            self.last_updates.append(timing)
            if stale:
                facts.append(dict(timing, regressionUs=decision.regression_us, eventType=kind))
            old.apply(event, received, changes)
            if not stale:
                new.apply(event, received, changes)
        return facts


def normalize_order(row: dict, family: str, tokens: dict[str, dict[str, str]]) -> dict | None:
    kind, payload = row.get("type", row.get("eventType", "")), row.get("payload", {})
    account = row.get("account", {})
    position = account.get("position") or account.get("pending") or {}
    market_data = position.get("market", {})
    market = str(row.get("marketId") or market_data.get("marketId") or "")
    outcome = str(row.get("side", row.get("outcome", payload.get("outcome", "")))).upper()
    at = integer(row.get("atUs", row.get("receivedTimeUs")))
    strategy = str(row.get("accountId") or payload.get("strategyId") or "")
    if not strategy:
        return None
    if kind not in {"FILLED", "PAPER_FILL", "PAPER_EXIT", "ATTEMPT", "NO_FILL", "SIGNAL_EVALUATION"}:
        return None
    mapping = (market_data.get("tokenByOutcome") or row.get("market", {}).get("tokenByOutcome") or tokens.get(market, {}))
    token = mapping.get(outcome) or row.get("tokenId")
    execution = integer(position.get("executionUs"), at) if kind == "FILLED" else at
    return dict(strategyId=strategy, family=family, kind=kind, marketId=market,
                outcome=outcome, tokenId=token, decisionUs=integer(position.get("decisionUs"), at),
                executionUs=execution, recordedAtUs=at,
                fingerprint=row.get("fingerprint"), row=row)


def _candidate_execution(order: dict, book: Book) -> tuple[dict | None, list[str]]:
    row, reasons = order["row"], []
    account = row.get("account", {})
    position = account.get("position") or {}
    if not position or position.get("cap") is None or position.get("budget") is None:
        return None, ["missing_order_budget_or_price_cap"]
    allowed = ({FINGERPRINT, LEGACY_FINGERPRINT} if order["family"] == "v1" else {INVENTORY_FINGERPRINT})
    if order["family"].startswith("batches/"):
        metadata = row.get("metadata", {})
        expected = order.get("validatedBatchExecutionFingerprint")
        profile = metadata.get('executionProfile')
        if 'validatedBatchProfile' in order and profile != order['validatedBatchProfile']:
            return None, ['batch_execution_model_or_manifest_unverified']
        if profile in (venue_fok.PROFILE, principal_fok.PROFILE):
            if (row.get('bookProof') or {}).get('freshnessSource') == 'clob_rest_snapshot':
                return None, ['rest_execution_not_replayable_from_ws']
            delay = metadata.get("executionDelayMs")
            if not expected or type(delay) is not int or delay not in (300, 1000) or (
                    metadata.get("executionModelVersion") != f"{profile}-delay{delay}" or
                    metadata.get("feeModelVersion") != "market-rate-exponent-v1"):
                return None, ["batch_execution_model_or_manifest_unverified"]
            if order.get("fingerprint") != expected:
                return None, ["unsupported_account_rule_fingerprint"]
            return _candidate_fok_execution(order, book)
        if not expected or metadata.get("executionModelVersion") != EXECUTION_MODEL or metadata.get("feeModelVersion") != FEE_MODEL:
            return None, ["batch_execution_model_or_manifest_unverified"]
        allowed = {expected}
    if order.get("fingerprint") not in allowed:
        return None, ["unsupported_account_rule_fingerprint"]
    clock = (position.get("executionBook") or {}).get("clockUncertaintyUs", 0)
    freshness = fresh(dict(sourceUs=book.source, receivedUs=book.updated, clockUncertaintyUs=clock), order["executionUs"])
    filled = buy_budget(book.asks(), D(str(position["budget"])), D(str(position["cap"]))) if freshness else None
    if filled and account.get("netCap") and D(filled["effectivePrice"]) > D(".50"):
        filled = None
    cap = D(str(position["cap"]))
    return dict(fillable=bool(filled), fresh=freshness,
                depthAtCap=str(sum((size for (side, price), size in book.levels.items() if side == "ASK" and price <= cap), D(0))),
                sourceUs=book.source, receivedUs=book.updated, fill=filled), reasons


def _candidate_fok_execution(order: dict, book: Book) -> tuple[dict | None, list[str]]:
    position = order["row"]["account"]["position"]
    plan = position.get("executionOrder")
    metadata = position.get("executionMetadata")
    evidence = position.get("executionEvidence") or {}
    if not plan or not metadata or not evidence.get("executionMetadataAtUs"):
        return None, ["fok_order_or_metadata_evidence_missing"]
    try:
        rules = venue_fok.constraints(metadata, position["market"], order["outcome"], order["decisionUs"])
        cap = venue_fok.legal_cap(position["strategyCap"], rules)
        profile = order['row']['metadata']['executionProfile']
        if profile == principal_fok.PROFILE:
            principal_fok.verify(position, rules)
        elif D(plan['shares']) < D(rules['minShares']):
            raise ValueError('below strict share minimum')
        if plan.get("profile") != profile or plan.get("orderType") != "FOK" or (
                plan["rules"] != rules or position.get("executionRules") != rules or
                D(plan["cap"]) != cap or D(position["cap"]) != cap or
                D(plan["budget"]) != D(position["budget"]) or
                D(plan["takerAmount"]) != D(plan["shares"]) * 1_000_000 or
                D(plan["makerAmount"]) != D(plan["principal"]) * 1_000_000 or
                not 0 <= order["executionUs"] - int(evidence["executionMetadataAtUs"]) <= 30_000_000):
            raise ValueError("inconsistent signed FOK order")
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None, ["fok_order_or_metadata_evidence_invalid"]
    clock = int(((evidence.get("timeSync") or {}).get("uncertaintyMs") or 0) * 1000)
    freshness = fresh(dict(sourceUs=book.source, receivedUs=book.updated, clockUncertaintyUs=clock), order["executionUs"])
    fill = None
    if profile == principal_fok.PROFILE:
        freshness = freshness and book.source <= order['executionUs']
    if freshness:
        if profile == principal_fok.PROFILE or venue_fok.quote_budget(
                book.asks(), D(plan["budget"]), cap, rate=rules["rate"], exponent=rules["exponent"]):
            try:
                fill = venue_fok.fill_fok(book.asks(), plan)
            except venue_fok.OrderRejected:
                pass  # The entire signed order is unfilled, never partially retained.
    return dict(fillable=bool(fill), fresh=freshness,
                depthAtCap=str(sum((size for (side, price), size in book.levels.items() if side == "ASK" and price <= cap), D(0))),
                sourceUs=book.source, receivedUs=book.updated, fill=fill), []


def _paper_execution(order: dict, book: Book, config: dict | None) -> tuple[dict | None, list[str]]:
    if not config:
        return None, ["monitor_execution_configuration_missing"]
    payload = order["row"].get("payload", {})
    quantity = D(str(payload["quantity"]))
    selling = order["kind"] == "PAPER_EXIT"
    required = ("early_exit_price", "enable_early_exit", "fee_model", "fee_rate") if selling else (
        "price_max", "entry_price_min", "fee_model", "fee_rate", "max_book_age_ms")
    if any(key not in config for key in required):
        return None, ["monitor_execution_configuration_incomplete"]
    if selling and not config["enable_early_exit"]:
        return None, ["early_exit_execution_configuration_disabled"]
    limit = D(str(config["early_exit_price" if selling else "price_max"]))
    side = "BID" if selling else "ASK"
    levels = [BookLevel(price, size) for (which, price), size in book.levels.items() if which == side]
    # The historical early-exit path has no age gate. Preserve that behavior;
    # adding the entry gate here would manufacture a different execution model.
    freshness = True if selling else 0 <= order["executionUs"] - book.updated <= integer(config["max_book_age_ms"]) * 1000
    consume = consume_bids if selling else consume_asks
    execution = consume(levels, quantity, limit, fee_model=config["fee_model"], fee_rate=D(str(config["fee_rate"]))) if freshness else None
    if execution and not selling and execution[0] < D(str(config["entry_price_min"])):
        execution = None
    filled = None
    if execution:
        vwap, fee, worst = execution
        filled = dict(quantity=str(quantity), vwap=str(vwap), fee=str(quantity*fee), worstPrice=str(worst))
        filled["netProceeds" if selling else "cost"] = str(quantity * (vwap-fee if selling else vwap+fee))
    depth = sum((x.size for x in levels if (x.price >= limit if selling else x.price <= limit)), D(0))
    return dict(fillable=bool(filled), fresh=freshness, depthAtCap=str(depth), sourceUs=book.source,
                receivedUs=book.updated, fill=filled), []


def execution_check(order: dict, replay: Replay, config: dict | None, input_reasons: list[str]) -> dict:
    """Require the old replay to reproduce the actual fill before attributing it."""
    result = {key: value for key, value in order.items() if key != "row"}
    result["strategyReplayStatus"] = "无法判定：未重放完整决策、调度、资金链和后续订单"
    reasons = list(input_reasons) + sorted(replay.coverage_reasons)
    token = order.get("tokenId")
    if replay.market != order["marketId"]:
        reasons.append("no_raw_market_state_at_execution")
    old, new = replay.old.get(token), replay.new.get(token)
    if not token:
        reasons.append("token_to_outcome_mapping_missing")
    if not old or not new or not old.initialized or not new.initialized:
        reasons.append("complete_initial_book_snapshot_missing")
    if not old or not new or replay.market != order["marketId"]:
        result.update(status="无法判定", coverageReasons=sorted(set(reasons)), coverageReasonDetails=coverage_details(reasons))
        return result
    try:
        if order["kind"] == "FILLED":
            previous, old_reasons = _candidate_execution(order, old)
            corrected, new_reasons = _candidate_execution(order, new)
        else:
            previous, old_reasons = _paper_execution(order, old, config)
            corrected, new_reasons = _paper_execution(order, new, config)
        reasons += old_reasons + new_reasons
        result.update(observedRawOldExecution=previous, observedRawGuardedExecution=corrected)
        if previous is not None:
            actual = order["row"]
            if order["kind"] == "FILLED":
                actual_values = {key: actual.get(key) for key in ("quantity", "cost", "fee", "vwap")}
            else:
                p = actual.get("payload", {})
                selling = order["kind"] == "PAPER_EXIT"
                fee_per_share = p.get("exitFeePerShare" if selling else "feePerShare")
                actual_values = dict(quantity=p.get("quantity"), vwap=p.get("exitVwap" if selling else "entryVwap"),
                                     fee=(str(D(str(p["quantity"])) * D(str(fee_per_share)))
                                          if p.get("quantity") is not None and fee_per_share is not None else None),
                                     **{("netProceeds" if selling else "cost"): p.get("netProceeds" if selling else "grossCost")})
            result["actualExecution"] = actual_values
            old_fill = previous.get("fill") or {}
            matches = bool(old_fill) and all(value is not None and key in old_fill and
                      abs(D(str(value))-D(str(old_fill[key]))) <= D("0.00000001") for key, value in actual_values.items())
            result["oldReplayMatchesActualFill"] = matches
            if not matches:
                reasons.append("old_replay_does_not_reproduce_recorded_fill")
            position = actual.get("account", {}).get("position") or {}
            source = position.get("executionSourceUs", (position.get("executionBook") or {}).get("sourceUs"))
            received = position.get("executionReceivedUs", (position.get("executionBook") or {}).get("receivedUs"))
            if source is not None and integer(source) != old.source:
                reasons.append("worker_execution_source_timestamp_does_not_match_raw_replay")
            if received is not None and integer(received) != old.updated:
                reasons.append("worker_execution_received_timestamp_does_not_match_raw_replay")
        if not reasons and previous is not None and corrected is not None:
            changed = any(previous.get(key) != corrected.get(key)
                          for key in ("fillable", "fresh", "depthAtCap", "fill"))
            result["status"] = "已验证执行变化" if changed else "已验证该单执行一致"
            if corrected["fillable"] and previous["fillable"]:
                old_fill, new_fill = previous["fill"], corrected["fill"]
                key = "netProceeds" if order["kind"] == "PAPER_EXIT" else "cost"
                delta = D(new_fill[key])-D(old_fill[key])
                result["conditionalAccountDelta"] = dict(
                    cashDelta=str(delta if key == "netProceeds" else -delta),
                    feeDelta=str(D(new_fill["fee"])-D(old_fill["fee"])),
                    quantityDelta=str(D(new_fill["quantity"])-D(old_fill["quantity"])),
                    assumption="固定该单原决策、预算、限价、调度和其他订单；不代表重算账户收益。")
            elif not corrected["fillable"]:
                old_fill = previous["fill"]
                selling = order["kind"] == "PAPER_EXIT"
                result["conditionalAccountDelta"] = dict(
                    cashDelta=str(-D(old_fill["netProceeds"]) if selling else D(old_fill["cost"])),
                    feeDelta=str(-D(old_fill["fee"])), quantityDelta=str(-D(old_fill["quantity"])),
                    assumption=("仅撤回该笔原卖出净收入" if selling else "仅撤回该笔原买入支出")+
                               "；后续仓位、结算、连败和资金链无法据此推算。")
        else:
            result["status"] = "无法判定"
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        reasons.append("unsupported_or_invalid_execution_record: " + str(exc))
        result["status"] = "无法判定"
    result["coverageReasons"] = sorted(set(reasons))
    result["coverageReasonDetails"] = coverage_details(reasons)
    return result
