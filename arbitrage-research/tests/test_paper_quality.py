"""Evidence must stay separate from financial truth and missing history."""
from copy import deepcopy
from decimal import Decimal as D
import json
import threading

import pytest

from arb_research.live.execution_quality import execution_evidence
from arb_research.live.paper_quality import PaperQualityObserver
from arb_research.live.paper_analytics import PaperAnalyticsObserver
from tests.test_paper_analytics import ledger, write_rows


def pending():
    return dict(decisionUs=1_000_000, dueUs=1_300_000, cap=".5", budget="1")


def book(**quality):
    return dict(sourceUs=1_200_000, receivedUs=1_250_000,
                asks=[(".4", "100"), (".6", "1000")],
                quality=dict(instrumentationVersion=1, **quality))


def test_execution_evidence_depth_limit_and_unknown_are_honest():
    old = execution_evidence(pending(), {k: v for k, v in book().items() if k != "quality"}, 1_300_000)
    assert old["status"] == "undetermined" and old["coverage"] == "partial"
    new = execution_evidence(pending(), book(), 1_300_000)
    assert new["status"] == "clean" and new["depthAtCapShares"] == "100"
    assert new["sourceAgeMs"] == 100 and new["receivedAgeMs"] == 50
    assert new["actualDelayMs"] == 300 and new["sourceReceiveDeltaMs"] == 50
    loss = execution_evidence(pending(), book(loggingDropped=1), 1_300_000)
    assert loss["status"] == "undetermined"
    active = execution_evidence(pending(), book(activeIncidentId="open", lastRejectTimeUs=900000), 1_300_000)
    assert active["status"] == "observed_anomaly" and "open_book_incident" in active["flags"]


def test_execution_anomaly_and_simulated_no_fill_reasons_do_not_change_orders():
    p, b = pending(), book(lastRejectTimeUs="1250000")
    before = deepcopy((p, b))
    evidence = execution_evidence(p, b, 1_300_000, reason="深度不足")
    assert evidence["status"] == "observed_anomaly"
    assert set(evidence["flags"]) == {"rejected_book_update_during_order", "simulation_no_fill"}
    assert (p, b) == before
    stale = execution_evidence(p, b, 4_000_000, time_sync={"status": "expired"})
    assert {"scheduler_late", "book_stale_or_future", "clock_not_synced"} <= set(stale["flags"])
    invalid = execution_evidence(p, book(), 1_300_000, fill={"cost": "invalid"})
    assert invalid["fill"]["cost"] == "invalid"  # captured values remain evidence, never financial input
    broken_book = book()
    broken_book["asks"] = [("bad", "10")]
    invalid = execution_evidence(p, broken_book, 1_300_000)
    assert invalid["status"] == "undetermined" and invalid["flags"] == ["evidence_parse_error"]


def test_quality_reader_incremental_episode_timing_and_nested_logging_failures(tmp_path):
    data = tmp_path / "data"
    path = data / "quality/date=2026-12-01/part-test.ndjson"
    path.parent.mkdir(parents=True)
    rows = [dict(eventType="BOOK_UPDATE_REJECTED", incidentId="i", marketId="m",
                 tokenId="u", receivedTimeUs=str(at), firstRejectTimeUs="1000000",
                 regressionUs=3000, sourceReceiveOffsetUs=100000) for at in (1_000_000, 1_020_000)]
    rows.append(dict(eventType="BOOK_INCIDENT_RECOVERED", incidentId="i", marketId="m",
        tokenId="u", receivedTimeUs="1100000", firstRejectTimeUs="1000000",
        lastRejectTimeUs="1020000", durationUs=100000, sourceReceiveOffsetUs=200000))
    write_rows(path, rows)
    original = path.read_bytes()
    observer = PaperQualityObserver(data)
    observer.refresh()
    observer.refresh()
    result = observer.query({"journal": {"dropped": 2, "writeErrors": 3}})
    assert result["summary"]["rejectedUpdates"] == 2
    assert result["summary"]["incidentCount"] == 1
    assert result["summary"]["maxRollbackMs"] == 3
    assert result["summary"]["openIncidents"] == 0
    assert result["summary"]["queueDropped"] == 2 and result["summary"]["writeErrors"] == 3
    incident = result["incidents"][0]
    assert incident["observedSpanMs"] == 100 and incident["lastRejectedUs"] == 1020000
    assert incident["recoveredUs"] == 1100000
    assert path.read_bytes() == original


def test_malformed_evidence_does_not_duplicate_preceding_counts(tmp_path):
    path = tmp_path / "quality/date=2026-12-01/x.ndjson"
    path.parent.mkdir(parents=True)
    row = dict(eventType="BOOK_UPDATE_REJECTED", incidentId="i", receivedTimeUs="100", regressionUs=1000)
    path.write_text(json.dumps(row) + "\ninvalid\n")
    reader = PaperQualityObserver(tmp_path)
    reader.refresh()
    reader.refresh()
    result = reader.query()
    assert result["meta"]["status"] == "error" and result["meta"]["errors"]
    assert result["summary"]["rejectedUpdates"] == 1


def test_account_evidence_is_additive_old_fills_stay_unknown(tmp_path):
    rows = ledger([-1, 2])
    fill = next(row for row in rows if row["type"] == "FILLED")
    fill["executionEvidence"] = {"status": "observed_anomaly", "flags": ["test"], "decisionUs": fill["atUs"] - 300000}
    no_fill = deepcopy(rows[-1])
    no_fill.update(type="NO_FILL", reason="深度不足", executionEvidence={"status": "observed_anomaly"})
    rows.append(no_fill)
    journal = tmp_path / "account.ndjson"
    write_rows(journal, rows)
    before = journal.read_bytes()
    analytics = PaperAnalyticsObserver(journal, "inventory")
    analytics.refresh()
    account = analytics.query(rows[0]["accountId"])
    result = PaperQualityObserver(tmp_path).query(account=account)
    assert account["metrics"]["pnl"] == 1
    assert result["counts"]["NO_FILL"] == 1 and result["counts"]["FILLED"] == 2
    assert {order["status"] for order in result["orders"]} == {"observed_anomaly", "undetermined"}
    assert result["diagnostics"][0]["reason"] == "深度不足"
    assert journal.read_bytes() == before


def test_audit_dates_directories_and_concurrency_are_bounded(tmp_path, monkeypatch):
    data, reports = tmp_path / "data", tmp_path / "reports"
    data.mkdir()
    observer = PaperQualityObserver(data, reports)
    with pytest.raises(ValueError):
        observer.start_audit("2026-01-01", "2026-12-01")
    with pytest.raises(ValueError):
        observer.start_audit("2026-12-01T10:00", "2026-12-02")
    running, finish = threading.Event(), threading.Event()
    def fake_audit(output, start, end, progress):
        running.set()
        assert finish.wait(3)
        assert output.parent == reports.resolve()
        return {"verificationValid": True}
    monkeypatch.setattr(observer, "_run_audit", fake_audit)
    try:
        result = observer.start_audit("2026-12-01", "2026-12-01")
        assert result["status"] == "running" and running.wait(1)
        with pytest.raises(RuntimeError):
            observer.start_audit("2026-12-01", "2026-12-01")
    finally:
        finish.set()
        observer.job_thread.join(timeout=3)
    assert observer.query()["audit"]["status"] == "completed"
    assert list(data.iterdir()) == []


def test_report_matches_exact_data_root_and_exact_order_time(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    reports = tmp_path / "reports"
    report = reports / "new"
    report.mkdir(parents=True)
    rows = ledger([-1])
    journal = data / "accounts.ndjson"
    write_rows(journal, rows)
    analytics = PaperAnalyticsObserver(journal, "inventory")
    analytics.refresh()
    key = rows[0]["accountId"]
    account = analytics.query(key)
    (report / "summary.json").write_text(json.dumps(dict(dataDir=str(data), verificationValid=False)))
    write_rows(report / "strategies.ndjson", [dict(strategyId=key, recordedFills=1)])
    write_rows(report / "execution_checks.ndjson", [dict(strategyId=key, marketId="m0", executionUs=2000000,
        status="已验证执行变化", coverageReasonDetails=[])])
    observer = PaperQualityObserver(data, reports)
    observer.refresh()
    result = observer.query(account=account)
    assert result["orders"][0]["status"] == "undetermined"
    assert result["orders"][0]["auditStatus"] == "无法判定"
    assert not result["historicalAudit"]["verificationValid"]
    other = PaperQualityObserver(tmp_path / "unrelated", reports)
    other.refresh()
    assert other.query()["reports"] == []


def test_historical_intersections_and_prior_session_loss_visible(tmp_path):
    data = tmp_path / "data"
    quality = data / "quality"
    quality.mkdir(parents=True)
    (quality / "status-old.json").write_text(json.dumps(dict(sessionId="old", dropped=2, evidenceComplete=False)))
    rows = ledger([-1])
    fill = next(row for row in rows if row["type"] == "FILLED")
    fill["executionEvidence"] = dict(status="clean", bookQuality=dict(sessionId="old"))
    journal = data / "accounts.ndjson"
    write_rows(journal, rows)
    analytics = PaperAnalyticsObserver(journal, "inventory")
    analytics.refresh()
    key = rows[0]["accountId"]
    reports = tmp_path / "reports"
    report = reports / "new"
    report.mkdir(parents=True)
    (report / "summary.json").write_text(json.dumps(dict(dataDir=str(data), verificationValid=True)))
    write_rows(report / "strategies.ndjson", [dict(strategyId=key, recordedFills=1)])
    write_rows(report / "decision_execution_intersections.ndjson", [dict(strategyId=key, marketId="m0",
        orderAuditId=1, intervalId=2, kind="FILLED", executionUs=2000000,
        divergenceStartUs=1900000, divergenceEndUs=1950000, closeReason="books_converged",
        conclusion="观察交集，不等同收益影响", decisionIntersects=True, executionIntersects=False)])
    # Repeating the same audit may assign different row IDs to the same evidence.
    repeated = reports / "repeated"
    repeated.mkdir()
    (repeated / "summary.json").write_text(json.dumps(dict(dataDir=str(data), verificationValid=True)))
    write_rows(repeated / "strategies.ndjson", [dict(strategyId=key, recordedFills=1)])
    write_rows(repeated / "decision_execution_intersections.ndjson", [dict(strategyId=key, marketId="m0",
        orderAuditId=99, intervalId=100, kind="FILLED", executionUs=2000000,
        divergenceStartUs=1900000, divergenceEndUs=1950000, closeReason="books_converged",
        conclusion="观察交集，不等同收益影响", decisionIntersects=True, executionIntersects=False)])
    observer = PaperQualityObserver(data, reports)
    observer.refresh()
    result = observer.query(account=analytics.query(key))
    assert result["historicalLoggingGaps"][0]["dropped"] == 2
    order = result["orders"][0]
    assert order["status"] == "observed_anomaly" and order["historicalLoggingGap"]["sessionId"] == "old"
    assert len(order["incidents"]) == 1
    assert order["incidents"][0]["decisionIntersects"] and not order["incidents"][0]["executionIntersects"]
    # Loss of anomaly evidence survives restart even without any intersection.
    observer.report_data.clear()
    observer.reports.clear()
    result = observer.query(account=analytics.query(key))
    assert result["orders"][0]["status"] == "undetermined"


def test_real_audit_subprocess_uses_separate_output_and_preserves_input(tmp_path):
    data = tmp_path / "data"
    path = data / "candidates/inventory-v1/accounts.ndjson"
    path.parent.mkdir(parents=True)
    write_rows(path, ledger([-1]))
    original = path.read_bytes()
    observer = PaperQualityObserver(data, tmp_path / "reports")
    observer.start_audit("1970-01-01", "1970-01-01")
    observer.job_thread.join(timeout=15)
    result = observer.query()
    assert result["audit"]["status"] == "completed", result["audit"]
    assert result["reports"][0]["summary"]["verificationValid"]
    assert path.read_bytes() == original


def test_quality_http_api_and_audit_request_boundary(tmp_path, monkeypatch):
    import urllib.error
    import urllib.request
    from arb_research.live.dashboard import DashboardServer
    data = tmp_path / "data"
    data.mkdir()
    journal = data / "accounts.ndjson"
    rows = ledger([-1])
    write_rows(journal, rows)
    server = DashboardServer(lambda: {"service": {"status": "stopped"}}, port=0,
        inventory_journal=journal, data_dir=data, audit_reports_dir=tmp_path / "reports")
    server.paper_analytics["inventory"].refresh()
    submitted = []
    def fake_job(start, end):
        submitted.append((start, end))
        return {"status": "running", "jobId": "test"}
    monkeypatch.setattr(server.paper_quality, "start_audit", fake_job)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    original = journal.read_bytes()
    try:
        server.start()
        base = f"http://127.0.0.1:{server.port}"
        with opener.open(base + "/data-quality.js", timeout=3) as response:
            assert response.status == 200
        with opener.open(base + "/api/paper-quality?source=inventory&accountId=" + rows[0]["accountId"], timeout=3) as response:
            result = json.load(response)
        assert result["orders"][0]["status"] == "undetermined"
        assert result["orders"][0]["pnl"] == "-1"
        def post(body, **headers):
            request = urllib.request.Request(base + "/api/book-audit", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", **headers})
            return opener.open(request, timeout=3)
        for headers in ({"Origin": "https://external.example"}, {"Host": "evil.example", "Origin": "http://evil.example"}):
            with pytest.raises(urllib.error.HTTPError) as error:
                post({"start": "2026-11-30", "end": "2026-11-30"}, **headers)
            assert error.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as error:
            post({"start": "2026-11-30", "end": "2026-11-30", "data_dir": "/"})
        assert error.value.code == 400
        with post({"start": "2026-11-30", "end": "2026-11-30"}, Origin=base) as response:
            assert response.status == 202 and json.load(response)["audit"]["jobId"] == "test"
        assert submitted == [("2026-11-30", "2026-11-30")]
        assert journal.read_bytes() == original
    finally:
        server.stop()
