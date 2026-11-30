import pytest

from arb_research.evaluation.round_cycles import ROUND, SECOND, trigger
from arb_research.evaluation.streak_follow import streak_follow_trigger
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from tests.test_round_cycles import case, tape


@pytest.mark.parametrize('k', (2, 3))
@pytest.mark.parametrize('side', ('UP', 'DOWN'))
@pytest.mark.parametrize('source', ('binance_closed', 'official'))
def test_first_exact_threshold_follows_direction(k, side, source):
    c = case(0, runLength=k, previousWinner=side, proxyPreviousSide=side,
             proxyRunLengthCapped5=k)
    bars = {c['startUs']-(k+1)*ROUND: {'open': 10, 'close': 9 if side == 'UP' else 11}}
    s = streak_follow_trigger(c, f'F{k}', source, bars)
    assert s['side'] == s['referenceSide'] == side
    assert s['readyUs'] >= c['startUs']


@pytest.mark.parametrize('k', (2, 3))
@pytest.mark.parametrize('source', ('binance_closed', 'official'))
def test_continuing_same_run_does_not_repeat_entry(k, source):
    c = case(0, runLength=k+1, proxyRunLengthCapped5=k+1)
    bars = {c['startUs']-(k+1)*ROUND: {'open': 10, 'close': 9}}
    assert streak_follow_trigger(c, f'F{k}', source, bars) is None


def test_missing_opposite_boundary_is_not_a_new_run():
    c = case(0)
    assert streak_follow_trigger(c, 'F2', 'binance_closed', {}) is None


def test_delayed_official_boundary_cannot_trigger_early():
    c = case(0)
    availability = list(c['historyAvailabilityUs'])
    availability[2] = c['endUs']+SECOND
    c['historyAvailabilityUs'] = availability
    assert streak_follow_trigger(c, 'F2', 'official', {})['readyUs'] > c['endUs']


def test_f1_control_is_unchanged():
    c = case(0, runLength=1, proxyRunLengthCapped5=1)
    bars = {c['startUs']-2*ROUND: {'open': 10, 'close': 9}}
    for source in ('binance_closed', 'official'):
        assert streak_follow_trigger(c, 'F1', source, bars) == trigger(c, 'F1', source, bars)


def test_f2_loss_waits_fresh_trigger_instead_of_buying_following_same_run():
    a = OpportunityMartingaleAccount()
    for i in range(5):
        c = case(i, 'UP' if i == 4 else 'DOWN', runLength=2 if i in (0, 4) else 3,
                 proxyRunLengthCapped5=2 if i in (0, 4) else 3)
        bars = {c['startUs']-3*ROUND: {'open': 10, 'close': 9}}
        s = streak_follow_trigger(c, 'F2', 'binance_closed', bars)
        a.process(c, s, tape(c))
    a.finish()
    assert [t['marketId'] for t in a.ledger] == ['0', '4']
    assert [t['side'] for t in a.ledger] == ['UP', 'UP']
    assert [t['budget'] for t in a.ledger] == [1., 2.]


def test_invalid_rule():
    with pytest.raises(ValueError):
        streak_follow_trigger(case(0), 'F4', 'binance_closed', {})
