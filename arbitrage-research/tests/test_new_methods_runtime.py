"""Frozen rule parity and real-time causal boundaries for the new families."""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
import json
import math
from pathlib import Path

import pytest

from arb_research.live.candidates.new_methods import (
    MODELS, REGISTRY, NewMethodFeatures, books_at, checkpoint_us, evaluate_signal,
    probability_price_cap, select_flow_signal, select_lag_signal,
    entry_rows, reason_text,
)
from arb_research.live.candidates.new_methods_features import MINUTE, ROUND, SECOND

START = 1_800_000_000_000_000 // ROUND * ROUND
MARKET = dict(marketId='new-method-test', startUs=START, endUs=START+ROUND)
SPECS = {row['id']: row for row in REGISTRY['strategies']}


def book(ask, at, size=20):
    return dict(asks=[[str(ask), str(size)], [str(ask+.03), '1']], sourceUs=at, receivedUs=at)


def pair(at, up=.4, down=.6):
    return dict(UP=book(up, at), DOWN=book(down, at))


def seed_minutes(features):
    for i in range(-65, 1):
        start = START+i*MINUTE
        features.accept_bar(dict(openUs=start, endUs=start+MINUTE,
            open=100., close=100.*math.exp((i % 3-1)*.0001)), start+MINUTE+10_000)


def setup_distance(spec_id='H093-01'):
    spec = SPECS[spec_id]
    at = checkpoint_us(spec, MARKET)
    features = NewMethodFeatures()
    seed_minutes(features)
    features.accept_spot(100.01, at, at)
    features.accept_books(MARKET, pair(at), at)
    return features, spec, at


def test_continuous_probability_variant_uses_current_distance_time_and_books():
    features, spec, checkpoint = setup_distance()
    at = checkpoint+SECOND
    features.accept_spot(100.02, at, at)
    features.accept_books(MARKET, pair(at, .3, .7), at)
    # A future packet may be in the history, but cannot influence this point.
    features.accept_spot(90, at+100_000, at+100_000)
    data = features.snapshot(at+100_000)
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[1] == 'checkpoint_requires_exact_timestamp'
    side, _, evidence = evaluate_signal(spec, MARKET, {}, {}, data, at, continuous=True)
    assert side == 'UP'
    assert evidence['signalUs'] == evidence['point']['atUs'] == at
    assert evidence['checkpointUs'] == checkpoint
    assert evidence['point']['remaining'] == (MARKET['endUs']-at)/SECOND
    assert evidence['point']['spot'] == 100.02
    assert evaluate_signal(spec, MARKET, {}, {}, data, checkpoint-1, continuous=True)[0] is None


def test_shared_flow_point_keeps_each_rules_own_direction(monkeypatch):
    from arb_research.live.candidates import new_methods
    calls = []
    def point(*args):
        calls.append(args[-1])
        return dict(flowCount=2, flowTotal=20, flowImbalance=-.7,
                    quoteMove=.01, thinImbalance=0), 'common'
    monkeypatch.setattr(new_methods, '_flow_point', point)
    spec = deepcopy(SPECS['H095-01'])
    at = checkpoint_us(spec, MARKET)+SECOND
    cache = {}
    quote = evaluate_signal(spec, MARKET, {}, {}, {}, at, continuous=True, cache=cache)
    flow = evaluate_signal(dict(spec, rule='flow_follow'), MARKET, {}, {}, {}, at, continuous=True, cache=cache)
    assert quote[0] == 'UP' and flow[0] == 'DOWN' and len(calls) == 1


def test_registry_frozen_versions_and_complete_parameter_metadata():
    assert len(SPECS) == 63
    assert Counter(row['family'] for row in SPECS.values()) == dict(T092=6, T093=3, T094=16, T095=38)
    assert all(row['strictCap'] and row['askMax'] == '0.5' and row['gapReset'] for row in SPECS.values())
    assert all(row['origin']['configHash'] and row['origin']['caseId'] for row in SPECS.values())
    assert MODELS['P0']['scale'] == 10.567583391960055
    assert MODELS['P1']['intercept'] == -0.025157070328671077
    assert SPECS['H092-01']['lookback'] == 3 and SPECS['H092-02']['lookback'] == 5
    assert SPECS['H095-38']['rule'] == 'flow_depletion' and SPECS['H095-38']['window'] == 3
    assert all(any(label == '机会选择' or label == '固定决策时间' for label, _ in entry_rows(spec))
               for spec in SPECS.values())
    assert reason_text('missing_current_both_books').startswith('检查点')
    assert reason_text('已有持仓') == '已有持仓'


def test_registry_matches_each_available_original_case():
    root = Path(__file__).parents[1]/'outputs'
    if not (root/'T092').exists():
        pytest.skip('original research outputs are intentionally absent in customer packages')
    cache = {}
    for spec in SPECS.values():
        origin = spec['origin']
        path = root/origin['experiment']/origin['runId']/'metrics.json'
        if path not in cache:
            cache[path] = json.loads(path.read_text())
        for delay in (300, 1000):
            case = origin['caseId'].replace('d300', f'd{delay}').replace('D300', f'D{delay}')
            parameters = cache[path][case]['parameters']
            assert parameters['rule'] == spec['rule'] or parameters.get('model') == spec['rule']
            assert parameters['delay_ms'] == delay
            for name in ('lookback', 'window'):
                if name in spec:
                    assert parameters[name] == spec[name]


def test_snapshots_copy_state_and_input_identity_deduplicates():
    features = NewMethodFeatures()
    at = START+61*SECOND
    assert features.accept_books(MARKET, pair(at), at)
    assert not features.accept_books(MARKET, pair(at), at+50_000)
    assert features.accept_spot(100, at, at)
    assert not features.accept_spot(100, at, at)
    data = features.snapshot(at)
    assert len(data['books'][MARKET['marketId']]['UP']) == 1
    data['books'][MARKET['marketId']]['UP'][0]['asks'][0][0] = '.01'
    assert books_at(features.snapshot(at), MARKET, at)['UP']['asks'][0][0] == '0.4'
    json.dumps(data, allow_nan=False)
    exact = pair(at+1)
    exact['UP']['asks'] = [['.499999999999999999', '20.123456789012345678']]
    features.accept_books(MARKET, exact, at+1)
    assert books_at(features.snapshot(at+1), MARKET, at+1)['UP']['asks'] == exact['UP']['asks']


def test_books_at_never_uses_future_or_stale_source_or_receipt():
    features = NewMethodFeatures()
    at = START+61*SECOND
    features.accept_books(MARKET, pair(at), at)
    features.accept_books(MARKET, pair(at+100_000, .42, .58), at+100_000)
    data = features.snapshot(at+100_000)
    assert books_at(data, MARKET, at)['UP']['asks'][0][0] == '0.4'
    assert books_at(data, MARKET, at-1) == {}
    assert books_at(data, MARKET, at+3*SECOND) == {}
    future = pair(at+200_000)
    future['UP']['sourceUs'] = at+500_000
    features.accept_books(MARKET, future, at+200_000)
    assert 'UP' not in books_at(features.snapshot(at+200_000), MARKET, at+200_000)


def test_disconnect_and_recovery_cannot_backfill_a_checkpoint():
    features, spec, at = setup_distance()
    features.books.clear()
    features.accept_books(MARKET, pair(at-200_000), at-200_000)
    disconnected = at-100_000
    assert features.accept_books(MARKET, {}, disconnected)
    assert not features.accept_books(MARKET, {}, at-50_000)
    assert books_at(features.snapshot(at), MARKET, disconnected) == {}
    assert len(books_at(features.snapshot(at), MARKET, disconnected-1)) == 2
    assert evaluate_signal(spec, MARKET, {}, {}, features.snapshot(at), at)[0] is None
    # The first restored host view may carry a packet received before the
    # checkpoint. Preserve that real receipt while bounding availability by
    # when restoration was observed; it must not rewrite the outage history.
    recovered = at+100_000
    actual_receipt = at-50_000
    features.accept_books(MARKET, pair(actual_receipt), recovered)
    data = features.snapshot(recovered)
    assert books_at(data, MARKET, at) == {}
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[0] is None
    restored = books_at(data, MARKET, recovered)
    assert restored['UP']['receivedUs'] == actual_receipt
    assert restored['UP']['availableUs'] == recovered
    assert not features.accept_books(MARKET, pair(actual_receipt), recovered+50_000)
    # A later live update must retain the restoration floor as well.
    features.accept_books(MARKET, pair(at+50_000, .42, .58), recovered+50_000)
    data = features.snapshot(recovered+50_000)
    assert books_at(data, MARKET, at) == {}
    assert books_at(data, MARKET, recovered)['UP']['receivedUs'] == actual_receipt
    assert books_at(data, MARKET, recovered+50_000)['UP']['receivedUs'] == at+50_000


@pytest.mark.parametrize('bad_book', [None, {}, {'asks': []}, {'asks': [['bad', '1']]},
    {'asks': [['.4', '0']]}, {'asks': [['.4', '1']], 'receivedUs': 'future'},
    {'asks': [['.4', '1']], 'receivedUs': 'regression'}])
def test_missing_or_invalid_side_blocks_only_that_side_and_retains_real_receipts(bad_book):
    features = NewMethodFeatures()
    at = START+61*SECOND
    features.accept_books(MARKET, pair(at-100_000), at-100_000)
    current = pair(at)
    if bad_book is None:
        current.pop('UP')
    elif not bad_book:
        current['UP'] = {}
    else:
        invalid = dict(book(.4, at), **deepcopy(bad_book))
        if invalid.get('receivedUs') == 'future':
            invalid['receivedUs'] = at+100_000
        elif invalid.get('receivedUs') == 'regression':
            invalid['receivedUs'] = at-200_000
        current['UP'] = invalid
    features.accept_books(MARKET, current, at)
    data = features.snapshot(at)
    assert set(books_at(data, MARKET, at)) == {'DOWN'}
    assert set(books_at(data, MARKET, at-1)) == {'UP', 'DOWN'}
    marker = data['books'][MARKET['marketId']]['UP'][-1]
    assert marker['unavailable'] and marker['availableUs'] == at
    if current.get('UP') and 'receivedUs' in current['UP']:
        assert marker['receivedUs'] == current['UP']['receivedUs']
    features.accept_books(MARKET, pair(at+100_000), at+100_000)
    restored = features.snapshot(at+100_000)
    assert set(books_at(restored, MARKET, at)) == {'DOWN'}
    assert set(books_at(restored, MARKET, at+100_000)) == {'UP', 'DOWN'}


def test_runtime_cache_is_bounded_even_when_clock_does_not_advance():
    features = NewMethodFeatures()
    at = START+61*SECOND
    for i in range(9000):
        features.accept_spot(100+i*.00001, at, at)
    assert len(features.spots) == 8192
    features.accept_spot(101, at+11*SECOND, at+11*SECOND)
    assert len(features.spots) == 1


def test_probability_requires_common_sigma_and_uses_dynamic_full_share_cap():
    features, spec, at = setup_distance()
    side, reason, evidence = evaluate_signal(spec, MARKET, {}, {}, features.snapshot(at), at)
    assert side == 'UP' and reason == 'signal'
    assert evidence['point']['anchor'] == 100.
    assert evidence['point']['indicatorAvailableUs'] <= at
    cap, probability = float(evidence['priceCap']), evidence['probability']
    assert 0 < cap < .5
    assert cap+.07*cap*(1-cap) <= probability-.05+1e-14
    data = features.snapshot(at)
    for indicator in data['sigma']:
        indicator['sigma60'] = None
    assert evaluate_signal(spec, MARKET, pair(at), {}, data, at)[0] is None
    assert probability_price_cap(.5) < .5


def test_latest_current_books_do_not_backfill_missing_checkpoint():
    features, spec, at = setup_distance()
    data = features.snapshot(at)
    data['books'] = {}
    assert evaluate_signal(spec, MARKET, pair(at), {}, data, at)[0] is None
    assert evaluate_signal(spec, MARKET, pair(at), {}, features.snapshot(at), at+1)[0] is None


def test_late_anchor_warmup_and_indicator_cannot_appear_in_earlier_decisions():
    features, spec, at = setup_distance()
    data = features.snapshot(at)
    for row in data['minutes']:
        if row['openUs'] == START:
            row['receivedUs'] = row['availableUs'] = at+1
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[0] is None
    data = features.snapshot(at)
    for row in data['sigma']:
        row['availableUs'] = at+1
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[0] is None


def test_sequence_freezes_at_signal_and_requires_all_k_consecutive_nonflat_bars():
    features = NewMethodFeatures()
    for i in range(-15, 0):
        start = START+i*MINUTE
        up = ((i+15)//5) % 2 == 0
        features.accept_bar(dict(openUs=start, endUs=start+MINUTE, open=100., close=101. if up else 99.), start+MINUTE)
    ready = START+SECOND
    data = features.snapshot(ready)
    spec = SPECS['H092-03']
    assert evaluate_signal(spec, MARKET, {}, {}, data, ready)[0] == 'UP'
    assert evaluate_signal(SPECS['H092-04'], MARKET, {}, {}, data, ready)[0] == 'DOWN'
    assert evaluate_signal(SPECS['H092-02'], MARKET, {}, {}, data, ready)[0] is None
    data['five'][-1]['availableUs'] = ready+1
    assert evaluate_signal(spec, MARKET, {}, {}, data, ready+SECOND)[0] is None


@pytest.mark.parametrize('rule', ('follow', 'reverse', 'lag_follow', 'state_switch'))
def test_lag_selection_matches_original_frozen_rule(rule):
    from arb_research.strategies.market_lag import select_signal
    for move in (-1., -.3, 0., .3, 1.):
        for lagging in (False, True):
            for mode in ('range', 'trend', 'conflict'):
                point = dict(moveBps=move, moveSide='UP' if move > 0 else 'DOWN' if move < 0 else None,
                             lagging=lagging, mode=mode, atUs=START)
                original = select_signal(rule, point)
                assert select_lag_signal(rule, point) == (original['side'] if original else None)


def test_lag_requires_causal_advancing_spot_and_prior_two_side_books():
    features, spec, at = setup_distance('H094-01')
    features.spots.clear()
    features.accept_spot(100., at-SECOND, at-SECOND)
    features.accept_spot(100.01, at, at)
    # Current book already exists; use a separately prepared causal prior tape.
    features.books.clear()
    features.accept_books(MARKET, pair(at-SECOND), at-SECOND)
    features.accept_books(MARKET, pair(at), at)
    data = features.snapshot(at)
    side, _, evidence = evaluate_signal(spec, MARKET, {}, {}, data, at)
    assert side == 'UP'
    assert evidence['point']['actualReceivedLookbackSeconds'] == 1
    data['books'][MARKET['marketId']]['DOWN'] = data['books'][MARKET['marketId']]['DOWN'][1:]
    assert evaluate_signal(spec, MARKET, pair(at), {}, data, at)[0] is None


@pytest.mark.parametrize('rule', sorted({s['rule'] for s in SPECS.values() if s['family'] == 'T095'}))
def test_flow_selection_matches_original_frozen_rules(rule):
    from arb_research.strategies.order_flow import select_signal
    for quote in (-.02, 0., .02):
        for flow in (-.8, None, .8):
            for count in (0, 1):
                point = dict(quoteMove=quote, flowImbalance=flow, flowCount=count,
                    flowTotal=20 if flow is not None else 0, thinImbalance=.5,
                    depletionUP=.3, depletionDOWN=.1, atUs=START)
                original = select_signal(rule, point)
                assert select_flow_signal(rule, point) == (original['side'] if original else None)


def trade(event_id, at, *, source=None, outcome='DOWN', side='SELL', size='12'):
    return dict(eventId=event_id, eventType='TRADE', marketId=MARKET['marketId'], outcome=outcome,
        sourceTimeUs=str(at if source is None else source), receivedTimeUs=str(at),
        payload=dict(side=side, price='.4', size=size, outcome=outcome))


def test_trade_ids_not_semantic_values_are_deduplicated_and_unknown_sides_reject():
    features = NewMethodFeatures()
    at = START+61*SECOND
    assert features.accept_trade(trade('a', at))
    assert not features.accept_trade(trade('a', at))
    assert features.accept_trade(trade('b', at))
    assert not features.accept_trade(trade('unknown', at, side=''))
    assert not features.accept_trade(trade('future', at, source=at+1))
    assert not features.accept_trade(trade('stale', at, source=at-2*SECOND-1))
    assert not features.accept_trade(dict(payload=[]))
    assert not features.accept_trade(None)
    assert len(features.snapshot(at)['trades']) == 2


def test_flow_band_coverage_and_source_window_are_required():
    spec = SPECS['H095-17']
    at = checkpoint_us(spec, MARKET)
    features = NewMethodFeatures()
    features.accept_books(MARKET, pair(at-SECOND), at-SECOND)
    features.accept_books(MARKET, pair(at, .42, .58), at)
    # Received in the window but sourced exactly on its exclusive lower bound.
    features.accept_trade(trade('too-old-source', at-100_000, source=at-SECOND))
    data = features.snapshot(at)
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[0] is None
    features.accept_trade(trade('current', at-50_000))
    data = features.snapshot(at)
    side, _, evidence = evaluate_signal(spec, MARKET, {}, {}, data, at)
    assert side == 'UP' and evidence['point']['flowEventIds'] == ['current']
    data['books'][MARKET['marketId']]['UP'][-1]['asks'] = [['.42', '100']]
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[1] == 'incomplete_three_cent_band'


def test_quote_all_accepts_books_without_trades_and_flow_common_does_not():
    spec = SPECS['H095-02']
    at = checkpoint_us(spec, MARKET)
    features = NewMethodFeatures()
    features.accept_books(MARKET, pair(at-SECOND), at-SECOND)
    features.accept_books(MARKET, pair(at, .42, .58), at)
    data = features.snapshot(at)
    assert evaluate_signal(spec, MARKET, {}, {}, data, at)[0] == 'UP'
    assert evaluate_signal(SPECS['H095-09'], MARKET, {}, {}, data, at)[0] is None
    assert evaluate_signal(spec, MARKET, {}, {}, data, MARKET['endUs']-60*SECOND)[0] is None


class OriginalBookView:
    def __init__(self, data):
        self.data = data

    def at(self, side, at):
        row = books_at(self.data, MARKET, at).get(side)
        return (dict(source_us=row['sourceUs'], received_us=row['receivedUs'],
                     best_ask=row['asks'][0][0], asks_json=json.dumps(row['asks'])) if row else None)


def test_distance_and_lag_feature_numbers_match_the_original_tapes():
    from arb_research.live.candidates.new_methods import _distance_point, _lag
    from arb_research.features.distance_probability import FeatureTape
    from arb_research.features.market_lag import lag_point
    features, spec, at = setup_distance('H094-01')
    features.spots.clear()
    features.books.clear()
    features.accept_spot(100., at-SECOND, at-SECOND)
    features.accept_spot(100.01, at, at)
    features.accept_books(MARKET, pair(at-SECOND), at-SECOND)
    features.accept_books(MARKET, pair(at, .42, .58), at)
    data = features.snapshot(at)
    original_bars = [dict(open_us=r['openUs'], end_us=r['endUs'], open=r['open'],
                         high=max(r['open'], r['close']), low=min(r['open'], r['close']), close=r['close'])
                     for r in data['minutes']]
    crosses = [(r['receivedUs'], r['sourceUs'], r['price'], 100.) for r in data['spots']]
    times = [r[0] for r in crosses]
    expected = FeatureTape(original_bars).point(MARKET, at, crosses, times)
    actual, _ = _distance_point(MARKET, data, at)
    for key in ('xDistance', 'xSigma', 'sigma60', 'distanceBps', 'spot', 'anchor'):
        assert actual[key] == pytest.approx(expected[key])
    expected_lag, _ = lag_point(expected, 1, crosses, times, OriginalBookView(data))
    _, _, actual_lag = _lag(spec, MARKET, data, at)
    for key in ('moveBps', 'signedQuoteMove', 'mode', 'lagging', 'quoteUp', 'priorQuoteUp'):
        assert actual_lag[key] == expected_lag[key]


def test_order_flow_feature_numbers_match_the_original_reported_tape():
    from arb_research.live.candidates.new_methods import _flow_point
    from arb_research.features.order_flow import flow_point, TradeTape
    spec = SPECS['H095-17']
    at = checkpoint_us(spec, MARKET)
    features = NewMethodFeatures()
    features.accept_books(MARKET, pair(at-SECOND), at-SECOND)
    current = pair(at, .42, .58)
    current['UP']['asks'][0][1] = '10'
    features.accept_books(MARKET, current, at)
    features.accept_trade(trade('up', at-100_000, size='16'))
    features.accept_trade(trade('down', at-50_000, outcome='UP', side='SELL', size='2'))
    data = features.snapshot(at)
    raw = [dict(event_id=r['eventId'], received_us=r['receivedUs'], source_us=r['sourceUs'],
                outcome=r['outcome'], side=r['side'], price=str(r['price']), size=str(r['size']))
           for r in data['trades']]
    expected, _ = flow_point(MARKET, at, 1, OriginalBookView(data), TradeTape(raw))
    actual, _ = _flow_point(spec, MARKET, data, at)
    for key in ('quoteUp', 'priorQuoteUp', 'quoteMove', 'thinImbalance', 'depletionUP',
                'depletionDOWN', 'flowCount', 'flowUp', 'flowDown', 'flowTotal',
                'flowImbalance', 'flowEventIds', 'bookEvidence'):
        assert actual[key] == expected[key]
