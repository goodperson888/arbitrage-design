"""Causal previous-round signals and snapshot execution for T077 research."""
from collections import Counter
import json

from .direction_reversion import ROUND, sequence_rows
from ..data_access.alignment import book_at
from ..execution.budget import buy_budget

SECOND = 1_000_000
CONDITIONS = (
    ('all', '只看上局', 1, False, None),
    ('streak2', '连续≥2局', 2, False, None),
    ('streak3', '连续≥3局', 3, False, None),
    ('streak5', '连续≥5局', 5, False, None),
    ('amplitude', '3局同向幅度≥1ATR', 1, True, None),
    ('streak2_amplitude', '连续≥2局＋幅度', 2, True, None),
    ('trend', '趋势同向', 1, False, 'trend'),
    ('range', '震荡', 1, False, 'range'),
    ('streak2_trend', '连续≥2局＋趋势', 2, False, 'trend'),
    ('streak2_range', '连续≥2局＋震荡', 2, False, 'range'),
    ('streak2_amplitude_trend', '连续≥2局＋幅度＋趋势', 2, True, 'trend'),
    ('streak2_amplitude_range', '连续≥2局＋幅度＋震荡', 2, True, 'range'),
)


def make_cases(markets, candles, arrivals):
    """Final target labels stay separate from all pre-target signal features."""
    annotated, transitions, days = sequence_rows(markets, candles)
    by_start = {m['start_us']: m for m in annotated}
    bars = {b['open_us']: b for b in candles}
    cases = []
    for r in transitions:
        target = by_start[r['targetStartUs']]
        previous = by_start[target['start_us'] - ROUND]
        history = [by_start.get(previous['start_us'] - i * ROUND) for i in range(5)]
        availability = []
        for m in history:
            if m is None or m['market_id'] not in arrivals:
                availability.append(None)
                continue
            label = arrivals[m['market_id']]
            if label['winner'] != m['winner'] or label['availableUs'] < m['end_us']:
                raise ValueError('invalid official label arrival')
            availability.append(label['availableUs'])
        window = [bars.get(target['start_us'] - i * ROUND) for i in reversed(range(1, 7))]
        previous_bar = bars.get(previous['start_us'])
        proxy_side = ('UP' if previous_bar['close'] > previous_bar['open'] else 'DOWN'
                      if previous_bar['close'] < previous_bar['open'] else None) if previous_bar else None
        proxy_run = 0
        if proxy_side:
            for i in range(1, 6):
                b = bars.get(target['start_us'] - i * ROUND)
                direction = ('UP' if b['close'] > b['open'] else 'DOWN' if b['close'] < b['open'] else None) if b else None
                if direction != proxy_side:
                    break
                proxy_run += 1
        er = net = None
        if all(window):
            prices = [window[0]['open']] + [b['close'] for b in window]
            net = prices[-1] - prices[0]
            path = sum(abs(b - a) for a, b in zip(prices, prices[1:]))
            er = abs(net) / path if path > 0 else 0.
        cases.append({
            'marketId': target['market_id'], 'startUs': target['start_us'], 'endUs': target['end_us'],
            'day': r['day'], 'split': r['split'], 'winner': target['winner'],
            'labelAvailableUs': arrivals.get(target['market_id'], {}).get('availableUs'),
            'previousMarketId': previous['market_id'], 'previousWinner': previous['winner'],
            'previousLabelAvailableUs': availability[0], 'historyAvailabilityUs': availability,
            'runLength': r['runLength'], 'move3Atr': r['move3Atr'], 'efficiency6': er, 'net6': net,
            'proxyPreviousSide': proxy_side, 'proxyRunLengthCapped5': proxy_run,
        })
    return cases, days


def signals(case, candle_lag_seconds=1, direction_source='official'):
    if direction_source not in ('official', 'binance_closed'):
        raise ValueError('unknown previous-direction source')
    proxy = direction_source == 'binance_closed'
    reference = case['proxyPreviousSide'] if proxy else case['previousWinner']
    if reference is None:
        return
    run_length = case['proxyRunLengthCapped5'] if proxy else case['runLength']
    sign = 1 if reference == 'UP' else -1
    for key, name, count, amplitude, regime in CONDITIONS:
        if run_length < count:
            continue
        if amplitude and (case['move3Atr'] is None or sign * case['move3Atr'] < 1):
            continue
        if regime == 'trend' and (case['efficiency6'] is None or case['efficiency6'] < .5
                                  or sign * case['net6'] <= 0):
            continue
        if regime == 'range' and (case['efficiency6'] is None or case['efficiency6'] > .25):
            continue
        required = [] if proxy else case['historyAvailabilityUs'][:count]
        # None means the needed official result was never observed.
        ready = None if any(t is None for t in required) else max([case['startUs'], *required])
        if ready is not None and (amplitude or regime or proxy):
            ready = max(ready, case['startUs'] + candle_lag_seconds * SECOND)
        for action in ('follow', 'reverse'):
            side = reference if action == 'follow' else ('DOWN' if sign == 1 else 'UP')
            yield {'rule': f'{key}_{action}', 'condition': key, 'conditionName': name,
                   'action': action, 'side': side, 'readyUs': ready,
                   'directionSource': direction_source, 'referenceSide': reference}


def price_levels(row, inclusive):
    return [[float(p), float(q)] for p, q in json.loads(row['asks_json'])
            if float(q) > 0 and 0 < float(p) and (float(p) <= .5 if inclusive else float(p) < .5)]


def first_attempt(case, signal, rows, *, delay_ms=300, inclusive=False):
    """One order attempt after known signal and sufficient decision depth.

    Unavailable decision books may recover later. After submitting once, an
    execution failure is final for this rule/market; never retry using hindsight.
    """
    counts = Counter()
    if signal['readyUs'] is None or signal['readyUs'] >= case['endUs']:
        return None, {'no_timely_official_result': 1}
    rows = sorted((r for r in rows if r['outcome'] == signal['side']),
                  key=lambda r: (r['received_us'], r['source_us']))
    times = [r['received_us'] for r in rows]
    at = max(case['startUs'], (signal['readyUs'] + SECOND - 1) // SECOND * SECOND)
    counts['timely_signal_markets'] = 1
    while at < case['endUs']:
        decision = book_at(rows, times, at)
        if decision is None:
            counts['decision_missing_or_stale_seconds'] += 1
            at += SECOND
            continue
        ask = float(decision['best_ask'])
        if not (0 < ask and (ask <= .5 if inclusive else ask < .5)):
            counts['price_outside_seconds'] += 1
            at += SECOND
            continue
        planned = price_levels(decision, inclusive)
        if buy_budget(planned, 1.) is None:
            counts['decision_insufficient_depth_seconds'] += 1
            at += SECOND
            continue
        counts['submitted_markets'] = 1
        execution = at + delay_ms * 1000
        if execution >= case['endUs']:
            counts['execution_after_close'] = 1
            return None, dict(counts)
        actual = book_at(rows, times, execution)
        if actual is None:
            counts['execution_missing_or_stale'] = 1
            return None, dict(counts)
        levels = price_levels(actual, inclusive)
        fill = buy_budget(levels, 1.)
        if fill is None:
            counts['execution_insufficient_depth'] = 1
            return None, dict(counts)
        counts['filled_markets'] = 1
        return {
            **{k: case[k] for k in ('marketId', 'startUs', 'endUs', 'day', 'split', 'winner',
                                   'labelAvailableUs', 'previousMarketId', 'previousWinner',
                                   'previousLabelAvailableUs', 'runLength', 'move3Atr', 'efficiency6')},
            'strategy': signal['rule'], 'side': signal['side'], 'won': signal['side'] == case['winner'],
            'directionSource': signal['directionSource'], 'referenceSide': signal['referenceSide'],
            'signalReadyUs': signal['readyUs'], 'decisionUs': at, 'executionUs': execution,
            'remaining': (case['endUs'] - at) / SECOND, 'delayMs': delay_ms,
            'odds': 'gross_le_050', 'decisionLevels': planned, 'levels': levels,
            'fixedFill': fill, 'decisionAsk': ask, 'decisionBookSourceUs': decision['source_us'],
            'decisionBookReceivedUs': decision['received_us'],
            'bookSourceUs': actual['source_us'], 'bookReceivedUs': actual['received_us'],
        }, dict(counts)
    counts['no_eligible_decision'] = 1
    return None, dict(counts)


def opportunity_summary(entries):
    """Independent fixed-1U opportunities, explicitly not a funded account."""
    pnl = peak = drawdown = spent = fees = 0.
    wins = streak = max_streak = 0
    for e in sorted(entries, key=lambda r: (r['executionUs'], r['marketId'])):
        f = e['fixedFill']
        pnl += (f['quantity'] if e['won'] else 0.) - f['cost']
        spent += f['cost']; fees += f['fee']
        wins += int(e['won'])
        streak = 0 if e['won'] else streak + 1
        max_streak = max(max_streak, streak)
        peak = max(peak, pnl); drawdown = max(drawdown, peak - pnl)
    n = len(entries)
    return {'n': n, 'wins': wins, 'winRate': wins / n if n else None, 'netPnl': pnl,
            'spent': spent, 'fees': fees, 'roi': pnl / spent if spent else None,
            'maxConsecutiveLosses': max_streak, 'maxDrawdown': drawdown,
            'averageVwap': sum(e['fixedFill']['vwap'] for e in entries) / n if n else None,
            'pnlPerShare': pnl / sum(e['fixedFill']['quantity'] for e in entries) if n else None}
