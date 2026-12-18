"""Offline replay of a lagging stream, public snapshot checks and restart evidence."""
import asyncio
from copy import deepcopy
from datetime import datetime
from email.utils import formatdate
import json
from decimal import Decimal as D
import random

import httpx
import pytest

from arb_research.live import strategy_monitor as monitor_module
from arb_research.live.candidates.execution_metadata import ExecutionMetadata
from arb_research.live.candidates.inventory import InventoryEngine
from arb_research.live.entry_records import BEIJING, _finish, query_entries
from arb_research.live.entry_stages import book_block, merge_stage, summarize
from arb_research.live.execution_diagnostics import PaperExecutionDiagnostics
from arb_research.live.paper_book_health import StreamDelay, verify_book
from arb_research.live.strategy_monitor import LiveMonitorConfig, ResearchPaperMonitor
from .test_book_timestamp_guard import market as live_market, snapshot
from .test_retry_paper import inputs, market, spec, NOW, START, SECOND


def context(**kwargs):
    return {**dict(market=market()['marketId'], connection='original', synced=True, uncertaintyUs=30_000,
                  atUs=NOW, monoUs=100_000, watermark=NOW-8_000_000, sequence=42, sourceUs=NOW-8_000_000,
                  ask='.36'), **kwargs}


def raw_book(token='u'):
    return dict(asset_id=token, market='c', timestamp=str(NOW//1000), hash='ad'*20, tick_size='.01',
                min_order_size='5', asks=[dict(price='.40', size='2')], bids=[dict(price='.39', size='1')])


def proof(raw=None, headers=None, **after):
    return verify_book(raw or raw_book(), {'date':formatdate(NOW/SECOND, usegmt=True), **(headers or {})},
                       market=market(), side='UP', before=context(), after=context(**after))


@pytest.mark.parametrize('bad', [dict(synced=False), dict(connection='next'), dict(market='next'),
    dict(monoUs=1_200_000), dict(atUs=NOW+100_000), dict(watermark=NOW+1), dict(watermark=NOW, sequence=43)])
def test_proof_rejects_inflight_switch_regression_and_clock(bad):
    with pytest.raises(ValueError):
        proof(**bad)


@pytest.mark.parametrize('headers', [{'Age':'1'}, {'cf-cache-status':'HIT'}, {'x-cache':'STALE'},
    {'date':'not a date'}, {'date':formatdate((NOW-3*SECOND)/SECOND, usegmt=True)}])
def test_http_cache_or_date_cannot_prove_freshness(headers):
    with pytest.raises(ValueError):
        proof(headers=headers)


@pytest.mark.parametrize('fields', [dict(hash=''), dict(asset_id='d'), dict(market='other'), dict(bids=None),
    dict(timestamp=str(NOW//1000-2001)), dict(timestamp=str(NOW//1000+31)), dict(min_order_size='0'),
    dict(bids=[dict(price='.39', size='0')]), dict(asks=[dict(price='.408', size='2')]),
    dict(asks=[dict(price='.4', size='1'), dict(price='.40', size='2')]), dict(tick_size='0'),
    dict(bids=[dict(price='.41', size='10')])])
def test_fresh_http_date_never_overrides_bad_version_or_levels(fields):
    with pytest.raises(ValueError):
        proof(dict(raw_book(), **fields))


def test_metadata_reuses_exactly_two_book_reads_and_cannot_mutate_ws(tmp_path):
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    calls = []
    def respond(request):
        calls.append(request.url.path)
        if request.url.path == '/book':
            assert request.headers['cache-control'] == 'no-cache'
            raw = raw_book(request.url.params['token_id'])
        else:
            raw = dict(fd=dict(r='.07', e=1), mts='.01')
        return httpx.Response(200, json=raw, headers={'Date':formatdate(NOW/SECOND, usegmt=True)})
    async def run():
        meta = ExecutionMetadata(book_context=lambda token:context(), book_observer=monitor._verify_book)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await meta.refresh(client, market(), lambda:NOW)
        assert meta.snapshot(market(),NOW)['status'] == 'ready' and not meta.check_errors
    try:
        monitor._process_ws_event(live_market(), {}, snapshot(NOW//1000-8000), NOW)
        before = deepcopy((monitor.books, monitor.book_source_us, monitor.book_updated_us))
        asyncio.run(run())
        assert calls.count('/book') == 2 and len(calls) == 3
        assert monitor.rest_checks['UP']['sourceUs'] == NOW
        assert monitor.rest_checks['UP']['wsSourceUs'] == NOW-8*SECOND
        assert before == (monitor.books, monitor.book_source_us, monitor.book_updated_us)
    finally:
        monitor.close()


def test_delayed_advancing_stream_needs_continuity_clock_and_cooldown():
    lag = StreamDelay()
    def observations(t, synced=True):
        at = NOW+t*SECOND
        return lag.observe('u', at-4*SECOND, at, t, synced)
    assert not any(observations(t, False) for t in range(10))
    assert not any(lag.observe('u', NOW, NOW+t*SECOND, t, True) for t in range(10,25))
    assert not any(observations(t) for t in (31,32,33,37,38,39,40,41,42,43))
    assert observations(44) and lag.count == 1
    assert not any(observations(t) for t in range(45,134))
    assert not lag.windows


def test_cached_deltas_match_full_rebuild_with_deletions_and_price_aliases(tmp_path):
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    rng = random.Random(31)
    try:
        monitor._process_ws_event(live_market(), {}, snapshot(1000), 1000000)
        for i in range(300):
            changes = [dict(asset_id='u', price=rng.choice(['.39','0.39','.42','.21','.50']),
                         size=str(rng.randrange(4)), side=rng.choice(['BUY', 'SELL'])) for _ in range(3)]
            monitor._process_ws_event(live_market(), {}, dict(event_type='price_change', timestamp=1001+i//3,
                                      price_changes=changes), 1_001_000+i*1000)
            for side in ('BID','ASK'):
                current = [(x.price, x.size) for x in monitor._levels('u', side)]
                expected = sorted(((D(k[4:]),v) for k,v in monitor.books['u'].items() if k.startswith(side)),
                                  key=lambda x:x[0], reverse=side=='BID')
                assert current == expected
    finally:
        monitor.close()


def test_resubscribe_invalidates_before_close_pong_and_partial_book_do_not_authorize(monkeypatch, tmp_path):
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    at = [NOW]
    class Socket:
        index = 0
        async def __aenter__(self): return self
        async def __aexit__(self, *args):
            assert monitor.connection_status != 'live' and not monitor.candidate_books_initialized
        async def send(self, message): pass
        async def recv(self):
            self.index += 1
            at[0] += SECOND
            if self.index == 2:
                assert not monitor.candidate_books_initialized
                return json.dumps(snapshot(at[0]//1000-4000))
            if self.index == 3:
                return 'PONG'
            if self.index == 4:
                assert monitor.book_updated_us['u'] == NOW+2*SECOND
            assert self.index <= 13
            return json.dumps(dict(event_type='price_change', timestamp=at[0]//1000-4000,
                        price_changes=[dict(asset_id='u', side='SELL', price='.40', size='10')]))
    monkeypatch.setattr(monitor_module.websockets, 'connect', lambda *a, **k:Socket())
    monkeypatch.setattr(monitor_module, 'now_us', lambda:at[0])
    monkeypatch.setattr(monitor_module.market_clock, 'snapshot', lambda:dict(status='synced'))
    real_observe = monitor.stream_delay.observe
    monitor.stream_delay.observe = lambda k,s,t,mono,synced: real_observe(k,s,t,(t-NOW)/SECOND,synced)
    try:
        assert asyncio.run(monitor._monitor_market_ws(live_market()))
        assert monitor.stream_delay.last['lagMs'] == 4000
    finally:
        monitor.close()


def test_account_direction_only_never_creates_probe_or_win_and_large_gap_is_bounded(tmp_path, monkeypatch):
    engine = InventoryEngine(tmp_path/'accounts', START, [spec()], record_observations=False)
    diag = PaperExecutionDiagnostics(tmp_path/'diag')
    diag.attach(engine, 'inventory')
    monkeypatch.setattr('arb_research.live.entry_records.time.time_ns', lambda: (START+301*SECOND)*1000)
    def tick(n, reason):
        at = NOW+n*SECOND
        books, feed, data = inputs(at, flip=None if reason == 'idle' else 'UP')
        if reason == 'stale': books['UP']['sourceUs'] -= 8_207_000
        if reason == 'missing': books.clear()
        if reason == 'high': books['UP']['asks'] = [['.60','100']]
        engine.loop_sample = dict(atUs=at, missedSeconds=1, clockIntervalMs=2000) if n==12 else None
        diag.context([engine],market(),books,feed,at)
        engine.tick(market(),books,feed,data,{},at)
    def read():
        engine.entry_trace.save()
        assert diag.observer.flush() and not diag.observer.health['invalid']
        acct = next(k for k in engine.accounts if k.endswith(':martin11'))
        return query_entries(diag.path, source='inventory', account=acct, status='all',
                             date=datetime.fromtimestamp(START/SECOND, BEIJING).date().isoformat())
    try:
        for i in range(7): tick(i,'idle')
        tick(7,'stale'); tick(8,'stale'); tick(9,'missing'); tick(12,'high')
        result = read()
        row, = result['items']
        assert row['reason'] == '方向达标后 · 盘口来源超过2秒（2次）'
        assert not row.get('firstUs') and not row['stages']['firstProbe'] and not result['breakdown']
        assert row['gapSamples'][0]['atUs'] == NOW+12*SECOND
        stage = row['stages']
        assert stage['samples'] == 11 and stage['missing'] == 229
        assert stage['directions']['UP'] == 4 and stage['firstDirection']['UP']==NOW+7*SECOND
        assert stage['probeBlocks']=={'盘口来源超过2秒':2,'盘口缺失':1,'卖一超出上限':1}
        tick(13,'pass')
        row, = read()['items']
        assert row['stages']['firstProbe']['UP'] == [NOW+13*SECOND,True]
        assert row['stages']['probeBlocks']==stage['probeBlocks']
    finally:
        engine.close(); diag.close()


def test_restart_does_not_count_overlap_or_unelapsed_seconds_and_old_checks_are_honest():
    a = dict(startUs=NOW,stopUs=NOW+240*SECOND,seen=0b101,UP=0b100,probeBlocks={'盘口缺失':0b100})
    b = dict(a, seen=0b110,UP=0b110,probeBlocks={'盘口来源超过2秒':0b110})
    combined = {}
    for value in (a,b): merge_stage(combined,value)
    summary = summarize(combined,NOW+4*SECOND)
    assert summary['samples']==3 and summary['missing']==1 and summary['directions']['UP']==2
    assert summary['probeBlocks']=={'盘口缺失':1,'盘口来源超过2秒':1}
    item = dict(endUs=NOW, attempts=[], checks={'feed':[NOW-1,'Spot陈旧',None]},details={})
    _finish(item,NOW,None)
    assert item['status']=='unknown' and '缺少计数' in item['reason']
    assert book_block(spec(),dict(asks=[],sourceUs=NOW,receivedUs=NOW-2*SECOND-1),NOW)=='盘口接收超过2秒'


def test_missing_initial_snapshot_is_rate_limited_separately_from_slow_deltas():
    delay = StreamDelay()
    assert not delay.missing_initial(0, 9.99, NOW)
    assert delay.missing_initial(0, 10, NOW)
    assert not delay.missing_initial(10, 21, NOW)
    assert delay.missing_initial(10, 70, NOW) and delay.last['count'] == 2


def test_unpublished_minute_is_not_counted_as_a_gap_while_market_is_running():
    item = dict(endUs=NOW+300*SECOND, attempts=[], checks={}, details={},
                _stage=dict(startUs=NOW,stopUs=NOW+240*SECOND,lastUs=NOW+2*SECOND,seen=0b101,
                            directionBlocks={'等待ATR距离阈值':0b101}))
    _finish(item,NOW+42*SECOND,None)
    assert item['status']=='ongoing' and item['stages']['missing']==1
    assert item['stages']['gaps']==[[NOW+SECOND,NOW+SECOND]]


@pytest.mark.parametrize('snapshot_lag,with_deltas,trigger', [(8, True, [7]), (0, True, []), (8, False, [])])
def test_interleaved_full_books_only_reset_delay_when_caught_up(
        tmp_path, monkeypatch, snapshot_lag, with_deltas, trigger):
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    seconds = [0]
    observe = monitor.stream_delay.observe
    monkeypatch.setattr(monitor_module.market_clock, 'snapshot', lambda: dict(status='synced'))
    monkeypatch.setattr(monitor.stream_delay, 'observe',
                        lambda k, s, t, mono, synced: observe(k, s, t, seconds[0], synced))
    recoveries = []
    try:
        for i in range(16):
            seconds[0] = i
            at = NOW + i*SECOND
            messages = []
            if with_deltas:
                messages.append(dict(event_type='price_change', timestamp=(at-8*SECOND)//1000,
                                     price_changes=[dict(asset_id='u', side='SELL', price='.40', size='10')]))
            if i % 3 == 2 or not with_deltas:
                messages.append(snapshot((at-snapshot_lag*SECOND)//1000))
            for message in messages:
                monitor.counters['receivedMessages'] += 1
                monitor._process_ws_event(live_market(), {}, message, at)
                if monitor._delayed_stream(live_market(), message, at):
                    recoveries.append(i)
        assert recoveries == trigger
    finally:
        monitor.close()


@pytest.mark.parametrize('failure,error,reason', [
    ('status', httpx.HTTPStatusError, 'HTTP 503'), ('timeout', httpx.ReadTimeout, '请求失败'),
    ('invalid', ValueError, '格式无效')])
def test_latest_failed_check_replaces_success_without_replacing_ws(tmp_path, failure, error, reason):
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    meta = ExecutionMetadata(book_context=lambda token: context(), book_observer=monitor._verify_book)
    calls = []

    def reply(request):
        calls.append(request.url.path)
        if request.url.path != '/book':
            return httpx.Response(200, json=dict(fd=dict(r='.07', e=1), mts='.01'))
        token = request.url.params['token_id']
        if token == 'u' and len(calls) > 3:
            if failure == 'timeout':
                raise httpx.ReadTimeout('do not publish raw exception text')
            return httpx.Response(503 if failure == 'status' else 200, text='not json')
        return httpx.Response(200, json=raw_book(token), headers={'Date':formatdate(NOW/SECOND, usegmt=True)})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            assert await meta.refresh(client, market(), lambda: NOW)
            assert monitor.rest_checks['UP']['sourceUs'] == NOW
            with pytest.raises(error):
                await meta.refresh(client, market(), lambda: NOW)
            assert reason in monitor.rest_checks['UP']['status']
            assert 'sourceUs' not in monitor.rest_checks['UP'] and 'exception' not in str(monitor.rest_checks)
            assert monitor.rest_checks['DOWN']['sourceUs'] == NOW and len(calls) == 6
            assert not monitor.books and not monitor.candidate_books_initialized
    try:
        asyncio.run(run())
    finally:
        monitor.close()


def test_delayed_response_cannot_overwrite_a_newer_check_or_another_market(tmp_path):
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    meta = ExecutionMetadata(book_context=lambda token: context(), book_observer=monitor._verify_book)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        async def handler(request):
            if request.url.path != '/book':
                return httpx.Response(200, json=dict(fd=dict(r='.07', e=1), mts='.01'))
            token = request.url.params['token_id']
            if token == 'u' and not started.is_set():
                started.set()
                await release.wait()
                return httpx.Response(503)
            return httpx.Response(200, json=raw_book(token), headers={'Date':formatdate(NOW/SECOND, usegmt=True)})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            earlier = asyncio.create_task(meta.refresh(client, market(), lambda: NOW))
            await asyncio.wait_for(started.wait(), 2)
            assert await meta.refresh(client, market(), lambda: NOW)
            release.set()
            with pytest.raises(httpx.HTTPStatusError):
                await earlier
            assert monitor.rest_checks['UP']['sourceUs'] == NOW
            monitor._verify_book(market(), 'UP', None, {}, context(), context(market='next'))
            assert monitor.rest_checks['UP']['sourceUs'] == NOW
    try:
        asyncio.run(run())
    finally:
        monitor.close()


def test_gap_diagnostics_only_for_uncovered_rule_seconds_after_session_merge():
    def gap(offset, missed=1):
        return dict(atUs=NOW+offset*SECOND+25_000, missedSeconds=missed, clockIntervalMs=(missed+1)*1000)
    # Second 1 was recovered by a different session, 2 and 4 remain absent.
    stage = dict(startUs=NOW, stopUs=NOW+5*SECOND, lastUs=NOW+3*SECOND, seen=0b1011,
                 directionBlocks={'等待ATR距离阈值':0b1011})
    item = dict(endUs=NOW+35*SECOND, attempts=[], checks={}, details={}, _stage=stage,
                gapSamples=[gap(-12, 4), gap(2), gap(3), gap(6, 2), gap(12, 3)])
    _finish(item, NOW+40*SECOND, None)
    assert item['stages']['missing'] == 2
    assert item['gapSamples'] == [gap(6, 2), gap(3)]
