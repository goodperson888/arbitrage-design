import json
from pathlib import Path
import threading

from arb_research.live.book_update_policy import decide_book_update, source_timestamp_us
from arb_research.live.quality_events import AsyncQualityJournal, BookQualityRecorder, bounded_update


def rows(directory):
    return [json.loads(line) for path in directory.glob("date=*/*.ndjson")
            for line in path.read_text().splitlines()]


def test_shared_timestamp_policy_is_strict_and_missing_preserves_high_water():
    assert decide_book_update(2000, 2000).accepted
    assert not decide_book_update(1000, 2000).accepted
    unknown = decide_book_update(0, 2000)
    assert unknown.accepted and unknown.high_water_us == 2000 and unknown.timestamp_missing
    for value in (None, "bad", "", -1, True):
        assert source_timestamp_us({"timestamp": value}) == 0
    assert source_timestamp_us({"timestamp": "123"}) == 123000


def test_rejection_lag_span_recovery_wait_and_actual_evidence(tmp_path):
    recorder = BookQualityRecorder(tmp_path, 10000000, max_source_age_us=2000000)
    recorder.observe("u", {"timestamp": "1000", "event_type": "book", "asks": []},
                     decide_book_update(1000000, 2000000), 3000000, "m", "c", 1, 1)
    recorder.observe("u", {"timestamp": "1500"}, decide_book_update(1500000, 2000000),
                     3200000, "m", "c", 2, 2)
    # A timestamp-less accepted message cannot prove that the source caught up.
    recorder.observe("u", {}, decide_book_update(0, 2000000), 3300000, "m", "c", 3, 3)
    assert len(recorder.snapshot()["activeIncidents"]) == 1
    recorder.observe("u", {"timestamp": "2000"}, decide_book_update(2000000, 2000000),
                     3600000, "m", "c", 4, 4)
    metadata = recorder.metadata("u", 2000000, 3600000, "c", 4)
    assert metadata["instrumentationVersion"] == 1
    assert metadata["lastRejectTimeUs"] == "3200000"
    recorder.close(4000000)
    saved = rows(tmp_path)
    rejected = [item for item in saved if item["eventType"] == "BOOK_UPDATE_REJECTED"]
    assert len(rejected) == 2
    assert rejected[0]["regressionUs"] == 1000000
    assert rejected[0]["sourceReceiveOffsetUs"] == 2000000
    recovered = next(item for item in saved if item["eventType"] == "BOOK_INCIDENT_RECOVERED")
    assert recovered["durationUs"] == 600000
    assert recovered["rejectedSpanUs"] == 200000
    assert recovered["recoveryWaitUs"] == 400000
    assert recovered["recoveryObserved"] is True
    assert recorder.snapshot()["journal"]["written"] == len(saved)


def test_reconnect_is_interruption_not_fake_recovery(tmp_path):
    recorder = BookQualityRecorder(tmp_path, 100, max_source_age_us=2000000)
    recorder.observe("u", {"timestamp": 1}, decide_book_update(1000, 2000),
                     4000, "m", "c", 1, 1)
    recorder.interrupt(9000, "reconnect")
    recorder.close(10000)
    event = next(item for item in rows(tmp_path) if item["eventType"] == "BOOK_INCIDENT_INTERRUPTED")
    assert event["durationUs"] == 5000 and event["recoveryWaitUs"] is None
    assert event["recoveryObserved"] is False


def test_before_and_recovery_offsets_are_actual_accepted_observations(tmp_path):
    recorder = BookQualityRecorder(tmp_path, 1000000, max_source_age_us=2000000)
    recorder.observe("u", {}, decide_book_update(1000000, 0), 1100000, "m", "c", 1, 1)
    # Missing timestamps preserve the last valid source observation, rather
    # than inventing a receive-source offset using the local receive time.
    recorder.observe("u", {}, decide_book_update(0, 1000000), 1150000, "m", "c", 2, 2)
    recorder.observe("u", {}, decide_book_update(900000, 1000000), 1200000, "m", "c", 3, 3)
    recorder.observe("u", {}, decide_book_update(950000, 1000000), 1300000, "m", "c", 4, 4)
    recorder.observe("u", {}, decide_book_update(1010000, 1000000), 1400000, "m", "c", 5, 5)
    recorder.close(1500000)
    saved = rows(tmp_path)
    rejected = [item for item in saved if item["eventType"] == "BOOK_UPDATE_REJECTED"]
    assert [item["beforeSourceReceiveOffsetUs"] for item in rejected] == [100000, 100000]
    recovered = next(item for item in saved if item["eventType"] == "BOOK_INCIDENT_RECOVERED")
    assert recovered["beforeAcceptedTimeUs"] == "1100000"
    assert recovered["beforeSourceReceiveOffsetUs"] == 100000
    assert recovered["recoverySourceReceiveOffsetUs"] == 390000


def test_reconnect_and_missing_timestamp_do_not_fabricate_preceding_offset(tmp_path):
    recorder = BookQualityRecorder(tmp_path, 1000000, max_source_age_us=2000000)
    recorder.observe("u", {}, decide_book_update(1000000, 0), 1100000, "m", "c", 1, 1)
    recorder.interrupt(1200000, "reconnect")
    recorder.observe("u", {}, decide_book_update(0, 0), 1300000, "m", "c2", 2, 1)
    recorder.observe("u", {}, decide_book_update(900000, 1000000), 1400000, "m", "c2", 3, 2)
    recorder.close(1500000)
    rejected = next(item for item in rows(tmp_path) if item["eventType"] == "BOOK_UPDATE_REJECTED")
    assert rejected["beforeSourceReceiveOffsetUs"] is None
    assert rejected["beforeAcceptedTimeUs"] is None
    assert rejected["previousAcceptedTimeUs"] is None
    interrupted = next(item for item in rows(tmp_path) if item["eventType"] == "BOOK_INCIDENT_INTERRUPTED")
    assert interrupted["recoverySourceReceiveOffsetUs"] is None


def test_nonblocking_overflow_has_status_and_persisted_gap(tmp_path):
    gate = threading.Event()
    class PausedJournal(AsyncQualityJournal):
        def _run(self):
            gate.wait(2)
            super()._run()
    journal = PausedJournal(tmp_path, "test", capacity=1)
    assert journal.append(dict(eventType="one", receivedTimeUs="1000"))
    assert not journal.append(dict(eventType="two", receivedTimeUs="2000"))
    assert journal.snapshot()["dropped"] == 1
    gate.set()
    journal.close()
    saved = rows(tmp_path)
    assert saved[0]["eventType"] == "QUALITY_LOG_GAP" and saved[0]["dropped"] == 1
    status = json.loads((tmp_path / "status-test.json").read_text())
    assert status["evidenceComplete"] is False and status["pending"] == 0


def test_disk_failure_is_visible_without_feed_exception(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("existing")
    journal = AsyncQualityJournal(blocked, "test")
    assert journal.append(dict(eventType="one", receivedTimeUs="1000"))
    journal.close()
    status = journal.snapshot()
    assert status["writeErrors"] == 1 and status["evidenceComplete"] is False
    assert "FileExistsError" in status["lastError"]


def test_snapshot_evidence_is_bounded_and_explicitly_truncated():
    evidence = bounded_update(dict(event_type="book", asks=[dict(price="1" * 1000, size="1")] * 100), "u")
    assert evidence["truncated"] is True
    assert len(evidence["update"]["asks"]) == 64
    assert len(evidence["update"]["asks"][0]["price"]) == 256


def test_source_offsets_notices_are_rate_limited_but_extremes_retained(tmp_path):
    recorder = BookQualityRecorder(tmp_path, 100, max_source_age_us=1000)
    for stamp in (10000, 11000, 12000):
        recorder.observe("u", {"timestamp": 1}, decide_book_update(1000, 1000),
                         stamp, "m", "c", 1, 1)
    recorder.close(13000)
    assert len([item for item in rows(tmp_path) if item["eventType"] == "BOOK_SOURCE_DELAYED"]) == 1
    assert recorder.snapshot()["suppressedNotices"] == 2
    assert recorder.snapshot()["maxSourceReceiveOffsetUs"] == 11000


def test_status_checkpoint_is_throttled_but_final_counters_are_saved(tmp_path, monkeypatch):
    replacements = []
    original = Path.replace
    def replace(path, target):
        replacements.append(str(target))
        return original(path, target)
    monkeypatch.setattr(Path, "replace", replace)
    journal = AsyncQualityJournal(tmp_path, "checkpoint-test")
    for index in range(50):
        assert journal.append(dict(eventType="test", receivedTimeUs=str(index + 1)))
    journal.close()
    assert len(replacements) <= 3
    status = json.loads((tmp_path / "status-checkpoint-test.json").read_text())
    assert status["written"] == 50 and status["pending"] == 0
