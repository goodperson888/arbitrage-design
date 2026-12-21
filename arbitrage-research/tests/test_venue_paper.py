"""Independent execution cohorts preserve old money and no-fill progression."""
from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path

import pytest

from arb_research.live.candidates.batches import PaperBatchManager, load_definitions
from arb_research.live.candidates.inventory import InventoryEngine, REGISTRY, FINGERPRINT
from arb_research.live.candidates.venue_engine import VenueInventoryEngine, VenueNewMethodEngine
from arb_research.live.candidates.rulebook import build_rulebook
from arb_research.live.strategy_export import export_strategy
from arb_research.portable_strategy.bundle import BundleValidationError
from arb_research.live.candidates import new_methods
from arb_research.live.state_views import project_state

SECOND = 1_000_000
START = 1_800_000_000 * SECOND
NOW = START + 122 * SECOND


def spec():
    row = deepcopy(next(s for s in REGISTRY['strategies'] if s['id'] == 'T070_S1'))
    row['gapReset'] = False
    return row


def market(start=START):
    return dict(marketId=f'm-{start}', conditionId='c', startUs=start, endUs=start+300*SECOND,
                tokenByOutcome=dict(UP='u', DOWN='d'))


def inputs(at, *, m=None, minimum='1', rate='.05', tick='.01', price='.4', size='100000'):
    m = m or market()
    books = {s: dict(asks=[[price, size]], sourceUs=at, receivedUs=at) for s in ('UP', 'DOWN')}
    metadata = dict(status='ready', marketId=m['marketId'], conditionId=m['conditionId'],
        tokenByOutcome=m['tokenByOutcome'], atUs=at-100_000, rate=rate, exponent='1',
        books={s: dict(tokenId=t, minShares=minimum, tickSize=tick) for s, t in m['tokenByOutcome'].items()})
    feed = dict(timeSync=dict(status='synced'), executionMetadata=metadata,
                spot=dict(price=101, sourceUs=at, receivedUs=at))
    end = at // (60*SECOND) * 60*SECOND
    data = dict(rows={'1:14:3': [dict(barEndUs=end, receivedUs=end, close=100, atr=1,
                                    direction='UP', flip='UP', timeframe=1)]}, five={}, ema={})
    return books, feed, data


def tick(engine, at=NOW, *, m=None, **kwargs):
    books, feed, data = inputs(at, m=m, **kwargs)
    engine.tick(m or market(), books, feed, data, {}, at)


def account(engine, sizing='martin11'):
    return next(a for a in engine.accounts.values() if a['sizing'] == sizing)


def engine_at(path, **kwargs):
    return VenueInventoryEngine(path, START, [spec()], batch_id='v2-test',
                                account_namespace='v2-test', record_observations=False, **kwargs)


@pytest.mark.parametrize('step', [0, 3, 10])
@pytest.mark.parametrize('failure', ['minimum', 'depth', 'metadata', 'changed_fee', 'changed_tick', 'late'])
def test_zero_fill_keeps_stake_cash_and_win_loss_at_first_fourth_eleventh_level(tmp_path, step, failure):
    engine = engine_at(tmp_path)
    try:
        a = account(engine)
        a['step'] = step
        before = {k: a[k] for k in ('cash', 'spent', 'fees', 'wins', 'losses', 'step', 'cyclePnl', 'cycleTrades')}
        tick(engine, minimum='100000' if failure == 'minimum' else '1')
        if failure != 'minimum':
            at = NOW + (1_400_000 if failure == 'late' else 300_000)
            books, feed, data = inputs(at)
            if failure == 'depth': books['UP']['asks'] = [['.4', '.01'], ['.51', '100000']]
            if failure == 'metadata': feed['executionMetadata'] = dict(status='failed')
            if failure == 'changed_fee': feed['executionMetadata']['rate'] = '.07'
            if failure == 'changed_tick': feed['executionMetadata']['books']['UP']['tickSize'] = '.001'
            engine.tick(market(), books, feed, data, {}, at)
        assert a['pending'] is None and a['position'] is None and a['noFills'] == 1
        assert {k: a[k] for k in before} == before
        assert a['lastExecutionRejection']['stepBefore'] == a['lastExecutionRejection']['stepAfter'] == step
        tick(engine, NOW+2*SECOND)
        assert a['noFills'] == 1 and not a['pending']  # Same opportunity is never replenished.
    finally:
        engine.close()


def test_fill_uses_signed_shares_preserves_budget_leftover_and_has_correct_fee_model(tmp_path):
    engine = engine_at(tmp_path)
    try:
        tick(engine, rate='0')
        plan = deepcopy(account(engine)['pending']['executionOrder'])
        tick(engine, NOW+300_000, rate='0', price='.45')
        a = account(engine)
        assert a['position']['quantity'] == plan['shares']
        assert D(a['position']['cost']) == D(plan['shares'])*D('.45')
        assert D(a['position']['unspentBudget']) > 0
        assert D(a['cash']) == D(2047)-D(a['position']['cost'])
        assert a['step'] == a['wins'] == a['losses'] == 0
        assert a['position']['executionEvidence']['model'] == 'v2-fok-v1-delay300'
        state = engine.state()
        assert state['executionPolicy']['depthUsagePct'] == 100
        assert state['accounts'][0]['feeModelVersion'] == 'market-rate-exponent-v1'
        assert state['executionPolicy']['additionalSlippageLimit'] is None
        at = market()['endUs'] + 60*SECOND
        books, feed, data = inputs(at)
        engine.tick(market(), books, feed, data, {market()['marketId']: dict(winner='UP', receivedUs=at)}, at)
        assert a['wins'] == 1 and D(a['pnl']) == D(plan['shares'])-D(plan['shares'])*D('.45')
        rows = [json.loads(row) for row in engine.journal.read_text().splitlines()]
        assert all(r['metadata']['feeModelVersion'] == 'market-rate-exponent-v1' for r in rows)
    finally:
        engine.close()


def test_new_checkpoint_plan_uses_checkpoint_book_and_then_delayed_book(tmp_path, monkeypatch):
    s = deepcopy(next(s for s in new_methods.REGISTRY['strategies'] if s['family'] == 'T093'))
    cp = new_methods.checkpoint_us(s, market())
    monkeypatch.setattr(new_methods, 'evaluate_signal', lambda *args: ('UP', 'signal', dict(priceCap='.499999999999999999')))
    engine = VenueNewMethodEngine(tmp_path, START, [s], account_namespace='new-v2',
                                  batch_id='new-v2', execution_group_id='new-v2', record_observations=False)
    try:
        books, feed, _ = inputs(cp+50_000, price='.49')
        feed['executionMetadata']['atUs'] = cp-100_000
        checkpoint_books, _, _ = inputs(cp-100_000, price='.4')
        data = dict(books={market()['marketId']: {side: [b] for side, b in checkpoint_books.items()}})
        engine.tick(market(), books, feed, data, {}, cp+50_000)
        p = account(engine)['pending']
        assert p['decisionUs'] == cp and D(p['executionOrder']['quote']['vwap']) == D('.4')
        assert p['executionOrder']['cap'] == '0.49'
        books, feed, _ = inputs(cp+300_000, price='.45')
        engine.tick(market(), books, feed, {}, {}, cp+300_000)
        assert account(engine)['fills'] == 1
        assert D(account(engine)['position']['vwap']) == D('.45')
    finally:
        engine.close()


def test_pending_and_rejection_survive_restart_with_same_signed_size_and_stake(tmp_path):
    engine = engine_at(tmp_path)
    a = account(engine)
    a['step'] = 3
    tick(engine)
    saved = deepcopy(a['pending'])
    engine.close()
    resumed = engine_at(tmp_path)
    try:
        a = account(resumed)
        assert a['pending'] == saved and a['step'] == 3
        tick(resumed, NOW+300_000, size='.01')
        assert a['step'] == 3 and a['noFills'] == 1 and not a['position']
    finally:
        resumed.close()


def test_new_profiles_leave_frozen_ledger_and_registry_fingerprint_unchanged(tmp_path):
    old = InventoryEngine(tmp_path/'old', START, [spec()], record_observations=False)
    old.close()
    before = (tmp_path/'old/accounts.ndjson').read_bytes()
    original_registry = json.dumps(REGISTRY, sort_keys=True)
    new = engine_at(tmp_path/'new')
    try:
        tick(new)
        assert old.fingerprint != new.fingerprint
        assert (tmp_path/'old/accounts.ndjson').read_bytes() == before
        assert json.dumps(REGISTRY, sort_keys=True) == original_registry
        rules = build_rulebook([spec()], execution_profile='v2-fok-v1')
        text = json.dumps(rules, ensure_ascii=False)
        assert '最小份额' in text and '不推进倍投档位' in text and '不加80%余量' in text
    finally:
        new.close()


def test_default_config_starts_separate_81_and_63_signal_cohorts_and_keeps_old_manifests(tmp_path):
    path = Path(__file__).parents[1]/'configs/research/paper_batches_v1.json'
    definitions = load_definitions(path)
    old_definitions = [d for d in definitions if not d.get('executionProfile')]
    old_config = tmp_path/'old.json'
    config = json.loads(path.read_text())
    config['batches'] = [b for b in config['batches'] if not b.get('executionProfile')]
    old_config.write_text(json.dumps(config))
    first = PaperBatchManager(tmp_path/'batches', old_config, START)
    first.close()
    manifests = {d['batchId']: (tmp_path/'batches'/d['batchId']/'manifest.json').read_bytes() for d in old_definitions}
    manager = PaperBatchManager(tmp_path/'batches', path, START+SECOND)
    try:
        assert not manager.errors and manager.needs_execution_metadata
        aligned = [e for e in manager.engines.values() if e.public_state.get('executionProfile') and not e.public_state.get('retryPolicy')]
        for profile in ('v2-fok-v1', 'v2-fok-principal-v2'):
            group = [e for e in aligned if e.profile == profile]
            assert [len(e.specs) for e in group] == [81, 63]
            assert sum(len(e.accounts) for e in group) == 288
        assert len({e.fingerprint for e in aligned}) == 4
        for key, content in manifests.items():
            assert (tmp_path/'batches'/key/'manifest.json').read_bytes() == content
        state = dict(paperBatches=manager.state())
        source = aligned[0].batch_id
        projected = project_state(state, 'overview')
        assert next(b for b in projected['paperBatches']['batches'] if b['batchId'] == source)['executionProfile'] == 'v2-fok-v1'
        with pytest.raises(BundleValidationError, match='原策略批次'):
            export_strategy(state, source, 'T073_A5', 'fixed')
    finally:
        manager.close()
