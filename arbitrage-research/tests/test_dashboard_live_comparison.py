"""Local-only reconciliation endpoints never expose trading operations."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from arb_research.live import dashboard


class ComparisonStub:
    def __init__(self, data_dir, journals):
        self.started = self.stopped = False
        self.path = None
        self.calls = []

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def query(self, **filters):
        self.calls.append(filters)
        return {"meta": {"status": "linked" if self.path else "unlinked", "readOnly": True},
                "rows": [], "filters": filters}

    def link(self, path):
        if not path:
            raise ValueError("请选择本机实盘数据目录")
        self.path = path
        return self.query()

    def unlink(self):
        self.path = None
        return self.query()

    def export(self, **filters):
        self.calls.append(('export', filters))
        return {'schemaVersion': 1, 'records': []}, 'paper-live-comparison-test.json'


@pytest.fixture
def comparison_api(monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard, "LiveComparisonObserver", ComparisonStub)
    server = dashboard.DashboardServer(lambda: {}, port=0, data_dir=tmp_path)
    server.start()
    base = f"http://127.0.0.1:{server.port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path="", body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(base + "/api/live-comparison" + path, data=data, headers=request_headers)
        try:
            with opener.open(req, timeout=3) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    yield server, request, base
    server.stop()
    assert server.live_comparison.stopped


def test_link_filters_unlink_keep_the_selected_source_local(comparison_api):
    server, request, _ = comparison_api
    assert server.live_comparison.started
    assert request()[1]["meta"]["status"] == "unlinked"
    assert request("/link", {"path": "D:\\交易数据\\v2"})[1]["meta"]["status"] == "linked"
    code, payload = request("?instanceId=selected&from=2026-12-01&to=2026-12-07&status=paired&page=2&pageSize=50")
    assert code == 200 and payload["meta"]["readOnly"]
    assert payload["filters"] == dict(instance_id="selected", date_from="2026-12-01",
                                     date_to="2026-12-07", status="paired", page=2, page_size=50)
    assert request("/unlink", {})[1]["meta"]["status"] == "unlinked"


@pytest.mark.parametrize("path,body", [
    ("?path=/private/another.sqlite3", None), ("?page=1&page=2", None),
    ("?page=invalid", None), ("/link", {}), ("/link", {"path": 123}),
    ("/link", {"path": "x", "trade": True}), ("/unlink", {"path": "x"}),
    ("/unlink", []),
])
def test_comparison_rejects_unknown_or_ambiguous_input(comparison_api, path, body):
    server, request, _ = comparison_api
    assert request(path, body)[0] == 400
    assert server.live_comparison.path is None


@pytest.mark.parametrize("path,body", [("", None), ("/link", {"path": "D:\\data"}), ("/unlink", {})])
@pytest.mark.parametrize("headers", [
    {"Origin": "https://unrelated.example"}, {"Host": "unrelated.example"}, {"Host": "[invalid"},
])
def test_comparison_queries_and_changes_require_local_same_origin(comparison_api, path, body, headers):
    server, request, _ = comparison_api
    assert request(path, body, headers)[0] == 403
    assert server.live_comparison.path is None


def test_comparison_connection_requires_json(comparison_api):
    _, request, _ = comparison_api
    code, payload = request("/link", {"path": "D:\\data"}, {"Content-Type": "text/plain"})
    assert code == 400 and "实盘对照请求必须为JSON" in payload["error"]


def test_comparison_export_is_local_attachment_and_passes_filter_scope(comparison_api):
    server, request, base = comparison_api
    code, payload = request('/export', {'instanceId': 'selected', 'from': '2026-12-22', 'to': '2026-12-22',
                                       'status': 'paper_only', 'ids': ['row-1']})
    assert code == 200 and payload['schemaVersion'] == 1
    assert server.live_comparison.calls[-1] == ('export', {'instance_id': 'selected', 'date_from': '2026-12-22',
        'date_to': '2026-12-22', 'status': 'paper_only', 'ids': ['row-1']})
