"""Stopping an offline audit never stops collection or blesses partial output."""
import json
import subprocess
import sys
import threading

import pytest

from arb_research.live.paper_quality import PaperQualityObserver


def observer(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    return PaperQualityObserver(data, tmp_path / "reports")


def test_cancel_before_process_registration_is_idempotent_and_can_restart(tmp_path, monkeypatch):
    reader = observer(tmp_path)
    entered, finish = threading.Event(), threading.Event()
    def fake_run(output, start, end, progress):
        entered.set()
        assert finish.wait(3)
        progress("late progress must not erase the stopping message")
        return {"verificationValid": True}
    monkeypatch.setattr(reader, "_run_audit", fake_run)
    first = reader.start_audit("2026-12-01", "2026-12-01")
    assert entered.wait(1)
    with pytest.raises(RuntimeError, match="任务已变化"):
        reader.cancel_audit("old-job")
    stopped = reader.cancel_audit(first["jobId"])
    repeated = reader.cancel_audit(first["jobId"])
    assert stopped["status"] == repeated["status"] == "cancelling"
    assert stopped["cancelRequestedAtUs"] == repeated["cancelRequestedAtUs"]
    assert "late progress" not in repeated["message"]
    assert not reader.stop_event.is_set()
    with pytest.raises(RuntimeError, match="停止中"):
        reader.start_audit("2026-12-02", "2026-12-02")
    finish.set()
    reader.job_thread.join(timeout=3)
    job = reader.query()["audit"]
    assert job["status"] == "cancelled" and job["partialReport"]
    assert not job["verificationValid"] and not job["reportUsable"]
    assert reader.cancel_audit()["status"] == "cancelled"
    monkeypatch.setattr(reader, "_run_audit", lambda *args: {"verificationValid": True})
    second = reader.start_audit("2026-12-02", "2026-12-02")
    reader.job_thread.join(timeout=3)
    assert second["jobId"] != first["jobId"]
    assert reader.query()["audit"]["status"] == "completed"
    assert list(reader.data_dir.iterdir()) == []


@pytest.mark.parametrize("service_stop", [False, True])
def test_cancel_reaps_real_owned_subprocess_and_keeps_source_unchanged(tmp_path, monkeypatch, service_stop):
    reader = observer(tmp_path)
    original = reader.data_dir / "original.ndjson"
    original.write_bytes(b'{"old":"unchanged"}\n')
    entered, processes = threading.Event(), []
    real_popen = subprocess.Popen
    def sleeping_process(command, **options):
        process = real_popen([sys.executable, "-u", "-c",
            "import time; print('started', flush=True); time.sleep(60)"], **options)
        processes.append(process)
        entered.set()
        return process
    monkeypatch.setattr("arb_research.live.paper_quality.subprocess.Popen", sleeping_process)
    job = reader.start_audit("2026-12-01", "2026-12-01")
    assert entered.wait(3)
    reader.stop() if service_stop else reader.cancel_audit(job["jobId"])
    reader.job_thread.join(timeout=8)
    assert not reader.job_thread.is_alive()
    assert processes[0].poll() is not None
    assert reader.audit_process is None
    assert reader.query()["audit"]["status"] == "cancelled"
    assert reader.stop_event.is_set() is service_stop
    assert original.read_bytes() == b'{"old":"unchanged"}\n'


def test_cancelled_summary_is_unusable_even_after_reader_restart(tmp_path, monkeypatch):
    reader = observer(tmp_path)
    entered, finish = threading.Event(), threading.Event()
    def fake_run(output, start, end, progress):
        output.mkdir(parents=True)
        (output / "summary.json").write_text(json.dumps({
            "dataDir": str(reader.data_dir), "verificationValid": True}))
        entered.set()
        assert finish.wait(3)
        return {"verificationValid": True}
    monkeypatch.setattr(reader, "_run_audit", fake_run)
    reader.start_audit("2026-12-01", "2026-12-01")
    assert entered.wait(1)
    reader.refresh()
    assert reader.query()["reports"] == []  # summary alone is not completion
    reader.cancel_audit()
    finish.set()
    reader.job_thread.join(timeout=3)
    restarted = PaperQualityObserver(reader.data_dir, reader.reports_dir)
    restarted.refresh()
    report = restarted.query()["reports"][0]
    assert report["status"] == "cancelled"
    assert report["summary"]["partialReport"]
    assert not report["summary"]["verificationValid"]


def test_failed_validation_and_shutdown_are_distinct_from_completed(tmp_path, monkeypatch):
    reader = observer(tmp_path)
    monkeypatch.setattr(reader, "_run_audit", lambda *args: {"verificationValid": False})
    reader.start_audit("2026-12-01", "2026-12-01")
    reader.job_thread.join(timeout=3)
    assert reader.query()["audit"]["status"] == "failed"
    assert not reader.query()["audit"]["reportUsable"]
    reader.stop()
    with pytest.raises(RuntimeError, match="服务正在停止"):
        reader.start_audit("2026-12-01", "2026-12-01")


def test_cancel_http_checks_local_origin_body_and_stale_identity(tmp_path, monkeypatch):
    import urllib.error
    import urllib.request
    from arb_research.live.dashboard import DashboardServer
    server = DashboardServer(lambda: {}, port=0)
    calls = []
    def cancel(job_id=None):
        if job_id == "old":
            raise RuntimeError("校对任务已变化")
        calls.append(job_id)
        return {"status": "cancelling" if job_id else "cancelled", "jobId": "current"}
    monkeypatch.setattr(server.paper_quality, "cancel_audit", cancel)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        server.start()
        base = f"http://127.0.0.1:{server.port}"
        def post(body, **headers):
            request = urllib.request.Request(base + "/api/book-audit/cancel",
                data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})
            return opener.open(request, timeout=3)
        for headers in ({"Host": "evil.invalid"}, {"Origin": "https://evil.invalid"}):
            with pytest.raises(urllib.error.HTTPError) as error:
                post({"jobId": "current"}, **headers)
            assert error.value.code == 403
        for body in ({"path": "/"}, {"jobId": 5}, {"jobId": ""}, []):
            with pytest.raises(urllib.error.HTTPError) as error:
                post(body)
            assert error.value.code == 400
        with pytest.raises(urllib.error.HTTPError) as error:
            post({"jobId": "old"})
        assert error.value.code == 409
        with post({"jobId": "current"}, Origin=base) as response:
            assert response.status == 202 and json.load(response)["audit"]["status"] == "cancelling"
        with post({}, Origin=base) as response:
            assert response.status == 200 and json.load(response)["audit"]["status"] == "cancelled"
        assert calls == ["current", None]
    finally:
        # A monkeypatch used by requests must not intercept service cleanup.
        monkeypatch.undo()
        server.stop()
