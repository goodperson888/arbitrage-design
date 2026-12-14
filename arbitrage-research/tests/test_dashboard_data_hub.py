"""Exercise the local API against a temporary ledger, with no upstream services."""
from __future__ import annotations

import json
import io
import asyncio
from contextlib import asynccontextmanager
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import time
import urllib.error
import urllib.request
import zipfile

import pytest

from arb_research.live.dashboard import DashboardServer
from arb_research.live.data_hub.common import canonical


@pytest.mark.parametrize("custom_root", [False, True])
def test_monitor_entrypoint_passes_data_root_to_dashboard_only(tmp_path, monkeypatch, custom_root):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("data_hub_paper_entrypoint",
        root / "scripts/monitor/run_research_paper_monitor.py")
    entrypoint = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entrypoint)
    captured = {}

    class OfflineMonitor:
        paper_batches = None

        def __init__(self, config, *, runtime=None):
            captured["config"] = config
            captured["runtime"] = runtime

        def get_state(self):
            return {}

        def get_health(self):
            return {"runtime": captured["runtime"].snapshot()}

        def get_execution_health(self):
            return {"status": "disabled"}

        def request_stop(self):
            pass

        async def run(self, duration):
            captured["ran"] = True

    class OfflineDashboard:
        port = 0

        def __init__(self, *args, **kwargs):
            captured["dashboard"] = kwargs

        def start(self, startup=None):
            pass

        def stop(self):
            captured["stopped"] = True

    @asynccontextmanager
    async def offline_control(*args):
        yield

    monkeypatch.setattr(entrypoint, "ResearchPaperMonitor", OfflineMonitor)
    monkeypatch.setattr(entrypoint, "DashboardServer", OfflineDashboard)
    monkeypatch.setattr(entrypoint, "shutdown_control", offline_control)
    shared = tmp_path / "ArbData" if custom_root else None
    paper = tmp_path / "separate-paper-directory"
    args = SimpleNamespace(config=root / "configs/research/live_paper_monitor_v1.json",
        data_dir=paper, data_root=shared, paper_quantity=None, proxy=None,
        host="127.0.0.1", port=0, audit_reports_dir=tmp_path / "audit", duration_hours=None)
    asyncio.run(entrypoint.run(args))
    assert captured["config"].data_dir == paper
    assert captured["dashboard"]["data_dir"] == paper
    assert captured["dashboard"]["data_root"] == (shared or root / "data")
    assert captured["dashboard"]["execution_health_provider"]()["status"] == "disabled"
    assert captured["ran"] and captured["stopped"]


@pytest.fixture
def api(tmp_path):
    paper = tmp_path / "ArbData/live_monitor"
    log = paper / "candidates/inventory-v1/accounts.ndjson"
    log.parent.mkdir(parents=True)
    log.write_bytes(canonical(dict(type="SETTLED", atUs="1796054400000000", fingerprint="a", marketId="one",
                                   account=dict(id="a:fixed", rule="A5", sizing="fixed", pnl="0.999"))) + b"\n")
    original = log.read_bytes()
    server = DashboardServer(lambda: {}, port=0, data_dir=paper, data_root=paper.parent)
    server.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{server.port}"

    def request(path="", body=None, headers=None, raw=None):
        data = raw if raw is not None else canonical(body) if body is not None else None
        req = urllib.request.Request(base + "/api/data-hub" + path, data=data,
            headers={"Content-Type": "application/octet-stream" if raw is not None else "application/json", **(headers or {})})
        try:
            with opener.open(req, timeout=5) as response:
                payload = response.read()
                return response.status, json.loads(payload) if response.headers.get_content_type() == "application/json" else payload
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def done():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = request()[1]
            if state["job"]["status"] not in {"running", "cancelling"}:
                assert state["job"]["status"] == "completed", state["job"]
                return state["job"]["result"]
            time.sleep(.01)
        pytest.fail("job did not finish")

    yield server, request, done, opener, base
    server.stop()
    assert log.read_bytes() == original


def test_http_export_download_upload_preview_import_undo(api):
    server, request, done, opener, base = api
    assert request()[1]["available"]
    assert request("/source", {"label": "采集机A"})[1]["label"] == "采集机A"
    assert request("/export", {"periods": [5, 15]})[0] == 202
    package = done()
    code, content = request("/download?id=" + package["packageId"])
    assert code == 200 and content[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        entry = next(entry for entry in manifest["entries"] if entry["category"] == "context")
        context = json.loads(archive.read(f"objects/{entry['sha256']}.ndjson"))["value"]
        assert len(context["inventoryDefinitions"]["registry"]["strategies"]) == 81
        assert len(context["legacyDefinitions"]) == 2
        assert "scope" in context
    assert request("/upload", raw=content)[0] == 202
    preview = done()
    assert preview["canImport"] and preview["newRecords"] >= 1
    assert request("/import", {"previewId": preview["previewId"]})[0] == 202
    result = done()
    assert result["newRecords"] >= 1
    records = request("/records?search=A5&sizing=fixed&page=1&pageSize=30")[1]
    assert records["accounts"][0]["pnl"] == "0.999"
    assert not list((server.data_hub.directory / "uploads").glob("*.zip"))
    source_id = records["accounts"][0]["sourceId"]
    assert request("/materialize", {"sourceId": source_id})[0] == 202
    view = done()
    assert (Path(view["path"]) / "COLLECTION.json").is_file()
    assert request("/undo", {"packageId": package["packageId"]})[0] == 200
    assert not request("/records")[1]["accounts"]
    for path in ("/", "/data-hub.js", "/data-hub.css"):
        with opener.open(base + path) as response:
            assert response.status == 200


@pytest.mark.parametrize("path,body", [
    ("?path=/private", None), ("/records?source=a&source=b", None), ("/records?page=bad", None),
    ("/records?pageSize=5000", None), ("/download?id=../../private", None), ("/source", {"label": ""}),
    ("/export", {"path": "/private"}), ("/export", {"periods": [True]}),
    ("/import", {"previewId": "../other"}), ("/materialize", {"sourceId": "../other"}),
    ("/cancel", {"jobId": "wrong"}), ("/undo", {"packageId": "wrong"}), ("/discard", []),
])
def test_api_rejects_ambiguous_or_arbitrary_paths(api, path, body):
    assert api[1](path, body)[0] == 400


@pytest.mark.parametrize("path,body", [("", None), ("/records", None), ("/export", {}), ("/source", {"label": "x"})])
@pytest.mark.parametrize("headers", [{"Origin": "https://unrelated.example"}, {"Host": "unrelated.example"}])
def test_data_hub_requires_local_same_origin(api, path, body, headers):
    assert api[1](path, body, headers)[0] == 403


def test_invalid_upload_is_checked_in_background_and_cannot_import(api):
    server, request, _, _, _ = api
    assert request("/upload", raw=b"not a zip")[0] == 202
    server.data_hub._thread.join(timeout=3)
    job = request()[1]["job"]
    assert job["status"] == "failed" and "ZIP" in job["error"]
    assert request("/import", {"previewId": job["id"]})[0] == 400
    assert request("/records")[1]["summary"]["records"] == 0
