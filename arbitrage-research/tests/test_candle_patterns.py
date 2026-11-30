import pytest

from arb_research.evaluation.candle_patterns import pattern_trigger, body_fraction
from arb_research.evaluation.round_cycles import CycleAccount, SECOND, ROUND
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from tests.test_round_cycles import case, tape


def candles(c, old=(11, 9, 8, 12), latest=(9, 11, 8, 12)):
    result = {}
    for i, values in ((2, old), (1, latest)):
        o, close, low, high = values
        t = c['startUs'] - i * ROUND
        result[t] = dict(open_us=t, end_us=t+ROUND, open=o, close=close, low=low, high=high)
    return result


@pytest.mark.parametrize('old,latest,side', [((11,9,8,12),(9,11,8,12),'UP'),
                                          ((9,11,8,12),(12,8,7,13),'DOWN')])
def test_engulfing_body_inclusive_and_direction(old, latest, side):
    c = case(0)
    signal = pattern_trigger(c, 'EG', candles(c, old, latest), 5)
    assert signal['side'] == signal['referenceSide'] == side
    assert signal['readyUs'] == c['startUs']+5*SECOND
    assert signal['signalEndUs'] == c['startUs']


@pytest.mark.parametrize('latest', [(9.1,11,8,12),(9,10.9,8,12),(11,9,8,12),(10,10,8,12)])
def test_wicks_or_partial_body_or_same_direction_are_not_engulfing(latest):
    c = case(0)
    assert pattern_trigger(c, 'EG', candles(c, latest=latest)) is None


@pytest.mark.parametrize('close,rule,side', [(10.1,'D10','DOWN'),(9.9,'D10','UP'),
                                         (10.2,'D20','DOWN'),(9.8,'D20','UP')])
def test_doji_threshold_and_contrarian_direction(close, rule, side):
    c = case(0)
    assert pattern_trigger(c, rule, candles(c, latest=(10,close,9.5,10.5)))['side'] == side


def test_doji_neutral_flat_and_over_threshold_excluded():
    c = case(0)
    for latest in ((10,10,9,11),(10,10,10,10),(10,10.101,9.5,10.5)):
        assert pattern_trigger(c, 'D10', candles(c, latest=latest)) is None
    assert body_fraction(dict(open=10,close=10,low=10,high=10)) is None
    assert pattern_trigger(c, 'D20', candles(c, latest=(10,10.15,9.5,10.5)))


@pytest.mark.parametrize('old,expected', [((9.8,10,9,11),True),((10,9.8,9,11),False),
                                        ((10,10,9,11),False)])
def test_same_direction_variant(old, expected):
    c = case(0)
    bars = candles(c, old, (10,10.1,9,11))
    assert bool(pattern_trigger(c, 'DS10', bars)) == expected


def test_missing_and_nonadjacent_candles_never_bridge_or_use_future_bar():
    c = case(0)
    bars = candles(c, latest=(10,10.1,9,11))
    del bars[c['startUs']-2*ROUND]
    assert pattern_trigger(c, 'D10', bars)
    assert pattern_trigger(c, 'DS10', bars) is None
    assert pattern_trigger(c, 'EG', bars) is None
    bars[c['startUs']-ROUND]['end_us'] -= SECOND
    assert pattern_trigger(c, 'D10', bars) is None
    assert pattern_trigger(c, 'D10', {c['startUs']: bars[c['startUs']-ROUND]}) is None


def test_persistent_doji_keeps_side_until_win_then_waits_fresh_signal():
    a = CycleAccount('R2', 'martin11', 2047.)
    for i, winner in enumerate(('UP','UP','DOWN','DOWN')):
        c = case(i, winner)
        bars = candles(c, latest=(10,10.1,9,11))
        sig = pattern_trigger(c, 'D10', bars) if i == 0 else None
        a.process(c, sig, tape(c))
    r = a.finish()
    assert [t['side'] for t in a.ledger] == ['DOWN']*3
    assert [t['budget'] for t in a.ledger] == [1,2,4]
    assert r['firstWinCycles'] == 1


def test_engulfing_one_attempt_then_next_fresh_signal_doubles_and_can_change_side():
    a = OpportunityMartingaleAccount('martin11', 2047.)
    for i, winner in enumerate(('DOWN','UP','DOWN')):
        c = case(i, winner)
        bars = candles(c) if i == 0 else candles(c, (9,11,8,12), (12,8,7,13))
        a.process(c, pattern_trigger(c, 'EG', bars) if i in (0,2) else None, tape(c))
    a.finish()
    assert [t['side'] for t in a.ledger] == ['UP','DOWN']
    assert [t['budget'] for t in a.ledger] == [1,2]


def test_unknown_pattern_rejected():
    with pytest.raises(ValueError):
        pattern_trigger(case(0), 'D99', {})
