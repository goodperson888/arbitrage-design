"""Low-rate calibration observations, independent of trades and feed status changes."""
from __future__ import annotations

from copy import deepcopy
import threading
from typing import Any, Callable


class ClockSyncDiagnostics:
    """Listeners must only enqueue; failures never change clock calibration."""

    JUMP_THRESHOLD_MS = 100.0

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._listeners: dict[object, Callable[[dict[str, Any]], Any]] = {}
        self._sequence = 0
        self._previous_wall_ns: int | None = None
        self._previous_monotonic_ns: int | None = None
        self._previous_ahead_ms: float | None = None
        self._previous_uncertainty_ms: float | None = None
        self._listener_errors = 0
        self._last_listener_error: str | None = None

    def add_listener(self, callback: Callable[[dict[str, Any]], Any]) -> Callable[[], None]:
        token = object()
        with self._lock:
            self._listeners[token] = callback

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.pop(token, None)

        return unsubscribe

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(completedRounds=self._sequence, listenerErrors=self._listener_errors,
                        lastListenerError=self._last_listener_error)

    def complete_round(self, *, success: bool, started_ns: int, started_wall_ns: int,
                       completed_ns: int, local_ns: int, received_us: int,
                       time_sync: dict[str, Any], attempts: list[dict[str, Any]],
                       clock_adjustment_ms: float | None = None) -> None:
        with self._lock:
            self._sequence += 1
            previous_wall = self._previous_wall_ns
            previous_mono = self._previous_monotonic_ns
            # The first round can still observe a wall-clock change during its requests.
            wall_step_ms = ((local_ns - (previous_wall if previous_wall is not None else started_wall_ns))
                            - (completed_ns - (previous_mono if previous_mono is not None else started_ns))) / 1e6
            ahead = time_sync.get("localAheadMs")
            uncertainty = time_sync.get("uncertaintyMs") if success else None
            offset_change = (ahead - self._previous_ahead_ms
                             if success and ahead is not None and self._previous_ahead_ms is not None else None)
            # RTT-derived uncertainty is an estimate, not a guaranteed error bound.
            offset_threshold = max(self.JUMP_THRESHOLD_MS,
                                   (uncertainty or 0) + (self._previous_uncertainty_ms or 0))
            row = dict(schemaVersion=1, eventType="CLOCK_SYNC", receivedTimeUs=str(received_us),
                       localTimeUs=str(local_ns // 1000), monotonicNs=str(completed_ns),
                       attemptSequence=self._sequence, outcome="success" if success else "failure",
                       source=time_sync.get("source"), endpoint=time_sync.get("endpoint") if success else None,
                       attemptedEndpoints=list(dict.fromkeys(item["endpoint"] for item in attempts)),
                       roundDurationMs=max(0, completed_ns - started_ns) / 1e6,
                       localAheadMs=ahead, previousLocalAheadMs=self._previous_ahead_ms,
                       offsetChangeMs=offset_change,
                       roundTripMs=time_sync.get("roundTripMs") if success else None,
                       uncertaintyMs=uncertainty, wallClockStepMs=wall_step_ms,
                       clockAdjustmentMs=clock_adjustment_ms if success else None,
                       offsetJump=offset_change is not None and abs(offset_change) >= offset_threshold,
                       wallClockJump=abs(wall_step_ms) >= self.JUMP_THRESHOLD_MS,
                       jumpThresholdMs=offset_threshold, wallClockJumpThresholdMs=self.JUMP_THRESHOLD_MS,
                       timeSync=deepcopy(time_sync), attempts=deepcopy(attempts),
                       error=None if success else time_sync.get("error"),
                       timingDefinition="localAheadMs is estimated against the calibration source; "
                           "wallClockStepMs compares wall and monotonic elapsed time and can include suspend effects; "
                           "none of these values measures one-way network latency")
            self._previous_wall_ns, self._previous_monotonic_ns = local_ns, completed_ns
            if success:
                self._previous_ahead_ms, self._previous_uncertainty_ms = ahead, uncertainty
            callbacks = list(self._listeners.values())
        for callback in callbacks:
            try:
                callback(deepcopy(row))
            except Exception as exc:
                with self._lock:
                    self._listener_errors += 1
                    self._last_listener_error = f"{type(exc).__name__}: {exc}"[:512]
