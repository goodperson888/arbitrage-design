"""Small additive execution evidence shared by all candidate paper engines.

This describes what the simulator observed, never an exchange fill guarantee.
It deliberately does not change order sizing, fees, timing or acceptance rules.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation


def execution_evidence(pending, book, now, *, fill=None, reason=None, time_sync=None):
    try:
        return _execution_evidence(pending, book, now, fill=fill, reason=reason, time_sync=time_sync)
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError) as exc:
        # Diagnostics must not interrupt a financial branch after pending or
        # cash have already been updated. Preserve the anomaly, never fake zero.
        return dict(schemaVersion=1, status="undetermined", coverage="partial",
            flags=["evidence_parse_error"], reason=reason, executionUs=now,
            error=f"{type(exc).__name__}: {exc}"[:300])


def _execution_evidence(pending, book, now, *, fill=None, reason=None, time_sync=None):
    book = book or {}
    quality = dict(book.get("quality") or {})
    decision = int(pending.get("decisionUs", now))
    source, received = int(book.get("sourceUs") or 0), int(book.get("receivedUs") or 0)
    cap = Decimal(str(pending.get("cap", 0)))
    depth = sum((Decimal(str(size)) for price, size in book.get("asks", ())
                 if 0 < Decimal(str(price)) <= cap and Decimal(str(size)) > 0), Decimal(0))
    flags = []
    tolerance = min(501_000, max(0, int(book.get("clockUncertaintyUs", 0))))
    if not source or not received:
        flags.append("book_timestamp_missing")
    elif not (-tolerance <= now - source <= 2_000_000 and 0 <= now - received <= 2_000_000):
        flags.append("book_stale_or_future")
    if now - int(pending.get("dueUs", now)) > 1_000_000:
        flags.append("scheduler_late")
    reject_at = int(quality.get("lastRejectTimeUs") or 0)
    if quality.get("activeIncidentId"):
        flags.append("open_book_incident")
    if decision <= reject_at <= now:
        flags.append("rejected_book_update_during_order")
    if time_sync and time_sync.get("status") != "synced":
        flags.append("clock_not_synced")
    if reason:
        flags.append("simulation_no_fill")
    instrumented = quality.get("instrumentationVersion") == 1
    partial = (not instrumented or quality.get("anomalyEvidenceComplete") is False
               or bool(quality.get("loggingDropped") or quality.get("loggingWriteErrors")))
    return dict(schemaVersion=1, decisionUs=decision, executionUs=now,
        status="observed_anomaly" if flags else "undetermined" if partial else "clean",
        coverage="partial" if partial else "runtime_observations_only",
        flags=flags, reason=reason, model="independent-full-budget-delay300-age2000-fee0.07-v1",
        actualDelayMs=(now - decision) / 1000,
        schedulerLatenessMs=max(0, now - int(pending.get("dueUs", now))) / 1000,
        sourceTimeUs=source or None, receivedTimeUs=received or None,
        sourceAgeMs=(now - source) / 1000 if source else None,
        receivedAgeMs=(now - received) / 1000 if received else None,
        sourceReceiveDeltaMs=(received - source) / 1000 if source and received else None,
        priceCap=str(cap), depthAtCapShares=str(depth), budget=str(pending.get("budget", "0")),
        fill={key: fill[key] for key in ("quantity", "cost", "fee", "vwap", "effectivePrice", "worstPrice")
              if key in (fill or {})},
        bookQuality=quality, timeSync=time_sync or {},
        limitations=["各策略独立模拟，共享行情不扣减其他策略的可成交深度。",
                     "未模拟交易所排队、拒单、真实网络往返与其他参与者抢单；校验状态不代表实盘成交保证。",
                     "来源与接收时间差含本机时钟偏差，不能单独解释为网络延迟。"])
