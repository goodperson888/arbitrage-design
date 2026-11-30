from copy import deepcopy

import pytest

from arb_research.evaluation.direction_reversion import ROUND, sequence_rows, score, permutation_check

BASE = 1787356800000000  # UTC-aligned five-minute start.


def fixture_rows():
    markets, bars = [], []
    for day in range(6):
        for i in range(20):
            start = BASE + day * 288 * ROUND + i * ROUND
            markets.append({'market_id': str(start), 'start_us': start, 'end_us': start + ROUND,
                            'winner': 'UP' if i < 5 or i % 2 else 'DOWN'})
            bars.append({'open_us': start, 'end_us': start + ROUND,
                         'open': 100 + i, 'close': 101 + i, 'high': 102 + i, 'low': 99 + i})
    return markets, bars


def test_missing_market_resets_streak_and_does_not_create_target_pair():
    markets, bars = fixture_rows()
    markets.pop(2)
    annotated, transitions, _ = sequence_rows(markets, bars)
    assert annotated[2]['runLength'] == 1  # Third remaining row is original index 3.
    assert not any(r['targetStartUs'] - r['start_us'] != ROUND for r in transitions)
    assert len(transitions) == len(markets) - 7  # Six date gaps plus one missing round.
    assert next(r for r in transitions if r['start_us'] == BASE + 4 * ROUND)['upCount6'] is None


def test_future_prices_and_labels_cannot_change_past_predictors():
    markets, bars = fixture_rows()
    _, old, _ = sequence_rows(markets, bars)
    changed = deepcopy(bars)
    changed[18].update(open=900, close=901, high=902, low=899)
    new_markets = deepcopy(markets)
    new_markets[18]['winner'] = 'DOWN' if markets[18]['winner'] == 'UP' else 'UP'
    _, new, _ = sequence_rows(new_markets, changed)
    for a, b in zip(old, new):
        if a['targetStartUs'] <= markets[18]['start_us']:
            for key in ('runLength', 'upCount6', 'upCount12', 'move3Atr', 'runMoveBps'):
                assert a[key] == b[key]


def test_incomplete_price_window_not_substituted_and_atr_rewarms():
    markets, bars = fixture_rows()
    bars.pop(15)
    _, rows, _ = sequence_rows(markets, bars)
    by_start = {r['start_us']: r for r in rows}
    assert by_start[BASE + 14 * ROUND]['move3Atr'] is not None
    assert by_start[BASE + 16 * ROUND]['move3Atr'] is None
    assert by_start[BASE + 18 * ROUND]['move3Atr'] is None


def test_duplicate_markets_fail_instead_of_multiplying_counts():
    markets, bars = fixture_rows()
    with pytest.raises(ValueError, match='duplicate'):
        sequence_rows(markets + [markets[0]], bars)


def test_reference_rate_matches_prediction_mix_instead_of_always_half():
    cases = [({'targetWinner': 'UP', 'day': '2026-01-01'}, 'UP'),
             ({'targetWinner': 'DOWN', 'day': '2026-01-02'}, 'DOWN')]
    result = score(cases, .7, bootstrap=True)
    assert result['accuracy'] == 1
    assert result['baselineAccuracy'] == .5
    assert result['lift'] == .5
    assert result['dayBootstrapLift95'] is not None


def test_permutation_preserves_date_and_segment_and_is_reproducible():
    markets, bars = fixture_rows()
    annotated, _, _ = sequence_rows(markets, bars)
    result = permutation_check(annotated, repetitions=30)
    assert result == permutation_check(annotated, repetitions=30)
    assert result['transitions'] == 6 * 19
    assert 0 < result['pTwoSided'] <= 1
