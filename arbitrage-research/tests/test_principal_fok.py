"""Offline principal-only cohorts: no production books, orders, or V2 imports."""
from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arb_research.execution import principal_fok as principal, venue_fok as strict
from arb_research.live.book_audit_replay import Book, _candidate_execution
from arb_research.live.candidates import new_methods
from arb_research.live.candidates.retry_engine import RetryInventoryEngine
from arb_research.live.candidates.rulebook import build_rulebook
from arb_research.live.candidates.venue_engine import VenueInventoryEngine, VenueNewMethodEngine
from .test_venue_paper import NOW, START, SECOND, REGISTRY, inputs, account, market, spec, tick

RULES = dict(tickSize='.01', minShares='5', rate='.05', exponent='1', orderType='FOK')
MODES = [None, 'continuous', 'resume']


def engine_at(path, retry=None, rule=None, *, profile=principal.PROFILE):
    cls = RetryInventoryEngine if retry else VenueInventoryEngine
    options = dict(retry_policy=retry) if retry else {}
    return cls(path, START, [rule or spec()], batch_id='fixture', account_namespace='fixture',
               execution_profile=profile, record_observations=False, **options)


@pytest.mark.parametrize('rung,amount,shares,warning', [(1,'1.06','2',True), (2,'2.11','4',True),
                                                       (4,'4.21','8',False), (1024,'1075.21','2048',False)])
def test_amount_and_reserve(rung, amount, shares, warning):
    order = principal.encode(rung, '.50', RULES)
    assert order['budget'] == amount and order['minimumWarning'] is warning
    assert D(order['shares']) == D(shares) and order['makerAmount'] == str(rung*1_000_000)
    assert D(order['feeReserve']) == D(amount)-rung
    assert principal.encode(rung, '.50', dict(RULES, rate='0'))['feeReserve'] == '0'


def test_precision_and_amount_floor():
    assert principal.fee_ratio(D('.50'), D('.05'), D(2)) > D('.05')*D('.5')**3
    order = principal.encode('1.009', '.49999999', dict(RULES, tickSize='.005'))
    assert order['cap'] == '0.495' and order['shares'] == '2.02020' and order['principal'] == '1.00'
    with pytest.raises(strict.OrderRejected) as exc:
        principal.encode('.999', '.50', RULES)
    assert exc.value.code == 'minimum_principal'
    with pytest.raises(strict.OrderRejected):
        principal.encode(1, '.50', dict(RULES, tickSize='.03'))


@pytest.mark.parametrize('retry', MODES)
def test_a7_15m_ema_first_rung_with_five_share_minimum(tmp_path, retry):
    rule = next(s for s in REGISTRY['strategies'] if s['id'] == 'T073_A7_15m-E')
    def sample(engine, at):
        books, feed, data = inputs(at, minimum='5', price='.50' if at <= NOW else '.40')
        feed['opens'] = {str(START): dict(price=100, receivedUs=START)}
        feed['spot']['price'] = 100 if at < NOW else 102
        data['ema'] = {'15': [dict(barEndUs=START, receivedUs=START, timeframe=15, direction='UP')]}
        engine.tick(market(), books, feed, data, {}, at)
    old = engine_at(tmp_path/'strict', retry, rule, profile=strict.PROFILE)
    new = engine_at(tmp_path/'principal', retry, rule)
    try:
        assert old.fingerprint != new.fingerprint and old.opportunity_group != new.opportunity_group
        for engine in [old, new]:
            for i in range(-60, 1, 5):
                sample(engine, NOW+i*SECOND)
        for a in old.accounts.values():
            assert a['fills'] == 0 and a['step'] == 0 and not a['pending']
            assert a['lastExecutionRejection']['code'] == 'minimum_shares'
            assert '1.9400' in a['lastExecutionRejection']['reason']
        before = old.journal.read_bytes()
        for a in new.accounts.values():
            assert a['pending']['budget'] == '1.06' and a['pending']['nominalAmount'] == '1'
            assert a['pending']['executionOrder']['shares'] == '2.0000'
            assert D(a['cash']) == 2047
        sample(new, NOW+299_999)
        assert not account(new)['fills']
        sample(new, NOW+300_000)
        assert {a['sizing'] for a in new.accounts.values()} == {'fixed', 'martin11'}
        for a in new.public_state['accounts']:
            assert a['fills'] == a['conditionalFills'] == 1 and '条件模拟成交' in a['reason']
            assert D(a['cash']) == D('2046.176') and D(a['fees']) == D('.024')
            assert a['position']['executionOrder']['minimumWarning']
        assert old.journal.read_bytes() == before
        rules = build_rulebook([rule], execution_profile=principal.PROFILE, retry_policy=retry)
        assert '低于盘口最小份额仅作条件模拟' in str(rules) and '不保证覆盖' in str(rules)
    finally:
        old.close()
        new.close()


@pytest.mark.parametrize('retry', MODES)
def test_does_not_skip_theoretical_probe_or_charge_twice(tmp_path, retry):
    engine = engine_at(tmp_path, retry)
    try:
        tick(engine, minimum='5', size='2')  # encoded 2 shares fit; theoretical 1U does not
        a = account(engine)
        assert not a['pending'] and not a['fills']
        tick(engine, NOW+SECOND, minimum='5', size='3')
        assert a['pending']['budget'] == '1.06'
        tick(engine, NOW+1_300_000, minimum='5', size='1.99')
        assert a['noFills'] == 1 and a['step'] == 0 and D(a['cash']) == 2047
        assert a['lastExecutionRejection']['code'] == 'fok_not_filled'
        tick(engine, NOW+1_999_999, minimum='5')
        assert not a['pending']
        tick(engine, NOW+2*SECOND, minimum='5')
        if retry:
            assert a['pending']['budget'] == '1.06' and a['pending']['retry']['attemptNo'] == 2
        tick(engine, NOW+2_300_000, minimum='5', size='2')
        assert a['fills'] == int(bool(retry))
        assert D(a['cash']) == (D('2046.176') if retry else 2047)
    finally:
        engine.close()


@pytest.mark.parametrize('retry', MODES)
def test_reserve_does_not_top_up_account(tmp_path, retry):
    engine = engine_at(tmp_path, retry)
    try:
        a = account(engine)
        a['cash'] = '1.05'
        tick(engine, minimum='5')
        assert a['stopped'] and not a['pending'] and not a['fills']
        assert a['cash'] == '1.05' and a['lastExecutionRejection']['code'] == 'reserve_balance'
        if retry:
            assert a['retry']['phase'] == 'ended' and not a['retryStats']['submissions']
    finally:
        engine.close()


@pytest.mark.parametrize('cause', ['late', 'future', 'stale', 'fee', 'minimum', 'clock', 'missing', 'warning', 'rung', 'metadata'])
def test_never_fill_without_fresh_evidence(tmp_path, cause):
    e = engine_at(tmp_path)
    try:
        tick(e, minimum='5')
        a = account(e)
        now = NOW + (1_300_001 if cause == 'late' else 300_000)
        books, feed, data = inputs(now, minimum='6' if cause == 'minimum' else '5', rate='.07' if cause == 'fee' else '.05')
        if cause in ('stale', 'future'):
            books['UP'].update(sourceUs=now + (1 if cause == 'future' else -2_000_001), clockUncertaintyUs=10_000)
        if cause == 'clock':
            feed['timeSync']['status'] = 'stale'
        if cause == 'missing':
            del a['pending']['strategyCap']
        if cause == 'warning':
            a['pending']['executionOrder']['minimumWarning'] = False
        if cause == 'metadata':
            del a['pending']['executionMetadata']
        if cause == 'rung':
            a['step'] = 1
        e.tick(market(), books, feed, data, {}, now)
        assert not e.failure and not a['fills'] and not a['pending'] and a['noFills'] == 1
        assert D(a['cash']) == 2047
    finally:
        e.close()


def test_future_decision_book_never_creates_probe(tmp_path):
    e = engine_at(tmp_path)
    try:
        books, feed, data = inputs(NOW)
        books['UP'].update(sourceUs=NOW+1, clockUncertaintyUs=10_000)
        e.tick(market(), books, feed, data, {}, NOW)
        assert not e.probes and not account(e)['pending']
    finally:
        e.close()


def test_persisted_pending_and_offline_replay_require_intact_plan(tmp_path):
    e = engine_at(tmp_path)
    tick(e, minimum='5')
    saved = deepcopy(account(e)['pending'])
    e.close()
    e = engine_at(tmp_path)
    try:
        assert account(e)['pending'] == saved
        at = NOW+300_000
        tick(e, at, minimum='5', size='2')
        rows = [json.loads(line) for line in e.journal.read_text().splitlines()]
        row = next(r for r in rows if r['type'] == 'FILLED')
        order = dict(row=row, family='batches/fixture', fingerprint=e.fingerprint,
                     validatedBatchExecutionFingerprint=e.fingerprint, validatedBatchProfile=principal.PROFILE,
                     outcome='UP', decisionUs=NOW, executionUs=at)
        book = Book(levels={('ASK', D('.4')): D(2)}, source=at, updated=at)
        result, reasons = _candidate_execution(order, book)
        assert not reasons and result['fillable'] and result['fill']['cost'] == row['cost']
        row['account']['position']['executionOrder']['minimumWarning'] = False
        assert _candidate_execution(order, book) == (None, ['fok_order_or_metadata_evidence_invalid'])
        order.update(validatedBatchProfile=strict.PROFILE)
        assert _candidate_execution(order, book) == (None, ['batch_execution_model_or_manifest_unverified'])
    finally:
        e.close()


@pytest.mark.parametrize('late_metadata', [False, True])
def test_dynamic_cap_uses_only_checkpoint_quotes(tmp_path, monkeypatch, late_metadata):
    rule = deepcopy(next(s for s in new_methods.REGISTRY['strategies'] if s['family'] == 'T093'))
    cp = new_methods.checkpoint_us(rule, market())
    monkeypatch.setattr(new_methods, 'evaluate_signal', lambda *args: ('UP', 'signal', dict(priceCap='.499999999999999999')))
    e = VenueNewMethodEngine(tmp_path, START, [rule], account_namespace='fixture', batch_id='fixture',
        execution_group_id='fixture', execution_profile=principal.PROFILE, record_observations=False)
    try:
        books, feed, _ = inputs(cp+50_000, minimum='5', price='.49')
        feed['executionMetadata']['atUs'] = cp + (1 if late_metadata else -100_000)
        checkpoint_books, _, _ = inputs(cp-100_000, price='.4')
        data = dict(books={market()['marketId']: {side: [b] for side, b in checkpoint_books.items()}})
        e.tick(market(), books, feed, data, {}, cp+50_000)
        a = account(e)
        if late_metadata:
            assert not a['pending'] and a['lastExecutionRejection']['code'] == 'metadata_stale'
        else:
            assert a['pending']['decisionUs'] == cp and D(a['pending']['decisionVwap']) == D('.4')
            assert a['pending']['executionOrder']['cap'] == '0.49'
        tick(e, cp+300_000, minimum='5', price='.45')
        assert a['fills'] == int(not late_metadata)
        if not late_metadata:
            assert D(a['position']['vwap']) == D('.45') and a['conditionalFills'] == 1
    finally:
        e.close()


def test_first_probe_failure_explains_stale_parameters_not_depth(tmp_path):
    e = engine_at(tmp_path)
    try:
        books, feed, data = inputs(NOW)
        feed['executionMetadata']['atUs'] = NOW-30*SECOND-1
        e.tick(market(), books, feed, data, {}, NOW)
        assert '执行参数超过30秒' in e.reasons[account(e)['id']]
        tick(e, NOW+SECOND, minimum='5')
        assert account(e)['pending']['nominalAmount'] == '1'
    finally:
        e.close()


@pytest.mark.parametrize('retry', ['continuous', 'resume'])
def test_retry_new_methods_break_is_not_a_late_first_fill(tmp_path, monkeypatch, retry):
    from arb_research.live.candidates.retry_engine import RetryNewMethodEngine
    rule = next(s for s in new_methods.REGISTRY['strategies'] if s['family'] == 'T093')
    cp = new_methods.checkpoint_us(rule, market())
    monkeypatch.setattr(new_methods, 'evaluate_signal', lambda *args, **kw: ('UP', 'signal', dict(priceCap='.497')))
    e = RetryNewMethodEngine(tmp_path, START, [rule], account_namespace='fixture', batch_id='fixture',
        execution_group_id='fixture', retry_policy=retry, execution_profile=principal.PROFILE, record_observations=False)
    try:
        tick(e, cp, minimum='5', size='1')
        tick(e, cp+SECOND, minimum='5', price='.60')
        tick(e, cp+2*SECOND, minimum='5')
        tick(e, cp+2_300_000, minimum='5')
        a = account(e)
        if retry == 'continuous':
            assert a['retry']['phase'] == 'ended' and not a['fills']
        else:
            assert a['conditionalFills'] == a['fills'] == 1 and a['position']['retry']['group'] == 'resumed'
            assert a['position']['cap'] == '0.49' and a['position']['budget'] == '1.06'
    finally:
        e.close()


def test_conditional_trade_remains_marked_after_settlement_and_next_rung(tmp_path):
    from arb_research.live.paper_analytics import PaperLedgerIndex
    e = engine_at(tmp_path)
    try:
        tick(e, minimum='5')
        tick(e, NOW+300_000, minimum='5')
        now = START+360*SECOND
        next_market = market(START+300*SECOND)
        books, feed, data = inputs(now, m=next_market, minimum='5')
        e.tick(next_market, books, feed, data, {market()['marketId']:dict(receivedUs=now, winner='DOWN')}, now)
        a = account(e)
        assert a['step'] == 1 and a['losses'] == 1 and D(a['pnl']) == D('-.824')
        assert a['pending']['budget'] == '2.11' and account(e, 'fixed')['pending']['budget'] == '1.06'
        index = PaperLedgerIndex('fixture')
        for line in e.journal.read_text().splitlines():
            index.consume(json.loads(line))
        view = index.derived(a['id'])
        assert view['trades'][0]['principalPlan'] == dict(principal='1.00', feeReserve='0.06', budget='1.06', minimumWarning=True)
        assert view['metrics']['pnl'] == pytest.approx(-.824)
    finally:
        e.close()
