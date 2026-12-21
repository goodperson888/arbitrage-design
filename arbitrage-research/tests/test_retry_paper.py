"""Causal retries, zero-fill accounting, durable isolation and bounded work."""
from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path

import pytest

from arb_research.live.candidates.batches import PaperBatchManager, load_definitions
from arb_research.live.candidates.inventory import REGISTRY
from arb_research.live.candidates.retry_engine import RetryInventoryEngine, RetryNewMethodEngine
from arb_research.live.candidates.retry_policy import SignalCache
from arb_research.live.candidates import new_methods
from arb_research.live.candidates.rulebook import build_rulebook
from arb_research.live.paper_analytics import PaperLedgerIndex

SECOND = 1_000_000
START = 1_800_000_000 * SECOND
NOW = START+122*SECOND


def spec():
    row = deepcopy(next(s for s in REGISTRY['strategies'] if s['id'] == 'T070_S1'))
    row['gapReset'] = False
    return row


def market(start=START):
    return dict(marketId=f'm-{start}', conditionId='c', startUs=start, endUs=start+300*SECOND,
                tokenByOutcome=dict(UP='u', DOWN='d'))


def inputs(at, *, size='100000', price='.4', minimum='1', flip='UP'):
    m = market()
    books = {s: dict(asks=[[price, size]], sourceUs=at, receivedUs=at) for s in ('UP', 'DOWN')}
    metadata = dict(status='ready', marketId=m['marketId'], conditionId='c', atUs=at-100_000,
        tokenByOutcome=m['tokenByOutcome'], rate='0', exponent='1',
        books={s: dict(tokenId=t, minShares=minimum, tickSize='.01') for s, t in m['tokenByOutcome'].items()})
    feed = dict(timeSync=dict(status='synced'), executionMetadata=metadata)
    end = at//(60*SECOND)*60*SECOND
    data = dict(rows={'1:14:3': [dict(barEndUs=end, receivedUs=end, close=100, atr=1,
                    direction='UP', flip=flip, timeframe=1)]}, five={}, ema={})
    return books, feed, data


def make_engine(path, policy='continuous', **kwargs):
    return RetryInventoryEngine(path, START, [spec()], retry_policy=policy,
        batch_id='retry-test', account_namespace='retry-test', record_observations=False, **kwargs)


def account(engine, sizing='martin11'):
    return next(a for a in engine.accounts.values() if a['sizing'] == sizing)


def tick(engine, at=NOW, **kwargs):
    books, feed, data = inputs(at, **kwargs)
    engine.tick(market(), books, feed, data, {}, at)


@pytest.mark.parametrize('step', [0, 3, 10])
@pytest.mark.parametrize('retry', ['continuous', 'resume'])
def test_full_budget_depth_recovers_at_same_step_and_only_one_fill_per_market(tmp_path, step, retry):
    e = make_engine(tmp_path, retry)
    try:
        a = account(e)
        a['step'] = step
        tick(e, size='.01')
        assert not a['pending'] and a['retryStats']['rejectedChecks'] == 1
        assert a['step'] == step and a['cash'] == '2047' and a['noFills'] == 0
        tick(e, NOW+SECOND)
        assert D(a['pending']['budget']) == 2**step
        assert a['pending']['retry']['group'] == 'continuous'
        tick(e, NOW+SECOND+300_000)
        assert a['fills'] == 1 and a['step'] == step
        tick(e, NOW+2*SECOND, flip='DOWN')
        assert a['fills'] == 1 and not a['pending'] and a['retry']['phase'] == 'filled'
    finally:
        e.close()


def test_known_zero_fill_retries_same_stake_new_book_after_one_second(tmp_path):
    e = make_engine(tmp_path)
    try:
        a = account(e)
        a['step'] = 3
        tick(e)
        tick(e, NOW+300_000, size='.01')
        assert a['noFills'] == 1 and a['retryStats']['zeroFills'] == 1
        assert a['step'] == 3 and a['cash'] == '2047' and not a['position']
        tick(e, NOW+600_000)
        assert not a['pending']
        tick(e, NOW+SECOND)
        assert a['pending']['budget'] == '8' and a['pending']['retry']['attemptNo'] == 2
        tick(e, NOW+SECOND+300_000)
        assert a['fills'] == 1 and a['retryStats']['submissions'] == 2
        assert a['retryAttribution']['continuous']['fills'] == 1
    finally:
        e.close()


@pytest.mark.parametrize('invalid', ['price', 'direction', 'clock', 'stale'])
@pytest.mark.parametrize('retry', ['continuous', 'resume'])
def test_break_ends_continuous_but_resume_rechecks_current_conditions(tmp_path, invalid, retry):
    e = make_engine(tmp_path, retry)
    try:
        a = account(e)
        tick(e, size='.01')
        at = NOW+SECOND
        books, feed, data = inputs(at)
        if invalid == 'price': books['UP']['asks'] = [['.6', '10000']]
        if invalid == 'direction': data['rows']['1:14:3'][0]['flip'] = 'DOWN'
        if invalid == 'clock': feed['timeSync']['status'] = 'stale'
        if invalid == 'stale': books['UP']['sourceUs'] -= 3*SECOND
        e.tick(market(), books, feed, data, {}, at)
        assert a['retry']['phase'] == ('ended' if retry == 'continuous' else 'paused')
        tick(e, NOW+2*SECOND)
        tick(e, NOW+2*SECOND+300_000)
        assert a['fills'] == (retry == 'resume')
        if retry == 'resume':
            assert a['position']['retry']['group'] == 'resumed'
            assert a['position']['retry']['segment'] == 2
    finally:
        e.close()


def test_no_same_snapshot_retry_and_durable_check_counters(tmp_path):
    e = make_engine(tmp_path)
    tick(e, size='.01')
    books, feed, data = inputs(NOW, size='.01')
    e.tick(market(), books, feed, data, {}, NOW+SECOND)
    a = account(e)
    assert a['retryStats']['checks'] == 2 and a['retryStats']['rejectedChecks'] == 1
    saved = deepcopy(a['retry'])
    e.close()
    resumed = make_engine(tmp_path)
    try:
        a = account(resumed)
        assert a['retry'] == saved and a['retryStats']['checks'] == 2
        resumed.tick(market(), books, feed, data, {}, NOW+SECOND)
        assert a['retryStats']['rejectedChecks'] == 1
        tick(resumed, NOW+2*SECOND)
        tick(resumed, NOW+2*SECOND+300_000)
        assert a['fills'] == 1 and a['step'] == 0
    finally:
        resumed.close()


@pytest.mark.parametrize('winner', ['UP', 'DOWN'])
def test_pending_fill_and_retry_attribution_survive_restart_and_settle_exactly_once(tmp_path, winner):
    e = make_engine(tmp_path, 'resume')
    tick(e)
    plan = deepcopy(account(e)['pending']['executionOrder'])
    e.close()
    e = make_engine(tmp_path, 'resume')
    try:
        tick(e, NOW+300_000)
        a = account(e)
        assert a['position']['executionOrder'] == plan
        at = market()['endUs']+60*SECOND
        books, feed, data = inputs(at)
        labels = {market()['marketId']: dict(winner=winner, receivedUs=at)}
        e.tick(market(), books, feed, data, labels, at)
        e.tick(market(), books, feed, data, labels, at+SECOND)
        group = a['retryAttribution']['first']
        assert a['wins'] == group['wins'] == int(winner == 'UP')
        assert a['losses'] == group['losses'] == int(winner == 'DOWN')
        assert group['pnl'] == a['pnl']
        assert group['maxLossStreak'] == int(winner == 'DOWN')
        assert D(group['maxDrawdown']) == max(D(0), -D(a['pnl']))
        assert sum(D(g['pnl']) for g in a['retryAttribution'].values()) == D(a['pnl'])
        index = PaperLedgerIndex('retry-test')
        for line in e.journal.read_text().splitlines():
            index.consume(json.loads(line))
        assert index.trades[a['id']][market()['marketId']]['retry']['group'] == 'first'
    finally:
        e.close()


@pytest.mark.parametrize('failure', ['minimum', 'cutoff', 'balance'])
def test_permanent_rejection_or_entry_deadline_stops_this_market(tmp_path, failure):
    e = make_engine(tmp_path, 'resume')
    try:
        a = account(e)
        if failure == 'balance': a['cash'] = '0'
        tick(e, minimum='5' if failure == 'minimum' else '1', size='.01' if failure == 'cutoff' else '100000')
        if failure == 'cutoff': tick(e, market()['endUs'])
        else: tick(e, NOW+SECOND)
        assert not a['pending'] and not a['position']
        assert a['retry']['phase'] == 'ended'
        assert a['retryStats']['submissions'] == 0 and a['step'] == 0
    finally:
        e.close()


def test_execution_revalidates_direction_instead_of_filling_old_signal(tmp_path):
    e = make_engine(tmp_path)
    try:
        tick(e)
        tick(e, NOW+300_000, flip='DOWN')
        a = account(e)
        assert a['retryStats']['zeroFills'] == 1 and a['retry']['phase'] == 'ended'
        assert not a['position'] and a['cash'] == '2047'
    finally:
        e.close()


@pytest.mark.parametrize('change', ['stop', 'cash'])
def test_execution_cancels_pending_order_if_account_is_no_longer_allowed(tmp_path, change):
    e = make_engine(tmp_path, 'resume')
    try:
        tick(e)
        a = account(e)
        if change == 'stop':
            a.update(stopped=True, stopReason='账户已停止')
        else:
            a['cash'] = '0'
        tick(e, NOW+300_000)
        assert not a['pending'] and not a['position'] and a['stopped']
        assert a['fills'] == a['step'] == 0
        assert a['retry']['phase'] == 'ended' and a['retryStats']['zeroFills'] == 1
    finally:
        e.close()


def test_repeated_depth_checks_are_aggregated_instead_of_writing_per_second_accounts(tmp_path):
    e = make_engine(tmp_path, 'resume')
    try:
        tick(e, size='.01')
        before = len(e.journal.read_text().splitlines())
        for i in range(1, 40):
            tick(e, NOW+i*SECOND, size='.01')
        a = account(e)
        assert a['retryStats']['checks'] == a['retryStats']['rejectedChecks'] == 40
        assert len(e.journal.read_text().splitlines()) == before
        assert a['fills'] == a['noFills'] == a['step'] == 0
    finally:
        e.close()


def test_regressing_source_cannot_trigger_another_attempt_with_fresh_receipt(tmp_path):
    e = make_engine(tmp_path)
    try:
        tick(e, size='.01')
        books, feed, data = inputs(NOW+SECOND, size='.01')
        books['UP']['sourceUs'] = NOW-1
        e.tick(market(), books, feed, data, {}, NOW+SECOND)
        assert account(e)['retryStats']['rejectedChecks'] == 1
        tick(e, NOW+2*SECOND, size='.01')
        assert account(e)['retryStats']['rejectedChecks'] == 2
    finally:
        e.close()


def test_fixed_checkpoint_retry_is_explicit_current_signal_variant_and_shared(tmp_path, monkeypatch):
    s = deepcopy(next(s for s in new_methods.REGISTRY['strategies'] if s['family'] == 'T093'))
    cp = new_methods.checkpoint_us(s, market())
    calls = []
    def evaluate(*args, **kwargs):
        calls.append((args[-1], kwargs))
        return 'UP', 'signal', dict(priceCap='.499999999999999999', signalUs=args[-1])
    monkeypatch.setattr(new_methods, 'evaluate_signal', evaluate)
    cache = SignalCache()
    engines = [RetryNewMethodEngine(tmp_path/p, START, [s], retry_policy=p, signal_cache=cache,
        batch_id=p, account_namespace=p, execution_group_id=p, record_observations=False) for p in ('continuous', 'resume')]
    try:
        for at, size in ((cp, '.01'), (cp+SECOND, '100000')):
            books, feed, _ = inputs(at, size=size)
            for e in engines:
                e.tick(market(), books, feed, {}, {}, at)
        assert len(calls) == 2  # one evaluation per time, shared by four accounts
        assert all(kwargs['continuous'] for _, kwargs in calls)
        assert all(account(e)['pending']['features']['signalUs'] == cp+SECOND for e in engines)
        text = json.dumps(build_rulebook([s], execution_profile='v2-fok-v1', retry_policy='resume'), ensure_ascii=False)
        assert '连续观察变体' in text and '固定决策时间' not in text
    finally:
        for e in engines: e.close()


def test_default_config_is_additive_and_uses_four_isolated_retry_batches_per_profile(tmp_path):
    config = Path(__file__).parents[1]/'configs/research/paper_batches_v1.json'
    payload = json.loads(config.read_text())
    previous = tmp_path/'previous.json'
    previous.write_text(json.dumps(dict(payload, batches=[b for b in payload['batches'] if not b.get('retryPolicy')])))
    old = PaperBatchManager(tmp_path/'batches', previous, START)
    old.close()
    files = {path: path.read_bytes() for path in (tmp_path/'batches').glob('*/*') if path.name in ('manifest.json', 'accounts.ndjson')}
    manager = PaperBatchManager(tmp_path/'batches', config, START)
    try:
        assert not manager.errors
        retries = [e for e in manager.engines.values() if e.public_state.get('retryPolicy')]
        for profile in ('v2-fok-v1', 'v2-fok-principal-v2'):
            group = [e for e in retries if e.profile == profile]
            assert len(group) == 4 and sum(len(e.accounts) for e in group) == 576
        for path, content in files.items():
            if path.name == 'manifest.json': assert path.read_bytes() == content
        assert len({e.fingerprint for e in retries}) == 8
        assert all(e.signal_cache is manager.retry_signals for e in retries)
        selected = retries[0].batch_id
        state = manager.state('inventory', selected)
        assert sum('comparisonAccounts' in b for b in state['batches']) == 2
        for definition in load_definitions(config):
            if not definition.get('retryPolicy'):
                assert definition in load_definitions(previous)
    finally:
        manager.close()
