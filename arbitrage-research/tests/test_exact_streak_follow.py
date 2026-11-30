import pytest

from arb_research.evaluation.exact_streak_follow import exact_streak_follow_trigger
from arb_research.evaluation.cycle_extensions import ROUND, SECOND
from tests.test_cycle_extensions import history, START


@pytest.mark.parametrize('k', (4, 5, 6))
@pytest.mark.parametrize('side', ('UP', 'DOWN'))
@pytest.mark.parametrize('source', ('binance_closed', 'official'))
def test_follows_at_first_exact_threshold_using_all_history(k, side, source):
    case, bars, official = history(k)
    if side == 'DOWN':
        for bar in bars.values():
            bar['close'] = 20-bar['close']
        for row in official.values():
            row['winner'] = 'DOWN' if row['winner'] == 'UP' else 'UP'
    # These stale convenience fields must not cap or override the full history.
    case.update(proxyRunLengthCapped5=5, runLength=5, proxyPreviousSide='DOWN')
    signal = exact_streak_follow_trigger(case, f'F{k}', source, bars, official)
    assert signal['side'] == signal['referenceSide'] == side
    assert signal['readyUs'] >= START


@pytest.mark.parametrize('k', (4, 5, 6))
@pytest.mark.parametrize('source', ('binance_closed', 'official'))
def test_one_follow_only_not_each_round_as_run_continues(k, source):
    case, bars, official = history(k+1)
    assert exact_streak_follow_trigger(case, f'F{k}', source, bars, official) is None


@pytest.mark.parametrize('source', ('binance_closed', 'official'))
def test_missing_interior_history_cannot_create_a_six_run_signal(source):
    case, bars, official = history(6)
    bars.pop(START-4*ROUND)
    official.pop(START-4*ROUND)
    assert exact_streak_follow_trigger(case, 'F6', source, bars, official) is None


def test_all_seven_official_arrivals_are_required_for_six_run():
    case, bars, official = history(6)
    official[START-7*ROUND]['availableUs'] = START+310*SECOND
    assert exact_streak_follow_trigger(case, 'F6', 'official', bars, official)['readyUs'] == START+310*SECOND
    official[START-7*ROUND]['availableUs'] = None
    assert exact_streak_follow_trigger(case, 'F6', 'official', bars, official) is None


def test_flat_boundary_is_not_an_opposite_and_candle_lag_is_respected():
    case, bars, official = history(5)
    assert exact_streak_follow_trigger(case, 'F5', 'binance_closed', bars, official, 5)['readyUs'] == START+5*SECOND
    bars[START-6*ROUND]['close'] = 10
    assert exact_streak_follow_trigger(case, 'F5', 'binance_closed', bars, official) is None


def test_unsupported_follow_threshold_is_rejected():
    with pytest.raises(ValueError):
        exact_streak_follow_trigger({}, 'F7', 'binance_closed', {}, {})
