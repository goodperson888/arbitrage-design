"""All traffic tests are in-memory or loopback. Never contact an exchange."""
import asyncio
import gzip
import json
import os
import time
from types import SimpleNamespace
from urllib.request import build_opener, ProxyHandler

import websockets

from arb_research.live import cross_market_validation as cross, traffic
from arb_research.live.dashboard import DashboardServer
from arb_research.live.strategy_monitor import LiveMarket


def test_download_meter_uses_wire_lengths_and_expires_idle_seconds(monkeypatch):
    now = [400.0]
    monkeypatch.setattr(traffic, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    meter = traffic.DownloadMeter()
    meter.http('GAMMA', SimpleNamespace(raw=SimpleNamespace(tell=lambda: 756)))
    meter.http('EXECUTION', SimpleNamespace(num_bytes_downloaded=433, content=b'x' * 10000))
    for _ in range(90):
        now[0] += 1
        meter.add('BINANCE', 10)
    report = meter.snapshot()
    assert report['recent'] == {'BINANCE': 600}
    assert report['total'] == {'BINANCE': 900, 'EXECUTION': 433, 'GAMMA': 756}
    assert len(meter.seconds) == 60
    now[0] += 60
    assert meter.snapshot()['recent'] == {}


def test_real_local_ws_counts_compressed_download_without_changing_messages():
    async def run():
        original = 'BTC market tick ' * 5000
        async def handler(socket):
            await socket.send(original)

        meter = traffic.DownloadMeter()
        async with websockets.serve(handler, '127.0.0.1', 0) as server:
            port = server.sockets[0].getsockname()[1]
            for source, compression in [('compressed', 'deflate'), ('plain', None)]:
                async with websockets.connect(f'ws://127.0.0.1:{port}', proxy=None, compression=compression,
                                              create_connection=meter.websocket(source)) as client:
                    assert await client.recv() == original
        sizes = meter.snapshot()['total']
        assert 0 < sizes['compressed'] < len(original) / 10
        assert sizes['plain'] >= len(original)
    asyncio.run(run())


def service(tmp_path, period, strikes=12):
    return cross.CrossMarketValidationService(cross.CrossMarketValidationConfig(
        tmp_path / str(period), market_duration_minutes=period, option_strikes_each_side=strikes,
        memory_window_seconds=period * 120))


def test_pair_fans_out_once_preserving_each_market_and_receipt_time(tmp_path):
    async def run():
        a, b = service(tmp_path, 5), service(tmp_path, 15)
        at = 1_790_000_000_000_000
        try:
            for s in (a, b):
                s.active_market = LiveMarket(f'm{s.config.market_duration_minutes}', 'C', at-1, at+100, {}, 'BTC')
            collectors = cross.validation_collectors([a, b])
            assert len(collectors) == 5
            assert a.shared_traffic is b.shared_traffic
            spot = collectors[0][0]
            event = dict(kind='trade', sourceTimeUs=str(at-10), price='123', quantity='3')
            await spot.on_status('BINANCE', 'live', None)
            await spot.on_update('BINANCE', event, {}, at)
            a.request_stop()
            await spot.on_update('BINANCE', event, {}, at+1_000_000)
            assert a.counters['updates']['BINANCE'] == 1 and b.counters['updates']['BINANCE'] == 2
            assert a.statuses['BINANCE']['status'] == b.statuses['BINANCE']['status'] == 'live'
            assert a.state is not b.state and a.store is not b.store
        finally:
            a.close()
            b.close()
        for period in (5, 15):
            log = next((tmp_path / str(period) / 'lead_lag').rglob('*.gz'))
            with gzip.open(log) as stream:
                row = json.loads(stream.readline())
            assert (row['marketId'], row['sourceTimeUs'], row['receivedTimeUs']) == (f'm{period}', str(at-10), str(at))
    asyncio.run(run())


def test_only_identical_subscriptions_are_shared(tmp_path):
    a, b = service(tmp_path, 5), service(tmp_path, 15, strikes=6)
    try:
        grouped = cross.validation_collectors([a, b])
        assert len(grouped) == 6
        assert sorted(c.option_strikes_each_side for c, _ in grouped if c.venue == 'DERIBIT') == [6, 12]
        assert len([c for c, targets in grouped if len(targets) == 2]) == 4
    finally:
        a.close()
        b.close()


def test_gamma_rechecks_on_expiry_rollover_and_miss(tmp_path, monkeypatch):
    async def run():
        s = service(tmp_path, 5)
        start = 1_790_000_000_000_000
        now = [start]
        calls = []
        async def discover():
            calls.append(now[0])
            if len(calls) == 6:
                return None
            return LiveMarket('BTC', 'c', start, start + 300_000_000, {}, 'current')
        monkeypatch.setattr(cross, 'now_us', lambda: now[0])
        monkeypatch.setattr(s, '_discover_current_market', discover)
        try:
            for second in range(0, 300, 2):
                now[0] = start + second * 1_000_000
                s.active_market = await s._market_for_observation()
                assert s.active_market is not None
            assert len(calls) == 5
            now[0] = start + 300_000_000
            assert await s._market_for_observation() is None
            await s._market_for_observation()
            assert len(calls) == 7
        finally:
            s.close()
    asyncio.run(run())


def test_traffic_endpoint_deduplicates_and_omits_stale_or_stopped_workers(tmp_path):
    def data(source, size):
        m = traffic.DownloadMeter()
        m.add(source, size)
        return m.snapshot()
    shared = data('BINANCE', 155)
    paths = []
    for folder in ('cross_market_validation', 'cross_market_validation_15m', 'gate_monitor'):
        p = tmp_path / folder / 'state/latest.json'
        paths.append(p)
        p.parent.mkdir(parents=True)
        usage = data('GATE', 44) if folder == 'gate_monitor' else dict(data('GAMMA', 32), shared=shared)
        p.write_text(json.dumps(dict(service=dict(status='live'), traffic=usage, config={'proxy': 'hidden'})))
    paper = data('POLYMARKET_CLOB', 855)
    server = DashboardServer(lambda: 1/0, port=0, data_dir=tmp_path / 'live_monitor', data_root=tmp_path,
                             health_provider=lambda: {'traffic': paper})
    server.start()
    try:
        client = build_opener(ProxyHandler({}))
        with client.open(f'http://127.0.0.1:{server.port}/api/traffic', timeout=3) as reply:
            raw = reply.read()
        assert b'hidden' not in raw
        report = json.loads(raw)
        assert report['shared'] and len(report['workers']) == 3
        assert [x['total'] for x in report['rows']] == [855, 155, 44, 32, 32]
        # Starting just one period again gives it independent connections.
        paths[1].write_text(json.dumps(dict(service=dict(status='live'), traffic=data('BINANCE', 32))))
        restarted = traffic.traffic_report(paper, tmp_path)
        assert not restarted['shared']
        assert [r['scope'] for r in restarted['rows'] if r['source'] == 'BINANCE'] == ['5m', '15m']
        os.utime(paths[0], (time.time()-30,) * 2)
        paths[1].write_text('{')
        paths[2].write_text(json.dumps(dict(service=dict(status='stopped'), traffic=usage)))
        report = traffic.traffic_report(paper, tmp_path)
        assert report['workers'] == [] and [r['scope'] for r in report['rows']] == ['paper']
    finally:
        server.stop()


def test_local_storage_error_isolated_and_parser_error_still_reaches_collector(tmp_path, monkeypatch):
    import pytest

    async def run():
        a, b = service(tmp_path, 5), service(tmp_path, 15)
        at = 1_790_000_000_000_000
        try:
            spot = cross.validation_collectors([a, b])[0][0]
            def failed_write(*args):
                raise OSError('disk full')
            monkeypatch.setattr(a.store, 'append', failed_write)
            await spot.on_update('BINANCE', dict(kind='trade', sourceTimeUs=str(at)), {}, at)
            assert a.stop_event.is_set() and not b.stop_event.is_set()
            assert b.counters['updates']['BINANCE'] == 1
            with pytest.raises(ValueError):
                await spot.on_update('BINANCE', dict(kind='trade', sourceTimeUs='bad'), {}, at)
            assert not b.stop_event.is_set()
        finally:
            a.close()
            b.close()
    asyncio.run(run())
