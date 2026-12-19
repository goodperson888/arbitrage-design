"""Public HTTP mocks only. Independent paper cohort, causal recovery and durable writes."""

import asyncio
from copy import deepcopy
from email.utils import formatdate
import json
from threading import Barrier, Lock

import httpx
import pytest

from arb_research.live.candidates.batches import PaperBatchManager, load_definitions
from arb_research.live.paper_book_health import StreamDelay, verify_book
from arb_research.live.paper_rest import POLICY, ReserveBooks
from arb_research.live.state_views import execution_method
from .test_paper_book_health import context, raw_book
from .test_paper_ranking import CONFIG
from .test_venue_paper import NOW, SECOND, inputs, market


DATE = {'date': formatdate(NOW / SECOND, usegmt=True)}


def fixture():
    ctx = context(
        live=True, clockRound=1, metadataGeneration=1, askSourceUs=NOW - 8 * SECOND, askReceivedUs=NOW
    )
    store = ReserveBooks(lambda token: ctx, None)
    raw = dict(
        raw_book(),
        timestamp=str((NOW - 7 * SECOND) // 1000),
        min_order_size='1',
        asks=[dict(price='.40', size='150')],
    )
    return ctx, store, raw, inputs(NOW)[1]['executionMetadata']


def test_older_version_is_proof_for_exact_full_response_only():
    ctx, store, raw, meta = fixture()
    with pytest.raises(ValueError, match='超过2秒'):
        verify_book(raw, DATE, market=market(), side='UP', before=ctx, after=ctx)
    store.accept(market(), 'UP', ctx, ctx, raw, DATE)
    raw['asks'].clear()
    ws = dict(UP=dict(asks=[['.20', '100']], sourceUs=NOW - 3 * SECOND, receivedUs=NOW))
    original = deepcopy(ws)
    selected = store.select(market(), ws, meta, NOW)['UP']
    assert selected['sourceUs'] == NOW and selected['rawSourceUs'] == NOW - 7 * SECOND
    assert selected['asks'] == (('0.40', '150'),) and ws == original
    assert store.select(market(), {}, meta, NOW + 2 * SECOND)['UP']['receivedUs'] == NOW
    assert store.select(market(), {}, meta, NOW + 2 * SECOND + 1) == {}
    store.accept(market(), 'UP', ctx, ctx, raw, DATE)
    ws['UP'].update(asks=[['.8', '1']], sourceUs=NOW)
    assert store.select(market(), ws, meta, NOW) == ws
    ws['UP']['asks'] = []
    assert store.select(market(), ws, meta, NOW) == ws


@pytest.mark.parametrize(
    'bad',
    [
        dict(sequence=43, watermark=NOW - 7 * SECOND),
        dict(watermark=NOW),
        dict(market='next'),
        dict(clockRound=2),
        dict(connection='next'),
        dict(metadataGeneration=2),
        dict(live=False),
        dict(synced=False),
    ],
)
def test_inflight_and_after_validation_guards(bad):
    ctx, store, raw, meta = fixture()
    with pytest.raises(ValueError):
        store.accept(market(), 'UP', ctx, dict(ctx, **bad), raw, DATE)
    store.accept(market(), 'UP', ctx, ctx, raw, DATE)
    ctx.update(bad)
    assert not store.select(market(), {}, meta, NOW)


@pytest.mark.parametrize('headers', [{}, dict(DATE, age='1'), {**DATE, 'cf-cache-status': 'HIT'}])
def test_no_local_clock_or_cached_proof(headers):
    ctx, store, raw, meta = fixture()
    with pytest.raises(ValueError):
        store.accept(market(), 'UP', ctx, ctx, raw, headers)
    assert not store.select(market(), {}, meta, NOW)


def test_public_poll_shared_limited_and_failed_request_retracts_proof():
    ctx, store, raw, meta = fixture()
    calls = []

    async def get(request):
        assert request.url.path == '/book' and request.url.params['token_id'] == 'u'
        assert 'no-store' in request.headers['cache-control']
        calls.append(request)
        return httpx.Response(200 if len(calls) == 1 else 503, json=raw, headers=DATE)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as client:
            ctx.update(askSourceUs=NOW)
            await store.poll(client, market(), 'UP')
            assert not calls
            ctx.update(askSourceUs=NOW - 3 * SECOND)
            await store.poll(client, market(), 'UP')
            await store.poll(client, market(), 'UP')
            assert len(calls) == 1 and store.select(market(), {}, meta, NOW)
            store.next_try.clear()
            await store.poll(client, market(), 'UP')
            assert len(calls) == 2 and not store.select(market(), {}, meta, NOW)

    asyncio.run(run())


def config(tmp_path):
    path = tmp_path / 'batches.json'
    rows = json.loads(CONFIG.read_bytes())['batches']
    keep = [r for r in rows if r.get('bookPolicy') or r['id'] == 'v2-execution-inventory-20261213']
    assert len(keep) == 2 and not keep[1]['enabled']
    keep[1]['enabled'] = True
    path.write_text(json.dumps(dict(schemaVersion=1, batches=keep)))
    return path


@pytest.mark.parametrize('delay,filled', [(300_000, True), (1_313_000, False)])
def test_explicit_cohort_only_fee_budget_gate_restore_and_no_late_fill(tmp_path, delay, filled):
    path = config(tmp_path)
    manager = PaperBatchManager(tmp_path / 'ledgers', path, NOW)
    ctx, store, raw, meta = fixture()
    store.accept(market(), 'UP', ctx, ctx, raw, DATE)
    old, new = manager.engines.values()
    try:
        assert old.fingerprint != new.fingerprint and execution_method(new.public_state) == 'reserve'
        assert new.public_state['bookPolicy'] == POLICY
        for at in (NOW, NOW + delay):
            _, feed, data = inputs(at)
            selected = store.select(market(), {}, meta, at)
            manager.tick(market(), {}, feed, data, {}, at, reserve_books=selected)
        assert not manager.errors
        assert not any(a['fills'] or a['pending'] for a in old.accounts.values())
        a = next(a for a in new.accounts.values() if a['rule'] == 'T070_S1')
        assert a['fills'] == int(filled) and a['step'] == 0
        if filled:
            assert a['position']['decisionProof']['rawSourceUs'] == NOW - 7 * SECOND
            assert a['position']['executionEvidence']['bookProof']['sourceUs'] == NOW
        else:
            assert '超过计划1秒' in a['lastExecutionRejection']['reason'] and a['cash'] == '2047'
    finally:
        manager.close()
    restored = PaperBatchManager(tmp_path / 'ledgers', path, NOW + 2 * SECOND)
    try:
        assert not restored.errors and restored.engines[new.batch_id].accounts[a['id']]['fills'] == int(filled)
    finally:
        restored.close()


def test_async_journals_overlap_but_publish_only_after_barrier(tmp_path, monkeypatch):
    manager = PaperBatchManager(tmp_path / 'ledgers', config(tmp_path), NOW)
    barrier, lock, reached = Barrier(2, timeout=3), Lock(), []
    first, second = manager.engines.values()

    def wrap(engine):
        write = engine._flush

        def flush():
            with lock:
                assert engine.public_state['observedAtUs'] == NOW
                reached.append(engine.batch_id)
            barrier.wait()
            if engine is first:
                raise OSError('synthetic disk failure')
            write()

        monkeypatch.setattr(engine, '_flush', flush)

    try:
        for engine in manager.engines.values():
            wrap(engine)
        at = NOW + 58 * SECOND
        books, feed, data = inputs(at)
        manager.tick(market(), books, feed, data, {}, at)
        assert len(reached) == 2 and 'synthetic disk' in manager.errors[first.batch_id]
        assert first.public_state['observedAtUs'] == NOW and second.public_state['observedAtUs'] == at
        assert manager.last_timing['journalWaitMs'] >= 0
    finally:
        monkeypatch.undo()
        manager.close()


def test_fast_path_needs_distinct_sustained_late_versions():
    lag = StreamDelay()
    for i in range(20):
        t = NOW + i * 100000
        assert not lag.observe('u', t - 6 * SECOND, t, i / 10, True)
    assert lag.observe('u', NOW - 4 * SECOND, NOW + 2 * SECOND, 2, True) and lag.last['fast']
    assert not lag.observe('u', NOW, NOW + 6 * SECOND, 6, True)


def test_isolated_config_cannot_reuse_old_batch_id(tmp_path):
    path = config(tmp_path)
    payload = json.loads(path.read_bytes())
    old, new = payload['batches']
    payload['batches'] = [dict(new, id=old['id'])]
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match='独立'):
        load_definitions(path)


@pytest.mark.parametrize('bad', [dict(tickSize='.001'), dict(minShares='5'), dict(tokenId='d')])
def test_changed_parameters_invalidate_cache_even_if_later_changed_back(bad):
    ctx, store, raw, meta = fixture()
    store.accept(market(), 'UP', ctx, ctx, raw, DATE)
    other = deepcopy(meta)
    other['books']['UP'].update(bad)
    assert not store.select(market(), {}, other, NOW)
    assert not store.select(market(), {}, meta, NOW)


def test_no_regression_across_connections():
    from types import SimpleNamespace

    ctx, store, raw, _ = fixture()
    m = market()
    old = SimpleNamespace(
        condition_id=m['conditionId'], market_id=m['marketId'], token_by_outcome=m['tokenByOutcome']
    )
    store.retain_versions(old, dict(u=NOW - SECOND))
    with pytest.raises(ValueError, match='回退'):
        store.accept(m, 'UP', ctx, ctx, raw, DATE)


def test_monitor_reserve_paths_remain_separate_from_ws_and_original_features(tmp_path, monkeypatch):
    from arb_research.live import strategy_monitor as monitor_module
    from arb_research.live.strategy_monitor import LiveMarket, LiveMonitorConfig, ResearchPaperMonitor

    m = market()
    current = [NOW]
    monkeypatch.setattr(monitor_module, 'now_us', lambda: current[0])
    monitor = ResearchPaperMonitor(
        LiveMonitorConfig(data_dir=tmp_path / 'paper', candidates_enabled=True, paper_batches_path=config(tmp_path))
    )
    try:
        monitor.active_market = LiveMarket(m['marketId'], 'c', m['startUs'], m['endUs'], m['tokenByOutcome'], 'test')
        monitor.connection_status, monitor._connection_id = 'live', 'one'
        monkeypatch.setattr(monitor_module.market_clock, 'snapshot', lambda: dict(status='synced', uncertaintyMs=30))
        monkeypatch.setattr(monitor.execution_metadata, 'snapshot', lambda *args: inputs(current[0])[1]['executionMetadata'])
        monkeypatch.setattr(monitor.candidate_feed, 'snapshot', lambda: inputs(current[0])[1])
        monkeypatch.setattr(monitor.inventory_indicators, 'snapshot', lambda: inputs(current[0])[2])
        ctx = monitor._book_context('u')
        monitor.reserve_books.accept(m, 'UP', ctx, ctx, fixture()[2], DATE)
        batches = monitor.paper_batches.tick

        def cohorts(*args, **kwargs):
            assert not args[1] and not kwargs['full_books'] and 'reserveBooks' not in args[2]
            assert kwargs['reserve_books']['UP']['freshnessSource'] == 'clob_rest_snapshot'
            batches(*args, **kwargs)
            if current[0] == NOW:
                current[0] += 300000
            else:
                monitor.request_stop()

        monkeypatch.setattr(monitor.paper_batches, 'tick', cohorts)
        asyncio.run(asyncio.wait_for(monitor._inventory_loop(), timeout=5))
        assert not monitor.inventory_error and not monitor.paper_batches.errors
        assert not monitor.books and not monitor.book_source_us and not monitor.book_updated_us
        normal, reserve = monitor.paper_batches.engines.values()
        for engine in (normal, monitor.inventory_engine):
            assert not any(a['fills'] for a in engine.accounts.values())
        assert any(a['fills'] for a in reserve.accounts.values())
        assert reserve.coverage['reserveUPSeconds'] == 1 and 'reserveUPSeconds' not in normal.coverage
        assert monitor.inventory_timing['last']['diagnosticsMs'] >= 0
    finally:
        monitor.close()
