"""One timestamp policy for live books and evidence replays.

A source timestamp is a venue clock value, not a local receive sequence. Equal
timestamps can carry different price levels and must remain eligible. Callers
own per-token watermarks and clear them when the connection changes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BookUpdateDecision:
    accepted: bool
    source_us: int
    high_water_us: int
    regression_us: int
    timestamp_missing: bool


def source_timestamp_us(message: dict[str, Any]) -> int:
    """Return the positive millisecond venue timestamp in microseconds."""
    try:
        value = message.get("timestamp")
        if isinstance(value, bool):
            return 0
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return parsed * 1_000 if parsed > 0 else 0


def decide_book_update(source_us: int, previous_source_us: int) -> BookUpdateDecision:
    source_us = max(0, int(source_us))
    previous_source_us = max(0, int(previous_source_us))
    regression = max(0, previous_source_us - source_us) if source_us else 0
    return BookUpdateDecision(
        accepted=not regression,
        source_us=source_us,
        high_water_us=max(previous_source_us, source_us),
        regression_us=regression,
        timestamp_missing=not source_us,
    )
