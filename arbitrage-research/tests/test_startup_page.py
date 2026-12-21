"""The progress page must hand off its actual socket to the real dashboard."""
import json
import os
from pathlib import Path
import urllib.error
import urllib.request

import pytest

from arb_research.live.dashboard import DashboardServer
from arb_research.live.startup import StartupDashboard, report_startup


def get(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=3) as response:
        return response.read()


def test_progress_is_not_ready_and_same_port_becomes_dashboard(tmp_path, monkeypatch):
    ready, starting = tmp_path / 'ready.port', tmp_path / 'starting.port'
    monkeypatch.setenv('ARB_WEB_READY_FILE', str(ready))
    monkeypatch.setenv('ARB_WEB_STARTING_FILE', str(starting))
    startup = StartupDashboard('127.0.0.1', 0)
    url = f'http://127.0.0.1:{startup.port}'
    dashboard = None
    try:
        assert starting.read_text() == str(startup.port)
        assert not ready.exists()
        assert '正在恢复纸上交易' in get(url).decode()
        with startup.reporting():
            report_startup('读取中文账本', readBytes=1024, totalBytes=4096)
        assert json.loads(get(url + '/api/startup'))['stage'] == '读取中文账本'
        with pytest.raises(urllib.error.HTTPError) as error:
            get(url + '/api/state')
        assert error.value.code == 503
        dashboard = DashboardServer(lambda: dict(service=dict(status='starting', lastMessageAtUs=None, lastError=None)),
                                    port=startup.port, data_dir=tmp_path / 'paper')
        dashboard.start(startup=startup)
        assert dashboard.port == startup.port
        assert ready.read_text() == str(startup.port)
        assert b'monitor.js' in get(url)
        assert json.loads(get(url + '/api/state'))['service']['status'] == 'starting'
        assert json.loads(get(url + '/api/startup'))['ready'] is True
    finally:
        if dashboard:
            dashboard.stop()
        startup.stop()
    assert not startup.thread.is_alive()


def test_progress_falls_back_when_preferred_port_is_occupied():
    first = StartupDashboard('127.0.0.1', 0)
    second = None
    try:
        second = StartupDashboard('127.0.0.1', first.port)
        assert second.port != first.port
        assert b'<html' in get(f'http://127.0.0.1:{first.port}').lower()
    finally:
        first.stop()
        if second:
            second.stop()


def test_early_page_serves_all_scripts_and_traffic_recovers_without_reload(tmp_path):
    import re
    from arb_research.live.traffic import DownloadMeter

    meter = DownloadMeter()
    startup = StartupDashboard('127.0.0.1', 0, data_dir=tmp_path)
    url = f'http://127.0.0.1:{startup.port}'
    dashboard = None
    try:
        page = get(url).decode()
        assets = set(re.findall(r'(?:src|href)="(/[^" ]+\.(?:js|css))"', page))
        assert {'/traffic.js', '/paper-entries.js', '/execution-diagnostics.js', '/state-poller.js'} <= assets
        early = {name: get(url + name) for name in assets}
        assert all(early.values()) and b'/api/traffic' in early['/traffic.js']
        assert 'Ctrl + F5' in page
        restoring = json.loads(get(url + '/api/traffic'))
        assert restoring['restoring'] and not restoring['rows']
        with pytest.raises(urllib.error.HTTPError) as err:
            get(url + '/vendor/../monitor.js')
        assert err.value.code == 503
        meter.add('BINANCE', 123456)
        dashboard = DashboardServer(lambda: {}, port=startup.port, data_dir=tmp_path,
                                    health_provider=lambda: {'traffic': meter.snapshot()})
        dashboard.start(startup=startup)
        assert early == {name: get(url + name) for name in assets}
        first = json.loads(get(url + '/api/traffic'))
        assert first['rows'][0]['total'] == 123456 and not first.get('restoring')
        meter.add('BINANCE', 555)
        assert json.loads(get(url + '/api/traffic'))['rows'][0]['total'] == 124011
    finally:
        if dashboard:
            dashboard.stop()
        startup.stop()
