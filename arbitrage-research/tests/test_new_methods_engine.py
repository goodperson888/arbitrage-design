"""Checkpoint admission, delayed full-budget execution and additive ledgers."""
from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arb_research.live.candidates.batches import PaperBatchManager, load_definitions
from arb_research.live.candidates.new_methods_engine import NewMethodEngine
from arb_research.live.candidates.new_methods_registry import REGISTRY
from arb_research.live.candidates import new_methods
from arb_research.live.candidates.rulebook import build_rulebook
from arb_research.live.strategy_export import export_strategy

SECOND = 1_000_000
START = 1_800_000_000 * SECOND


def market(start=START):
    return dict(marketId=f'm-{start}', startUs=start, endUs=start+300*SECOND,
                conditionId='test', tokenByOutcome={'UP': 'u', 'DOWN': 'd'})


def account(engine, sizing='fixed'):
    return next(a for a in engine.accounts.values() if a['sizing'] == sizing)


def books(at, price='.4', size='10000'):
    return {side: dict(sourceUs=at, receivedUs=at, asks=[[price, size]]) for side in ('UP', 'DOWN')}


def feed():
    return dict(timeSync=dict(status='synced'))


def fixture_engine(tmp_path, monkeypatch, *, delay=300, family='T093', started=START):
    spec = deepcopy(next(s for s in REGISTRY['strategies'] if s['family'] == family))
    spec['executionDelayMs'] = delay
    def signal(s, m, b, f, data, at):
        assert at == new_methods.checkpoint_us(s, m)
        return 'UP', 'signal', dict(priceCap='.499999999999999999', signalUs=at, checkpointUs=at)
    monkeypatch.setattr(new_methods, 'evaluate_signal', signal)
    engine = NewMethodEngine(tmp_path, started, [spec], execution_delay_ms=delay,
                             execution_group_id='test', batch_id=f'test-d{delay}',
                             account_namespace=f'test-d{delay}', record_observations=False,
                             stop_after_failure=True)
    return engine, spec


def snapshot(m, at, price='.4', size='10000'):
    return {'books': {m['marketId']: {side: [row] for side, row in books(at, price, size).items()}}}


@pytest.mark.parametrize('delay', [300, 1000])
def test_checkpoint_uses_available_quote_then_executes_at_variant_delay(tmp_path, monkeypatch, delay):
    engine, spec = fixture_engine(tmp_path, monkeypatch, delay=delay)
    m = market()
    cp = new_methods.checkpoint_us(spec, m)
    try:
        engine.tick(m, books(cp+50_000, '.49'), feed(), snapshot(m, cp-100_000), {}, cp+50_000)
        pending = account(engine)['pending']
        assert pending['decisionUs'] == cp and pending['dueUs'] == cp+delay*1000
        assert D(pending['decisionVwap']) == D('.4')
        due = cp+delay*1000
        engine.tick(m, books(due, '.45'), feed(), {}, {}, due)
        a = account(engine)
        assert a['fills'] == 1 and D(a['position']['vwap']) == D('.45')
        assert a['position']['actualDelayMs'] == delay
        assert a['position']['executionEvidence']['plannedDelayMs'] == delay
        assert f'delay{delay}-' in a['position']['executionEvidence']['model']
        assert D(a['position']['fee']) > 0
        at = m['endUs']+60*SECOND
        engine.tick(m, books(at), feed(), {}, {m['marketId']: dict(winner='UP', receivedUs=at)}, at)
        assert a['wins'] == 1 and a['position'] is None
        assert D(a['pnl']) == D(a['cash'])-D(2047)
        assert engine.state()['executionDelayMs'] == delay
        assert f'delay{delay}-' in engine.state()['accounts'][0]['executionModelVersion']
        events = [json.loads(row) for row in engine.journal.read_text().splitlines()]
        assert all(row['metadata']['executionDelayMs'] == delay for row in events)
        assert all(f'delay{delay}-' in row['metadata']['executionModelVersion'] for row in events)
    finally:
        engine.close()


def test_missing_checkpoint_quote_is_not_replaced_by_later_worker_book(tmp_path, monkeypatch):
    engine, spec = fixture_engine(tmp_path, monkeypatch)
    m = market()
    cp = new_methods.checkpoint_us(spec, m)
    try:
        # Only the later source/receipt exists. The evaluator's signal alone
        # cannot manufacture decision liquidity that was not actually present.
        engine.tick(m, books(cp+50_000), feed(), snapshot(m, cp+50_000), {}, cp+50_000)
        assert account(engine)['pending'] is None
        engine.tick(m, books(cp+SECOND), feed(), snapshot(m, cp+SECOND), {}, cp+SECOND)
        assert account(engine)['fills'] == 0 and account(engine)['pending'] is None
        assert account(engine)['attempted'] == [m['marketId']]
    finally:
        engine.close()


def test_execution_rejects_future_source_even_with_old_clock_tolerance(tmp_path, monkeypatch):
    engine, spec = fixture_engine(tmp_path, monkeypatch)
    m = market()
    cp = new_methods.checkpoint_us(spec, m)
    try:
        engine.tick(m, books(cp), feed(), snapshot(m, cp), {}, cp)
        due = cp+300_000
        future = books(due)
        for row in future.values():
            row.update(sourceUs=due+1000, clockUncertaintyUs=500_000)
        engine.tick(m, future, feed(), {}, {}, due)
        a = account(engine)
        assert a['fills'] == 0 and a['noFills'] == 1
        event = next(e for e in reversed(engine.recent) if e['type'] == 'NO_FILL')
        assert 'book_stale_or_future' in event['executionEvidence']['flags']
        assert event['executionEvidence']['sourceFutureToleranceMs'] == 0
    finally:
        engine.close()


def test_checkpoint_resize_once_and_execution_does_not_consume_half_price(tmp_path, monkeypatch):
    engine, spec = fixture_engine(tmp_path, monkeypatch)
    m = market()
    cp = new_methods.checkpoint_us(spec, m)
    try:
        account(engine, 'martin11')['step'] = 5
        engine.last_tick = cp-SECOND
        engine.tick(m, books(cp, size='3'), feed(), snapshot(m, cp, size='3'), {}, cp)
        assert account(engine)['pending']
        assert account(engine, 'martin11')['noFills'] == 1
        at = cp+300_000
        engine.tick(m, books(at, '.5'), feed(), {}, {}, at)
        assert account(engine)['fills'] == 0 and account(engine)['noFills'] == 1
        at = cp+SECOND
        engine.tick(m, books(at), feed(), snapshot(m, at), {}, at)
        assert all(not a['pending'] for a in engine.accounts.values())
    finally:
        engine.close()


def test_late_start_and_restart_do_not_backfill_or_rewrite_money(tmp_path, monkeypatch):
    m = market()
    engine, spec = fixture_engine(tmp_path, monkeypatch)
    cp = new_methods.checkpoint_us(spec, m)
    engine.tick(m, books(cp), feed(), snapshot(m, cp), {}, cp)
    engine.tick(m, books(cp+300_000), feed(), {}, {}, cp+300_000)
    money = {a['id']: (a['cash'], a['fills']) for a in engine.accounts.values()}
    engine.close()
    original = engine.journal.read_bytes()
    restarted, _ = fixture_engine(tmp_path, monkeypatch, started=cp+SECOND)
    try:
        restarted.tick(m, books(cp+SECOND), feed(), snapshot(m, cp), {}, cp+SECOND)
        assert {a['id']: (a['cash'], a['fills']) for a in restarted.accounts.values()} == money
        assert restarted.journal.read_bytes().startswith(original)
    finally:
        restarted.close()
    late, _ = fixture_engine(tmp_path/'late', monkeypatch, started=cp+SECOND)
    try:
        late.tick(m, books(cp+SECOND), feed(), snapshot(m, cp), {}, cp+SECOND)
        assert all(a['pending'] is None for a in late.accounts.values())
    finally:
        late.close()


def test_sequence_freezes_account_availability_and_waits_first_liquid_second(tmp_path, monkeypatch):
    engine, spec = fixture_engine(tmp_path, monkeypatch, family='T092')
    m = market()
    cp = new_methods.checkpoint_us(spec, m)
    a = account(engine, 'martin11')
    a['availableUs'] = cp+SECOND
    try:
        engine.tick(m, books(cp, size='.01'), feed(), {}, {}, cp)
        engine.tick(m, books(cp+SECOND), feed(), {}, {}, cp+SECOND)
        assert account(engine)['pending']
        assert a['pending'] is None
        # Actual execution remains before the end-60s boundary.
        pending = account(engine)['pending']
        pending['dueUs'] = m['endUs']-60*SECOND
        engine._execute(account(engine), m, books(pending['dueUs']), feed(), pending['dueUs'])
        assert account(engine)['fills'] == 0
        assert '60秒' in engine.reasons[account(engine)['id']]
    finally:
        engine.close()


def test_sequence_waits_for_current_martin_budget_not_fixed_1u_probe(tmp_path, monkeypatch):
    engine, spec = fixture_engine(tmp_path, monkeypatch, family='T092')
    m = market()
    cp = new_methods.checkpoint_us(spec, m)
    a = account(engine, 'martin11')
    a['step'] = 5
    try:
        engine.tick(m, books(cp, size='3'), feed(), {}, {}, cp)
        assert account(engine)['pending'] and a['pending'] is None
        assert a['attempted'] == []
        at = cp+SECOND
        engine.tick(m, books(at), feed(), {}, {}, at)
        assert a['pending']['budget'] == '32'
        assert a['pending']['decisionUs'] == at
    finally:
        engine.close()


def test_shipped_catalog_creates_two_isolated_63_rule_variants(tmp_path):
    path = tmp_path/'batches.json'
    path.write_text(json.dumps(dict(schemaVersion=1, batches=[dict(
        id='new-test', label='新方法', enabled=True, definitionVersion='new-methods-v1',
        catalog='new-methods-v1', executionDelaysMs=[300, 1000])])), encoding='utf-8')
    definitions = load_definitions(path)
    assert [len(d['strategies']) for d in definitions] == [63, 63]
    manager = PaperBatchManager(tmp_path/'cohorts', path, START)
    try:
        assert not manager.errors and len(manager.engines) == 2
        states = manager.state()['batches']
        assert all(len(s['accounts']) == 126 for s in states)
        assert len({s['fingerprint'] for s in states}) == 2
        assert len({a['id'] for s in states for a in s['accounts']}) == 252
        assert all(s['exportSupported'] is False for s in states)
        for state in states:
            book = build_rulebook(state['definitions'])
            assert len(book['rules']) == 63
            assert str(state['executionDelayMs'])+'毫秒' in book['execution'][1]['text']
            assert '固定检查点' in book['execution'][2]['text']
            with pytest.raises(ValueError, match='实盘适配'):
                export_strategy({'paperBatches': {'batches': states}}, state['batchId'], 'H092-01', 'fixed')
        assert len(manager.combination_sources()) == 2
        assert all(f'delay{d["executionDelayMs"]}-' in d['executionModelVersion'] for d in definitions)
        assert not (tmp_path/'inventory-v1').exists()
        assert not list((tmp_path/'cohorts').glob('*/observations'))
    finally:
        manager.close()


def test_feature_failure_pauses_admission_but_keeps_official_settlement(tmp_path):
    path = tmp_path/'batches.json'
    path.write_text(json.dumps(dict(schemaVersion=1, batches=[dict(
        id='new-test', label='新方法', enabled=True, definitionVersion='new-methods-v1',
        catalog='new-methods-v1', executionDelaysMs=[300])])), encoding='utf-8')
    manager = PaperBatchManager(tmp_path/'cohorts', path, START)
    engine = next(iter(manager.engines.values()))
    a = account(engine)
    m = market()
    a['position'] = dict(market=m, side='UP', quantity='2', cost='1')
    a['cash'] = '2046'
    manager.errors['new-method-features'] = 'synthetic feature failure'
    at = m['endUs']+60*SECOND
    try:
        manager.tick(m, books(at), feed(), {}, {m['marketId']: dict(winner='UP', receivedUs=at)}, at)
        assert a['position'] is None and a['wins'] == 1 and a['pnl'] == '1'
        assert a['cash'] == '2048' and engine.failure is None
        assert all(not other['pending'] for other in engine.accounts.values())
        assert engine.public_state['runtimeError'] == 'synthetic feature failure'
    finally:
        manager.close()
