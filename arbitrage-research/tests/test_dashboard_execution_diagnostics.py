import json
import urllib.error
import urllib.request

from arb_research.execution_telemetry import ExecutionTelemetry
from arb_research.live.dashboard import DashboardServer


def test_diagnostic_api_is_local_account_scoped_paginated_and_never_opens_arbitrary_paths(tmp_path):
    at = 1_800_000_122_000_000
    observer = ExecutionTelemetry(tmp_path/'execution_diagnostics')
    for i in range(23):
        observer.record(dict(kind='no_fill', source='inventory', mode='paper', accountId='a',
            strategyId='test', marketId=f'm-{i}', side='UP', firstUs=at+i, endUs=at+100_000_000,
            atUs=at+i, decisionUs=at+i))
    observer.close()
    server = DashboardServer(lambda: {}, port=0, data_dir=tmp_path)
    server.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f'http://127.0.0.1:{server.port}/api/execution-diagnostics'

    def request(query, headers=None):
        req = urllib.request.Request(base+query, headers=headers or {})
        try:
            with opener.open(req, timeout=4) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    try:
        status, data = request('?source=inventory&account=a&page=2')
        assert status == 200 and data['total'] == 23 and len(data['items']) == 3
        assert data['page'] == data['totalPages'] == 2
        assert request('?source=inventory&account=other')[1]['total'] == 0
        for invalid in ('?path=/private/another.sqlite3&account=a', '?account=a&account=b',
                        '?account=a&page=invalid', '?account=a&page=0', '?source=inventory',
                        '?account=a&pageSize=100', '?account=a&target=invalid'):
            assert request(invalid)[0] == 400
        assert request('?account=a', {'Origin': 'https://other.example'})[0] == 403
        assert request('?account=a', {'Host': 'other.example'})[0] == 403
        assert request('?target=live&source=v2&account=missing')[1]['status'] == 'not_started'
        base = f'http://127.0.0.1:{server.port}/api/paper-entries'
        status, data = request('?source=inventory&account=a&date=2027-01-15&status=all&page=2')
        assert status == 200 and data['total'] == 23 and len(data['items']) == 3
        assert request('?source=inventory&account=a&target=live')[0] == 400
        assert request('?source=inventory&account=a&account=b')[0] == 400
        assert request('?source=inventory&account=a', {'Origin': 'https://other.example'})[0] == 403
    finally:
        server.stop()
