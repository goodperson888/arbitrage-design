import json

import pytest

from arb_research.evaluation.previous_round import (
    SECOND, CONDITIONS, make_cases, signals, first_attempt, opportunity_summary,
)

START = 1_800_000_000_000_000  # Aligned five-minute boundary.


def case(**changes):
    return dict({'marketId': 'target', 'startUs': START, 'endUs': START + 300*SECOND,
                 'day': '2027-01-15', 'split': 'train', 'winner': 'UP',
                 'labelAvailableUs': START+400*SECOND, 'previousMarketId': 'previous',
                 'previousWinner': 'UP', 'previousLabelAvailableUs': START,
                 'historyAvailabilityUs': [START]*5, 'runLength': 5,
                 'move3Atr': 2., 'efficiency6': .7, 'net6': 12.}, **changes)


def book(seconds, prices=None, **changes):
    prices = prices or [[.49, 10]]
    t = START + int(seconds*SECOND)
    return dict({'outcome': 'UP', 'source_us': t, 'received_us': t,
                 'best_ask': str(prices[0][0]), 'asks_json': json.dumps(prices)}, **changes)


def signal(c, rule='all_follow'):
    return next(s for s in signals(c) if s['rule'] == rule)


def test_official_label_must_arrive_and_grid_rounds_up():
    c = case(previousLabelAvailableUs=START+2_100_000,
             historyAvailabilityUs=[START+2_100_000]*5)
    entry, _ = first_attempt(c, signal(c), [book(0), book(3), book(3.3)])
    assert entry['decisionUs'] == START+3*SECOND
    assert entry['signalReadyUs'] > START
    late = case(historyAvailabilityUs=[START+300*SECOND]*5)
    entry, audit = first_attempt(late, signal(late), [book(0)])
    assert entry is None and audit['no_timely_official_result'] == 1


def test_strict_price_boundary_and_all_levels_not_just_average():
    c = case(); s = signal(c)
    rows = [book(0, [[.5, 10]]), book(.3, [[.5, 10]])]
    assert first_attempt(c, s, rows)[0] is None
    entry, _ = first_attempt(c, s, rows, inclusive=True)
    assert entry['fixedFill']['worst'] == .5
    rows = [book(0, [[.49, .1], [.51, 100]]), book(.3, [[.49, .1], [.51, 100]])]
    assert first_attempt(c, s, rows)[0] is None


def test_failed_execution_does_not_retry_later_success():
    c = case()
    rows = [book(0), book(.3, [[.6, 100]]), book(1), book(1.3)]
    entry, audit = first_attempt(c, signal(c), rows)
    assert entry is None
    assert audit['submitted_markets'] == audit['execution_insufficient_depth'] == 1


def test_decision_depth_can_recover_before_first_attempt():
    c = case()
    rows = [book(0, [[.49, .1]]), book(1), book(1.3)]
    entry, audit = first_attempt(c, signal(c), rows)
    assert entry['decisionUs'] == START+SECOND
    assert audit['decision_insufficient_depth_seconds'] == 1


@pytest.mark.parametrize('source_offset', [-3, 3])
def test_stale_and_future_source_clocks_cannot_fill(source_offset):
    c = case()
    rows = [book(0, source_us=START+source_offset*SECOND)]
    assert first_attempt(c, signal(c), rows)[0] is None


def test_future_source_is_only_usable_after_its_timestamp():
    c = case()
    entry, _ = first_attempt(c, signal(c), [book(0, source_us=START+SECOND)])
    assert entry['decisionUs'] == START+SECOND


def test_required_streak_results_all_known_and_directions_recomputed():
    c = case(historyAvailabilityUs=[START, START+800*SECOND, START, START, START])
    ss = {s['rule']: s for s in signals(c)}
    assert ss['all_follow']['readyUs'] == START
    assert ss['streak2_follow']['readyUs'] == START+800*SECOND
    assert ss['all_follow']['side'] == 'UP' and ss['all_reverse']['side'] == 'DOWN'
    down = case(previousWinner='DOWN', move3Atr=-2, net6=-12)
    assert signal(down)['side'] == 'DOWN'
    assert signal(down, 'streak2_amplitude_trend_reverse')['side'] == 'UP'
    assert len(CONDITIONS) == 12


def test_binance_proxy_has_separate_direction_and_candle_publication_gate():
    c = case(proxyPreviousSide='DOWN', proxyRunLengthCapped5=3)
    ss = list(signals(c, candle_lag_seconds=5, direction_source='binance_closed'))
    first = next(s for s in ss if s['rule'] == 'all_follow')
    assert first['side'] == 'DOWN'
    assert first['readyUs'] == START+5*SECOND
    assert all(s['rule'] != 'streak5_follow' for s in ss)
    unknown_labels = dict(c, previousWinner='DOWN', runLength=1, historyAvailabilityUs=[None]*5)
    assert list(signals(unknown_labels, 5, 'binance_closed')) == ss
    assert list(signals(dict(c, proxyPreviousSide=None), direction_source='binance_closed')) == []


def test_fees_and_binary_redemption_are_not_fixed_even_odds():
    c = case()
    entry, _ = first_attempt(c, signal(c), [book(0), book(.3)])
    fill = entry['fixedFill']
    assert fill['fee'] > 0
    assert fill['effectivePrice'] > fill['vwap']
    win = opportunity_summary([entry])
    lose = opportunity_summary([dict(entry, won=False)])
    assert win['netPnl'] == pytest.approx(fill['quantity']-fill['cost'])
    assert lose['netPnl'] == pytest.approx(-fill['cost'])


def fixtures():
    markets, candles, arrivals = [], [], {}
    for day in range(5):
        base = START + day*86400*SECOND
        for i in range(-20, 8):
            t = base+i*300*SECOND
            candles.append({'open_us': t, 'end_us': t+300*SECOND,
                            'open': 1000+i, 'high': 1002+i, 'low': 999+i, 'close': 1001+i})
        for i in range(8):
            t = base+i*300*SECOND
            mid = f'{day}-{i}'
            markets.append({'market_id': mid, 'start_us': t, 'end_us': t+300*SECOND, 'winner': 'UP'})
            arrivals[mid] = {'winner': 'UP', 'availableUs': t+301*SECOND}
    return markets, candles, arrivals


def test_target_candle_and_future_labels_do_not_change_entry_features():
    markets, candles, arrivals = fixtures()
    original, _ = make_cases(markets, candles, arrivals)
    target = original[-2]
    amended = [dict(m, winner='DOWN') if m['start_us'] >= target['startUs'] else m for m in markets]
    labels = {k: dict(v, winner='DOWN') if k in {m['market_id'] for m in amended if m['winner'] == 'DOWN'} else v
              for k, v in arrivals.items()}
    new_bars = [dict(b, high=5000., close=4000.) if b['open_us'] >= target['startUs'] else b for b in candles]
    changed, _ = make_cases(amended, new_bars, labels)
    after = next(c for c in changed if c['marketId'] == target['marketId'])
    for field in ('runLength', 'move3Atr', 'efficiency6', 'net6', 'previousWinner', 'historyAvailabilityUs'):
        assert after[field] == target[field]
    assert list(signals(after)) == list(signals(target))


def test_missing_official_round_does_not_use_last_known_nonadjacent_result():
    markets, candles, arrivals = fixtures()
    target = markets[2]
    markets = [m for m in markets if m['market_id'] != markets[1]['market_id']]
    cases, _ = make_cases(markets, candles, arrivals)
    assert target['market_id'] not in {c['marketId'] for c in cases}
    next_case = next(c for c in cases if c['marketId'] == '0-3')
    assert next_case['runLength'] == 1
