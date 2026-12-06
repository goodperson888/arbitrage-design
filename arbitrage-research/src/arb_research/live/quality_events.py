"""Bounded, asynchronous anomaly evidence; never a full market feed archive."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any
from uuid import uuid4

from .book_update_policy import BookUpdateDecision


class AsyncQualityJournal:
    """Only enqueue on the feed path. Queue/disk losses are explicitly counted."""

    def __init__(self, directory: Path, session_id: str, *, capacity: int = 4096,
                 max_file_bytes: int = 8 * 1024 * 1024) -> None:
        self.directory = directory
        self.session_id = session_id
        self.max_file_bytes = max(1024, int(max_file_bytes))
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=capacity)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        self._last_status_at = 0.0
        self._last_saved_status: dict[str, Any] | None = None
        self._stats: dict[str, Any] = dict(
            sessionId=session_id, enqueued=0, written=0, dropped=0, writeErrors=0, recordingErrors=0,
            lastError=None, lastWrittenTimeUs=None, coverage="anomalies_and_clock_calibration",
            evidenceComplete=True, drainIncomplete=False,
        )
        self._thread = threading.Thread(target=self._run, name="paper-quality-log", daemon=True)
        self._thread.start()

    def append(self, row: dict[str, Any]) -> bool:
        with self._lock:
            if self._closed:
                self._stats["dropped"] += 1
                self._stats["evidenceComplete"] = False
                return False
            try:
                self._queue.put_nowait({"schemaVersion": 1, "sessionId": self.session_id, **row})
            except queue.Full:
                self._stats["dropped"] += 1
                self._stats["evidenceComplete"] = False
                return False
            self._stats["enqueued"] += 1
            return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {**self._stats, "pending": self._queue.unfinished_tasks,
                    "queueCapacity": self._queue.maxsize}

    def note_recording_error(self, error: Exception) -> None:
        """Persist pre-enqueue evidence loss without attempting I/O on the caller."""
        with self._lock:
            self._stats["recordingErrors"] += 1
            self._stats["lastError"] = f"{type(error).__name__}: {error}"[:500]
            self._stats["evidenceComplete"] = False

    def close(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._closed = True
        self._stop.set()
        self._thread.join(timeout=max(0.0, timeout))
        if self._thread.is_alive():
            with self._lock:
                self._stats["drainIncomplete"] = True
                self._stats["evidenceComplete"] = False

    def _run(self) -> None:
        handle = None
        current_day = ""
        part = 0
        size = 0
        reported_dropped = reported_errors = reported_recording_errors = 0
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    row = self._queue.get(timeout=.1)
                except queue.Empty:
                    # A dropped/pre-enqueue event can dirty status without a
                    # later row to wake this writer. Check cheaply while idle;
                    # unchanged state performs no disk I/O.
                    self._write_status()
                    continue
                try:
                    stamp = int(row.get("receivedTimeUs") or time.time_ns() // 1000)
                    day = datetime.fromtimestamp(stamp / 1_000_000, timezone.utc).strftime("%Y-%m-%d")
                    if handle is None or day != current_day or size >= self.max_file_bytes:
                        if handle is not None:
                            handle.close()
                        if day != current_day:
                            part = 0
                        current_day = day
                        part += 1
                        folder = self.directory / f"date={day}"
                        folder.mkdir(parents=True, exist_ok=True)
                        path = folder / f"part-{self.session_id}-{part:04d}.ndjson"
                        handle = path.open("a", encoding="utf-8")
                        size = path.stat().st_size
                    with self._lock:
                        dropped, errors = self._stats["dropped"], self._stats["writeErrors"]
                        recording_errors = self._stats["recordingErrors"]
                    if dropped > reported_dropped or errors > reported_errors or recording_errors > reported_recording_errors:
                        gap = dict(schemaVersion=1, sessionId=self.session_id,
                                   eventType="QUALITY_LOG_GAP", receivedTimeUs=str(stamp),
                                   dropped=dropped - reported_dropped,
                                   writeErrors=errors - reported_errors,
                                   recordingErrors=recording_errors - reported_recording_errors,
                                   evidenceComplete=False)
                        line = json.dumps(gap, ensure_ascii=False, separators=(",", ":")) + "\n"
                        handle.write(line)
                        size += len(line.encode("utf-8"))
                        reported_dropped, reported_errors = dropped, errors
                        reported_recording_errors = recording_errors
                    line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                    handle.write(line)
                    handle.flush()
                    size += len(line.encode("utf-8"))
                    with self._lock:
                        self._stats["written"] += 1
                        self._stats["lastWrittenTimeUs"] = str(stamp)
                except Exception as exc:
                    with self._lock:
                        self._stats["writeErrors"] += 1
                        self._stats["lastError"] = f"{type(exc).__name__}: {exc}"[:500]
                        self._stats["evidenceComplete"] = False
                    if handle is not None:
                        try:
                            handle.close()
                        except OSError:
                            pass
                        handle = None
                    # A full/failed disk must not produce an unrestricted retry
                    # storm. This waits only on the background logger; close
                    # wakes it immediately so shutdown can count the backlog.
                    self._stop.wait(.05)
                finally:
                    self._queue.task_done()
                self._write_status()
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError as exc:
                    with self._lock:
                        self._stats["writeErrors"] += 1
                        self._stats["lastError"] = f"{type(exc).__name__}: {exc}"[:500]
                        self._stats["evidenceComplete"] = False
            self._write_status(force=True)

    def _write_status(self, *, force: bool = False) -> None:
        # A session-specific file avoids races between two accidental monitors.
        monotonic_now = time.monotonic()
        if not force and monotonic_now - self._last_status_at < 1:
            return
        status = self.snapshot()
        if not force and status == self._last_saved_status:
            return
        self._last_status_at = monotonic_now
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            target = self.directory / f"status-{self.session_id}.json"
            temporary = target.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
            temporary.replace(target)
            # Remember exactly what was saved, never a new snapshot here: an
            # error arriving during I/O must remain dirty for the next check.
            self._last_saved_status = status
        except OSError as exc:
            with self._lock:
                self._stats["lastError"] = f"{type(exc).__name__}: {exc}"[:500]
                self._stats["evidenceComplete"] = False


def bounded_update(message: dict[str, Any], token: str) -> dict[str, Any]:
    """Keep enough to identify the update without copying an unlimited book."""
    truncated = False
    def scalar(value: Any) -> Any:
        nonlocal truncated
        if isinstance(value, str) and len(value) > 256:
            truncated = True
            return value[:256]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        truncated = True
        return str(value)[:256]
    result = {key: scalar(value) for key, value in message.items()
              if key in {"event_type", "asset_id", "timestamp", "hash", "market"}}
    for key in ("asks", "bids", "price_changes"):
        values = message.get(key)
        if not isinstance(values, list):
            continue
        if key == "price_changes":
            values = [item for item in values if isinstance(item, dict)
                      and str(item.get("asset_id", "")) == token]
        truncated |= len(values) > 64
        result[key] = [{field: scalar(value) for field, value in item.items()
                        if field in {"price", "size", "side", "asset_id", "best_bid", "best_ask", "hash"}}
                       for item in values[:64] if isinstance(item, dict)]
    return {"update": result, "truncated": truncated, "maxLevelsPerSide": 64}


class BookQualityRecorder:
    def __init__(self, directory: Path, started_us: int, *, max_source_age_us: int) -> None:
        self.started_us = started_us
        self.session_id = f"{started_us}-{uuid4().hex[:8]}"
        self.journal = AsyncQualityJournal(directory, self.session_id)
        self.max_source_age_us = max_source_age_us
        self._lock = threading.RLock()
        self.active: dict[str, dict[str, Any]] = {}
        self.last_by_token: dict[str, dict[str, Any]] = {}
        self.recent: list[dict[str, Any]] = []
        self._notice_times: dict[tuple[str, str], int] = {}
        self._watermark_received_us: dict[str, int] = {}
        self._accepted_source_receive_offset_us: dict[str, int] = {}
        self.latest_clock_sync: dict[str, Any] | None = None
        self.clock_stats = dict(successes=0, failures=0, offsetJumps=0,
                                wallClockJumps=0, loggingErrors=0)
        self.stats = dict(rejectedUpdates=0, recoveredIncidents=0, interruptedIncidents=0,
                          maxRegressionUs=0, maxIncidentDurationUs=0,
                          maxSourceReceiveOffsetUs=None, minSourceReceiveOffsetUs=None,
                          suppressedNotices=0)

    def record_clock_sync(self, event: dict[str, Any]) -> bool:
        """Low-frequency calibration evidence uses the existing nonblocking log.

        Diagnostics must never alter calibration or trading when an observer or
        a disk is unhealthy. Queue and disk losses remain journal evidence gaps.
        """
        try:
            row = {**event, "eventType": "CLOCK_SYNC"}
            with self._lock:
                self.latest_clock_sync = row
                if row.get("outcome") in {"success", "failure"}:
                    key = "successes" if row["outcome"] == "success" else "failures"
                    self.clock_stats[key] += 1
                self.clock_stats["offsetJumps"] += int(row.get("offsetJump") is True)
                self.clock_stats["wallClockJumps"] += int(row.get("wallClockJump") is True)
            return self.journal.append(row)
        except Exception as exc:
            with self._lock:
                self.clock_stats["loggingErrors"] += 1
            self.journal.note_recording_error(exc)
            return False

    def observe(self, token: str, message: dict[str, Any], decision: BookUpdateDecision,
                received_us: int, market_id: str, connection_id: str | None,
                receive_sequence: int, connection_receive_sequence: int) -> None:
        with self._lock:
            offset = received_us - decision.source_us if decision.source_us else None
            if offset is not None:
                for key, function in (("maxSourceReceiveOffsetUs", max), ("minSourceReceiveOffsetUs", min)):
                    old = self.stats[key]
                    self.stats[key] = offset if old is None else function(old, offset)
            common = dict(receivedTimeUs=str(received_us), marketId=market_id, tokenId=token,
                          connectionId=connection_id, receiveSequence=receive_sequence,
                          connectionReceiveSequence=connection_receive_sequence,
                          monitorSessionStartedUs=str(self.started_us),
                          sourceTimeUs=str(decision.source_us) if decision.source_us else None,
                          highWaterSourceTimeUs=str(decision.high_water_us),
                          sourceReceiveOffsetUs=offset)
            previous_received_us = self._watermark_received_us.get(token)
            common["previousAcceptedTimeUs"] = str(previous_received_us) if previous_received_us is not None else None
            common["sincePreviousAcceptedUs"] = max(0, received_us - previous_received_us) if previous_received_us is not None else None
            if not decision.accepted:
                incident = self.active.get(token)
                if incident is None:
                    incident = dict(incidentId=uuid4().hex, firstRejectTimeUs=str(received_us),
                                    marketId=market_id, tokenId=token, rejectedUpdates=0,
                                    maxRegressionUs=0, connectionId=connection_id,
                                    beforeSourceReceiveOffsetUs=self._accepted_source_receive_offset_us.get(token),
                                    beforeAcceptedTimeUs=str(previous_received_us) if previous_received_us is not None else None)
                    self.active[token] = incident
                incident["lastRejectTimeUs"] = str(received_us)
                incident["rejectedUpdates"] += 1
                incident["maxRegressionUs"] = max(incident["maxRegressionUs"], decision.regression_us)
                self.stats["rejectedUpdates"] += 1
                self.stats["maxRegressionUs"] = max(self.stats["maxRegressionUs"], decision.regression_us)
                self.last_by_token[token] = dict(incidentId=incident["incidentId"],
                                                lastRejectTimeUs=str(received_us),
                                                regressionUs=decision.regression_us)
                self.journal.append({**common, "eventType": "BOOK_UPDATE_REJECTED",
                                     "incidentId": incident["incidentId"],
                                     "firstRejectTimeUs": incident["firstRejectTimeUs"],
                                     "beforeSourceReceiveOffsetUs": incident["beforeSourceReceiveOffsetUs"],
                                     "beforeAcceptedTimeUs": incident["beforeAcceptedTimeUs"],
                                     "regressionUs": decision.regression_us,
                                     "reason": "source_timestamp_regression",
                                     "evidence": bounded_update(message, token)})
            elif decision.source_us and token in self.active:
                self._finish(token, received_us, "BOOK_INCIDENT_RECOVERED", common)
            if decision.accepted and decision.source_us:
                self._watermark_received_us[token] = received_us
                self._accepted_source_receive_offset_us[token] = offset
            if decision.timestamp_missing:
                self._notice("BOOK_TIMESTAMP_MISSING", token, received_us,
                             {**common, "reason": "missing_or_invalid_source_timestamp"})
            elif offset is not None and (offset > self.max_source_age_us or offset < -self.max_source_age_us):
                self._notice("BOOK_SOURCE_DELAYED" if offset >= 0 else "BOOK_CLOCK_OFFSET",
                             token, received_us, common)

    def _notice(self, kind: str, token: str, received_us: int, common: dict[str, Any]) -> None:
        key = (kind, token)
        previous = self._notice_times.get(key)
        if previous is not None and received_us - previous < 5_000_000:
            self.stats["suppressedNotices"] += 1
            return
        self._notice_times[key] = received_us
        self.journal.append({**common, "eventType": kind, "noticeIntervalUs": 5_000_000})

    def _finish(self, token: str, received_us: int, kind: str, extra: dict[str, Any]) -> None:
        incident = self.active.pop(token)
        row = {**incident, **extra, "eventType": kind,
               "receivedTimeUs": str(received_us),
               "rejectedSpanUs": max(0, int(incident["lastRejectTimeUs"]) - int(incident["firstRejectTimeUs"])),
               "durationUs": max(0, received_us - int(incident["firstRejectTimeUs"])),
               "recoveryWaitUs": max(0, received_us - int(incident["lastRejectTimeUs"]))
               if kind == "BOOK_INCIDENT_RECOVERED" else None,
               "recoverySourceReceiveOffsetUs": extra.get("sourceReceiveOffsetUs")
               if kind == "BOOK_INCIDENT_RECOVERED" else None,
               "recoveryObserved": kind == "BOOK_INCIDENT_RECOVERED"}
        counter = "recoveredIncidents" if row["recoveryObserved"] else "interruptedIncidents"
        self.stats[counter] += 1
        self.stats["maxIncidentDurationUs"] = max(self.stats["maxIncidentDurationUs"], row["durationUs"])
        self.recent.append(row)
        self.recent = self.recent[-20:]
        self.journal.append(row)

    def interrupt(self, received_us: int, reason: str) -> None:
        with self._lock:
            for token in list(self.active):
                self._finish(token, received_us, "BOOK_INCIDENT_INTERRUPTED", {"reason": reason})
            self._watermark_received_us.clear()
            self._accepted_source_receive_offset_us.clear()

    def metadata(self, token: str, source_us: int, received_us: int,
                 connection_id: str | None, receive_sequence: int) -> dict[str, Any]:
        with self._lock:
            journal = self.journal.snapshot()
            return {"schemaVersion": 1, "instrumentationVersion": 1,
                    "sessionId": self.session_id,
                    "monitorSessionStartedUs": str(self.started_us),
                    "connectionId": connection_id, "receiveSequence": receive_sequence,
                    "tokenId": token, "bookSourceTimeUs": str(source_us) if source_us else None,
                    "sourceReceiveOffsetUs": received_us - source_us if source_us else None,
                    "activeIncidentId": self.active.get(token, {}).get("incidentId"),
                    **self.last_by_token.get(token, {}),
                    "anomalyEvidenceComplete": journal["evidenceComplete"],
                    "anomalyLogPending": journal["pending"],
                    "loggingDropped": journal["dropped"],
                    "loggingWriteErrors": journal["writeErrors"],
                    "rawCoverage": "sampled",
                    "executionAssumptions": ["independent_paper_accounts", "no_network_or_matching_queue_simulation"]}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"schemaVersion": 1, "startedAtUs": str(self.started_us),
                    **self.stats, "journal": self.journal.snapshot(),
                    "clockSync": {**self.clock_stats, "latest": self.latest_clock_sync},
                    "activeIncidents": [dict(item) for item in self.active.values()],
                    "recentIncidents": list(self.recent),
                    "latencyDefinition": "sourceReceiveOffsetUs includes clock offset; it is not pure network latency"}

    def close(self, received_us: int) -> None:
        self.interrupt(received_us, "monitor_stopped_before_observed_recovery")
        self.journal.close()
