"""Calibration history is bounded diagnostic evidence, never financial input."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from arb_research.live.paper_quality import PaperQualityObserver
from arb_research.live.quality_events import AsyncQualityJournal, BookQualityRecorder
from arb_research.live.strategy_monitor import ResearchPaperMonitor


def sample(sequence=1, **values):
    return dict(eventType="CLOCK_SYNC", receivedTimeUs=str(1_000_000 + sequence),
        localTimeUs=str(800_000 + sequence), monotonicNs=str(sequence * 1000),
        attemptSequence=sequence, outcome="success", localAheadMs=-200.0,
        roundTripMs=20.0, uncertaintyMs=11.0, previousLocalAheadMs=None,
        offsetChangeMs=None, wallClockStepMs=None, clockAdjustmentMs=None,
        offsetJump=False, wallClockJump=False, **values)


def test_clock_recorder_preserves_signed_offsets_and_full_low_frequency_evidence(tmp_path):
    recorder = BookQualityRecorder(tmp_path, 1, max_source_age_us=2_000_000)
    event = sample()
    original = deepcopy(event)
    assert recorder.record_clock_sync(event)
    recorder.close(2_000_000)
    rows = [json.loads(line) for path in tmp_path.glob("date=*/*.ndjson")
            for line in path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["eventType"] == "CLOCK_SYNC"
    assert rows[0]["localAheadMs"] == -200.0 and rows[0]["offsetChangeMs"] is None
    assert rows[0]["sessionId"] == recorder.session_id
    assert event == original
    status = recorder.snapshot()
    assert status["clockSync"]["successes"] == 1
    assert status["clockSync"]["latest"]["receivedTimeUs"] == event["receivedTimeUs"]
    assert status["journal"]["written"] == 1


def test_clock_log_failures_are_fail_soft_and_explicit(tmp_path, monkeypatch):
    recorder = BookQualityRecorder(tmp_path, 1, max_source_age_us=2_000_000)
    def broken_append(row):
        raise OSError("diagnostic enqueue failed")
    monkeypatch.setattr(recorder.journal, "append", broken_append)
    event = sample()
    event.update(outcome="failure", roundTripMs=None, uncertaintyMs=None,
                 offsetJump=True, wallClockJump=True, error="timeout")
    assert recorder.record_clock_sync(event) is False
    status = recorder.snapshot()["clockSync"]
    assert status["failures"] == 1 and status["loggingErrors"] == 1
    assert status["offsetJumps"] == status["wallClockJumps"] == 1
    recorder.close(2_000_000)
    saved_status = json.loads((tmp_path / f"status-{recorder.session_id}.json").read_text())
    assert saved_status["evidenceComplete"] is False and saved_status["recordingErrors"] == 1


def test_idle_clock_recording_failure_is_persisted_without_a_followup_row_or_close(tmp_path, monkeypatch):
    saved = threading.Event()
    original_replace = Path.replace
    target = tmp_path / "status-idle-error.json"
    def observe_replace(path, destination):
        result = original_replace(path, destination)
        if destination == target and json.loads(target.read_text()).get("recordingErrors") == 1:
            saved.set()
        return result
    monkeypatch.setattr(Path, "replace", observe_replace)
    journal = AsyncQualityJournal(tmp_path, "idle-error")
    try:
        journal.note_recording_error(OSError("enqueue diagnostic failed"))
        assert saved.wait(3), "an idle logger must checkpoint evidence loss without another market event"
        status = json.loads(target.read_text())
        assert not status["evidenceComplete"] and status["recordingErrors"] == 1
        assert status["enqueued"] == status["written"] == 0
        assert journal._thread.is_alive()
    finally:
        journal.close()


def test_idle_unchanged_status_is_not_rewritten_periodically(tmp_path, monkeypatch):
    first_write = threading.Event()
    extra_write = threading.Event()
    original_replace = Path.replace
    target = tmp_path / "status-idle-stable.json"
    writes = []
    def observe_replace(path, destination):
        result = original_replace(path, destination)
        if destination == target:
            writes.append(1)
            (first_write if len(writes) == 1 else extra_write).set()
        return result
    monkeypatch.setattr(Path, "replace", observe_replace)
    journal = AsyncQualityJournal(tmp_path, "idle-stable")
    try:
        assert first_write.wait(3)
        assert not extra_write.wait(1.25), "an unchanged idle journal must avoid periodic disk writes"
        assert len(writes) == 1
    finally:
        journal.close()


def test_error_during_status_write_remains_dirty_for_followup_checkpoint(tmp_path, monkeypatch):
    ready, injected, saved = threading.Event(), threading.Event(), threading.Event()
    original_replace = Path.replace
    target = tmp_path / "status-racing-error.json"
    journal_holder = {}
    def observe_replace(path, destination):
        if destination == target and not injected.is_set():
            assert ready.wait(3)
            injected.set()
            journal_holder["journal"].note_recording_error(OSError("arrived during checkpoint"))
        result = original_replace(path, destination)
        if destination == target and json.loads(target.read_text()).get("recordingErrors") == 1:
            saved.set()
        return result
    monkeypatch.setattr(Path, "replace", observe_replace)
    journal = AsyncQualityJournal(tmp_path, "racing-error")
    journal_holder["journal"] = journal
    ready.set()
    try:
        assert injected.wait(3)
        assert saved.wait(3), "concurrent evidence loss must not be cleared by an older checkpoint"
        assert json.loads(target.read_text())["evidenceComplete"] is False
    finally:
        journal.close()


def test_clock_archive_counts_all_rows_but_retains_bounded_detail_without_alert_flooding(tmp_path):
    observer = PaperQualityObserver(tmp_path)
    observer._consume(dict(eventType="FEED_HEALTH", receivedTimeUs="1", error="feed issue"))
    for sequence in range(1, 502):
        observer._consume(sample(sequence))
    event = sample(502)
    event.update(outcome="failure", roundTripMs=None, uncertaintyMs=None,
                 wallClockJump=True, offsetJump=True)
    observer._consume(event)
    event = sample(503)
    event.pop("outcome")
    observer._consume(event)
    data = observer.query()
    history = data["clockSync"]
    assert history["summary"] == dict(total=503, successes=501, failures=1,
        offsetJumps=1, wallClockJumps=1, unknownOutcomes=1)
    assert history["retainedSamples"] == history["retainedLimit"] == 500
    assert history["evictedSamples"] == 3
    assert len(history["samples"]) == history["displayLimit"] == 50
    assert history["samples"][0]["attemptSequence"] == 503
    assert history["samples"][-1]["attemptSequence"] == 454
    assert data["alerts"] == [dict(eventType="FEED_HEALTH", receivedTimeUs="1", error="feed issue")]
    assert data["summary"]["incidentCount"] == 0


def test_clock_archive_refresh_is_incremental_and_preserves_input(tmp_path):
    quality = tmp_path / "quality/date=1970-01-01"
    quality.mkdir(parents=True)
    path = quality / "part-session-0001.ndjson"
    rows = [sample(1), sample(2)]
    rows[1].update(outcome="failure", roundTripMs=None, uncertaintyMs=None)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    original = path.read_bytes()
    observer = PaperQualityObserver(tmp_path)
    observer.refresh()
    observer.refresh()
    history = observer.query()["clockSync"]
    assert history["summary"]["total"] == 2
    assert history["samples"][0]["roundTripMs"] is None
    assert path.read_bytes() == original


def test_account_details_do_not_repeat_global_clock_history(tmp_path, monkeypatch):
    observer = PaperQualityObserver(tmp_path)
    observer._consume(sample())
    monkeypatch.setattr(observer, "_account", lambda data, account: None)
    assert "clockSync" in observer.query()
    assert "clockSync" not in observer.query(account={"meta": {"complete": True}})


@pytest.mark.parametrize("fail_context,fail_run", [(False, False), (False, True), (True, False), (False, "cancel")])
def test_monitor_clock_listener_is_scoped_and_subscribed_before_initial_sync(monkeypatch, fail_context, fail_run):
    import arb_research.live.strategy_monitor as module
    received, state = [], dict(listener=None, unsubscribed=0)
    class Context:
        async def __aenter__(self):
            assert state["listener"] is not None
            if fail_context:
                raise OSError("context failed")
            return self
        async def __aexit__(self, *exc):
            return False
    class Clock:
        def add_sync_listener(self, listener):
            assert state["listener"] is None
            state["listener"] = listener
            def unsubscribe():
                state.update(listener=None, unsubscribed=state["unsubscribed"] + 1)
            return unsubscribe
        def client(self, proxy):
            return Context()
    monitor = ResearchPaperMonitor.__new__(ResearchPaperMonitor)
    monitor.config = SimpleNamespace(proxy=None)
    monitor.quality = SimpleNamespace(record_clock_sync=received.append)
    monitor.runtime = SimpleNamespace(start=lambda: None, stop=lambda: None,
        update=lambda **fields: None, heartbeat=lambda lag: None)
    monitor.stop_event = asyncio.Event()
    async def run_with_clock(client, duration):
        state["listener"](sample())
        if fail_run == "cancel":
            raise asyncio.CancelledError()
        if fail_run:
            raise RuntimeError("run failed")
    monitor._run_with_clock = run_with_clock
    monkeypatch.setattr(module, "market_clock", Clock())
    if fail_context or fail_run:
        expected = OSError if fail_context else asyncio.CancelledError if fail_run == "cancel" else RuntimeError
        with pytest.raises(expected):
            asyncio.run(monitor.run())
    else:
        asyncio.run(monitor.run())
    assert state["listener"] is None and state["unsubscribed"] == 1
    assert len(received) == (0 if fail_context else 1)
