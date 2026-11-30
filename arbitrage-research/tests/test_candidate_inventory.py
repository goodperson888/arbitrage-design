"""Prospective execution, isolated journals and finite-cycle accounting."""
from copy import deepcopy
from decimal import Decimal as D
import gzip
import json

import pytest

from arb_research.live.candidates.inventory import InventoryEngine, REGISTRY
from arb_research.live.candidates.inventory_signals import ROUND, trigger
from arb_research.live.candidates.indicators import MINUTE
from arb_research.live.strategy_monitor import LiveMonitorConfig, ResearchPaperMonitor

SECOND = 1_000_000
START = 1_800_000_000 * SECOND
NOW = START + 122 * SECOND


def spec(key='T070_S1'):
    return deepcopy(next(x for x in REGISTRY['strategies'] if x['id'] == key))


def market(start=START):
    return dict(marketId=f'btc-updown-5m-{start // SECOND}', conditionId='test',
                startUs=start, endUs=start + ROUND, tokenByOutcome={'UP': 'u', 'DOWN': 'd'})


def book(now, price='.40', size='10000'):
    return dict(sourceUs=now, receivedUs=now, asks=[[price, size]])


def feed(now, start=START):
    return dict(timeSync=dict(status='synced'), status='live',
                spot=dict(price=101., sourceUs=now, receivedUs=now),
                opens={str(start): dict(price=100., receivedUs=start)})


def features(now, direction='UP'):
    rows = {}
    for tf in (1, 5, 15):
        for period in (10, 14):
            for factor in (1.5, 2., 3.):
                end = now // (tf * MINUTE) * tf * MINUTE
                rows[f'{tf}:{period}:{factor:g}'] = [dict(barEndUs=end, receivedUs=end,
                    close=100., atr=.1, direction=direction, flip=direction, timeframe=tf)]
    return dict(rows=rows, five={}, ema={})


def bars_before(sides, start=START):
    """Newest first: a prior opposite is mandatory for an exact N trigger."""
    rows = {}
    for i, side in enumerate(sides, 1):
        at = start - i * ROUND
        rows[str(at)] = dict(openUs=at, endUs=at + ROUND, open=100., high=103., low=97.,
                            close=102. if side == 'UP' else 98., receivedUs=at + ROUND)
    return dict(rows={}, ema={}, five=rows)


def tick(engine, now=NOW, *, m=None, books=None, f=None, data=None, labels=None):
    m = m or market()
    engine.tick(m, books if books is not None else {s: book(now) for s in ('UP', 'DOWN')},
                f or feed(now, m['startUs']), data or features(now), labels or {}, now)


@pytest.fixture
def engine(tmp_path):
    e = InventoryEngine(tmp_path, NOW, [spec()])
    yield e
    e.close()


def martin(e):
    return next(a for a in e.accounts.values() if a['sizing'] == 'martin11')


def test_registry_contains_all_strict_and_explicit_conditional_only(tmp_path):
    e = InventoryEngine(tmp_path, NOW)
    try:
        assert len(e.specs) == 81 and len(e.accounts) == 162
        assert sum(s['classification'] == 'strict_under_11' for s in e.specs.values()) == 80
        assert [s['id'] for s in e.specs.values() if s['classification'] != 'strict_under_11'] == ['T086_N4H2_60']
        assert all(a['fills'] == 0 and a['pnl'] == '0' and a['cash'] == '2047' for a in e.accounts.values())
        assert not any('N4H3' in r or 'N4H5' in r for r in e.specs)
    finally:
        e.close()


def test_multilevel_slippage_fees_and_full_budget(engine):
    tick(engine)
    at = NOW + 300_000
    b = book(at)
    b['asks'] = [['.40', '.50'], ['.48', '10000']]
    tick(engine, at, books={s: b for s in ('UP', 'DOWN')})
    for a in engine.accounts.values():
        p = a['position']
        assert D(p['vwap']) > D('.40') and D(p['worstPrice']) == D('.48')
        assert D(p['slippage']) == D(p['vwap']) - D(p['decisionVwap'])
        assert D(p['fee']) > 0 and D(p['cost']) <= 1
        assert a['wins'] == a['losses'] == 0 and p['actualDelayMs'] == 300


@pytest.mark.parametrize('bad', ['stale_source', 'stale_receipt', 'unsynced', 'depth', 'limit', 'late'])
def test_execution_recheck_never_uses_later_good_book(engine, bad):
    tick(engine)
    at = NOW + (1_400_000 if bad == 'late' else 300_000)
    books = {s: book(at) for s in ('UP', 'DOWN')}
    f = feed(at)
    for b in books.values():
        if bad == 'stale_source': b['sourceUs'] -= 3 * SECOND
        if bad == 'stale_receipt': b['receivedUs'] -= 3 * SECOND
        if bad == 'depth': b['asks'][0][1] = '.1'
        if bad == 'limit': b['asks'][0][0] = '.51'
    if bad == 'unsynced': f['timeSync']['status'] = 'stale'
    tick(engine, at, books=books, f=f)
    tick(engine, at + SECOND)
    assert all(a['fills'] == 0 and a['noFills'] == 1 and not a['pending'] for a in engine.accounts.values())


def test_sizing_checks_its_own_depth(engine):
    a = martin(engine)
    a['step'] = 9
    tick(engine, books={s: book(NOW, size='10') for s in ('UP', 'DOWN')})
    assert a['pending'] is None and a['noFills'] == 1
    assert next(x for x in engine.accounts.values() if x['sizing'] == 'fixed')['pending']
    tick(engine, NOW + SECOND)
    assert a['pending'] is None and a['noFills'] == 1


def test_cutoff_is_rechecked_after_300ms(engine):
    at = START + 270 * SECOND
    tick(engine, at)
    assert all(a['pending'] for a in engine.accounts.values())
    tick(engine, at + 300_000)
    assert all(a['noFills'] == 1 and not a['position'] for a in engine.accounts.values())


def test_window_waits_for_1u_depth_then_resizes_once(tmp_path):
    e = InventoryEngine(tmp_path, NOW, [spec('T086_N5H5_60')])
    data = bars_before(['UP'] * 5 + ['DOWN'])
    try:
        martin(e)['step'] = 8
        tick(e, books={s: book(NOW, size='.1') for s in ('UP', 'DOWN')}, data=data)
        assert all(not a['attempted'] and not a['pending'] and a['noFills'] == 0 for a in e.accounts.values())
        at = NOW + SECOND
        tick(e, at, books={s: book(at, size='3') for s in ('UP', 'DOWN')}, data=data)
        assert martin(e)['noFills'] == 1 and not martin(e)['pending']
        assert next(a for a in e.accounts.values() if a['sizing'] == 'fixed')['pending']
    finally:
        e.close()


def test_exact_threshold_never_retriggers_at_n_plus_one():
    s = spec('T086_N5H5_60')
    assert trigger(s, market(), bars_before(['UP'] * 5 + ['DOWN']), START + SECOND)['side'] == 'UP'
    assert trigger(s, market(), bars_before(['UP'] * 6), START + SECOND) is None
    missing = bars_before(['UP'] * 5 + ['DOWN'])
    del missing['five'][str(START - 3 * ROUND)]
    assert trigger(s, market(), missing, START + SECOND) is None
    late = bars_before(['UP'] * 5 + ['DOWN'])
    late['five'][str(START - ROUND)]['receivedUs'] = START + 5 * SECOND
    assert trigger(s, market(), late, START + SECOND) is None
    assert trigger(s, market(), late, START + 5 * SECOND)['readyUs'] == START + 5 * SECOND


def test_follow_horizon_counts_markets_not_fills_and_keeps_direction(tmp_path):
    e = InventoryEngine(tmp_path, NOW, [spec('T086_N5H2_60')])
    data = bars_before(['UP'] * 5 + ['DOWN'])
    try:
        tick(e, books={}, data=data)
        for i in (1, 2):
            m = market(START + i * ROUND)
            at = m['startUs'] + 120 * SECOND
            # Keep the worker alive through the boundary: no simulated outage.
            e.last_tick = at - SECOND
            tick(e, at, m=m, books={}, data={'five': {}, 'rows': {}, 'ema': {}})
            if i == 1:
                assert all(a['window']['side'] == 'UP' for a in e.accounts.values())
            else:
                assert all(a['window'] is None for a in e.accounts.values())
        assert all(a['fills'] == 0 for a in e.accounts.values())
    finally:
        e.close()


def test_ema_rejection_is_frozen_at_first_candidate(tmp_path):
    e = InventoryEngine(tmp_path, NOW, [spec('T073_A5_15m-E')])
    data = features(NOW)
    row = dict(barEndUs=START, receivedUs=START, timeframe=15, direction='DOWN')
    data['ema']['15'] = [row]
    try:
        tick(e, data=data)
        row['direction'] = 'UP'
        tick(e, NOW + SECOND, data=data)
        assert all(not a['pending'] and a['fills'] == 0 for a in e.accounts.values())
        assert all('EMA拒绝' in reason for reason in e.reasons.values())
    finally:
        e.close()


def test_rejected_probe_is_durable_before_periodic_checkpoint(tmp_path):
    rules = [spec('T073_A5_15m-E')]
    e = InventoryEngine(tmp_path, NOW, rules)
    data = features(NOW)
    row = dict(barEndUs=START, receivedUs=START, timeframe=15, direction='DOWN')
    data['ema']['15'] = [row]
    tick(e, data=data)
    # Read while the first process is still alive, so close() cannot hide a
    # missing durable first-opportunity event.
    journal = [json.loads(line) for line in e.journal.read_text().splitlines()]
    assert any(r['type'] == 'PROBE_SEEN' and not r['allowed'] for r in journal)
    e.close()
    resumed = InventoryEngine(tmp_path, NOW + SECOND, rules)
    try:
        row['direction'] = 'UP'
        tick(resumed, NOW + SECOND, data=data)
        assert all(not a['pending'] for a in resumed.accounts.values())
    finally:
        resumed.close()


def settle_position(e, a, now, *, won):
    a['position'] = dict(market=dict(market(), endUs=now - 61 * SECOND), side='UP', quantity='1.6', cost='1')
    e.labels[market()['marketId']] = dict(winner='UP' if won else 'DOWN', receivedUs=now)
    e._settle(a, now)


def test_cycle_partition_including_negative_win_gap_stop_and_tail(engine):
    a = martin(engine)
    settle_position(engine, a, NOW, won=False)
    assert a['step'] == 1 and a['cyclePnl'] == '-1'
    settle_position(engine, a, NOW + SECOND, won=True)
    assert a['step'] == 0 and a['completedRounds'] == 1
    assert D(a['completedPnl']) == D('-.4') and a['negativeWinCycles'] == 1
    settle_position(engine, a, NOW + 2 * SECOND, won=False)
    engine._finish_chain(a, 'gap')
    settle_position(engine, a, NOW + 3 * SECOND, won=False)
    engine._finish_chain(a, 'stop')
    settle_position(engine, a, NOW + 4 * SECOND, won=False)
    parts = sum(D(a[k]) for k in ('completedPnl', 'gapPnl', 'failurePnl', 'stopPnl', 'cyclePnl'))
    assert parts == D(a['pnl']) and a['cycleTrades'] == 1


def test_official_result_and_end_plus_60_are_both_required(engine):
    tick(engine)
    tick(engine, NOW + 300_000)
    label = {market()['marketId']: dict(winner='DOWN', receivedUs=START + 310 * SECOND)}
    tick(engine, START + 310 * SECOND, labels=label)
    assert all(a['losses'] == 0 and a['position'] for a in engine.accounts.values())
    tick(engine, START + 360 * SECOND)
    assert all(a['losses'] == 1 and a['position'] is None for a in engine.accounts.values())
    tick(engine, START + 361 * SECOND, labels=label)
    assert all(a['losses'] == 1 for a in engine.accounts.values())


def test_gap_with_holding_keeps_loss_and_records_separate_segment(tmp_path):
    e = InventoryEngine(tmp_path, NOW, [spec('T086_N5H5_60')])
    a = martin(e)
    try:
        a.update(lossStreak=3, maxLossStreak=3, segmentLossStreak=3, maxSegmentLossStreak=3,
                 cyclePnl='-7', cycleTrades=3, pnl='-7', step=3,
                 position=dict(market=market(), side='UP', quantity='20', cost='8'))
        e._gap(NOW)
        assert a['gapPending'] and a['cyclePnl'] == '-7'
        at = START + 360 * SECOND
        e.labels[market()['marketId']] = dict(winner='DOWN', receivedUs=at)
        e._settle(a, at)
        assert D(a['gapPnl']) == -15 and a['gapRounds'] == 1
        assert a['step'] == 0 and a['cyclePnl'] == '0'
        assert a['maxSegmentLossStreak'] == 4 and a['maxLossStreak'] == 4
        assert a['segmentLossStreak'] == 0 and a['lossStreak'] == 4
    finally:
        e.close()


def test_restart_restores_pending_holding_and_settlement(tmp_path):
    first = InventoryEngine(tmp_path, NOW, [spec()])
    tick(first)
    tick(first, NOW + 300_000)
    before = deepcopy(first.accounts)
    first.close()
    restored = InventoryEngine(tmp_path, NOW + SECOND, [spec()])
    try:
        assert restored.accounts == before and len(restored.open_markets()) == 2
        tick(restored, NOW + SECOND)
        at = START + 360 * SECOND
        tick(restored, at, labels={market()['marketId']: dict(winner='UP', receivedUs=at)})
        assert all(a['fills'] == 1 and a['wins'] == 1 and a['completedRounds'] == 1 for a in restored.accounts.values())
    finally:
        restored.close()


def test_restarted_old_pending_cannot_receive_fabricated_fill(tmp_path):
    e = InventoryEngine(tmp_path, NOW, [spec()])
    tick(e)
    e.close()
    resumed = InventoryEngine(tmp_path, NOW + 20 * SECOND, [spec()])
    try:
        tick(resumed, NOW + 20 * SECOND)
        assert all(a['fills'] == 0 and a['noFills'] == 1 for a in resumed.accounts.values())
    finally:
        resumed.close()


def test_observations_are_shared_not_one_per_account(engine):
    tick(engine)
    tick(engine, NOW + 300_000)
    tick(engine, NOW + SECOND)
    engine.close()
    files = list((engine.directory / 'observations').rglob('*.gz'))
    assert len(files) == 1
    with gzip.open(files[0], 'rt') as stream:
        rows = [json.loads(line) for line in stream]
    assert len(rows) == 2 and 'features' in rows[0] and 'features' not in rows[1]


def test_active_observation_supports_shared_research_reader(engine):
    from arb_research.live.log_storage import read_partition_rows
    tick(engine)
    path = next((engine.directory / 'observations').rglob('*.gz'))
    assert len(list(read_partition_rows(path))) == 1
    engine.close()
    assert len(list(read_partition_rows(path))) == 1


def test_new_inventory_corruption_pauses_only_new_module(tmp_path):
    data = tmp_path / 'monitor'
    bad = data / 'candidates/inventory-v1'
    bad.mkdir(parents=True)
    (bad / 'accounts.ndjson').write_text('{corrupt\n')
    config = LiveMonitorConfig(data_dir=data, candidates_enabled=True)
    monitor = ResearchPaperMonitor(config)
    try:
        assert monitor.candidate_engine and len(monitor.candidate_engine.accounts) == 12
        assert not monitor.candidate_error and monitor.inventory_error
        state = monitor.get_state()
        assert state['candidateInventory']['runtimeError'] and state['candidates']['accounts']
        assert 'paperStats' in state
    finally:
        monitor.close()
