import pytest

from arb_research.evaluation.cycle_extensions import (
    ROUND, SECOND, extended_trigger, contiguous_segments, loss_continuity,
)

START = 1_800_000_000_000_000


def history(k):
    case = {'startUs': START, 'marketId': 'test'}
    bars = {START-i*ROUND: {'open': 10, 'close': 11 if i <= k else 9}
            for i in range(1, k+2)}
    official = {t: {'winner': 'UP' if b['close'] > 10 else 'DOWN', 'availableUs': START}
                for t, b in bars.items()}
    return case, bars, official


@pytest.mark.parametrize('k', range(2, 8))
def test_exact_first_reach_from_uncapped_candles(k):
    c, bars, official = history(k)
    for source in ('binance_closed', 'official'):
        assert extended_trigger(c, f'R{k}', source, bars, official)['side'] == 'DOWN'
    bars[START-(k+1)*ROUND]['close'] = 11
    assert extended_trigger(c, f'R{k}', 'binance_closed', bars, official) is None


@pytest.mark.parametrize('source', ('binance_closed', 'official'))
def test_seven_requires_all_eight_observed_history_rows(source):
    c, bars, official = history(7)
    bars.pop(START-6*ROUND)
    official.pop(START-6*ROUND)
    assert extended_trigger(c, 'R7', source, bars, official) is None


def test_official_boundary_arrival_is_needed_before_trigger():
    c, bars, official = history(7)
    boundary = official[START-8*ROUND]
    boundary['availableUs'] = START+400*SECOND
    assert extended_trigger(c, 'R7', 'official', bars, official)['readyUs'] == boundary['availableUs']
    boundary['availableUs'] = None
    assert extended_trigger(c, 'R7', 'official', bars, official) is None


def test_flat_boundary_is_not_an_opposite_direction():
    c, bars, official = history(4)
    bars[START-5*ROUND]['close'] = 10
    assert extended_trigger(c, 'R4', 'binance_closed', bars, official) is None


def test_f1_follows_new_side_once_not_opposite():
    c, bars, official = history(1)
    assert extended_trigger(c, 'F1', 'binance_closed', bars, official)['side'] == 'UP'


def test_loss_run_resets_at_market_gap_but_not_at_midnight_or_skipped_entry():
    cases = [{'startUs': START+i*ROUND, 'endUs': START+(i+1)*ROUND} for i in (0, 1, 2, 4, 5)]
    segments = contiguous_segments(cases)
    def entry(i, won=False):
        return dict(cases[i], won=won, executionUs=cases[i]['startUs']+SECOND,
                    marketId=str(i), side='UP', winner='UP' if won else 'DOWN',
                    budget=1, vwap=.4, pnl=1 if won else -1, cycleId=i)
    result = loss_continuity([entry(i) for i in (0, 2, 3, 4)], segments)
    assert result['maxConsecutiveLossesWithinSegment'] == 2
    assert [r['marketId'] for r in result['longestContinuousLossRun']] == ['0', '2']
    assert loss_continuity([entry(0), entry(1, True), entry(2)], segments)['maxConsecutiveLossesWithinSegment'] == 1


def test_unordered_targets_are_rejected():
    with pytest.raises(ValueError):
        contiguous_segments([{'startUs': START, 'endUs': START+ROUND}]*2)
