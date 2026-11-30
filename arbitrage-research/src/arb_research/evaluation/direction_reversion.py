"""Descriptive round-direction research, never an executable entry signal.

An official result can arrive after the following market has started. Outcomes
here describe sequences; this module makes no assumption about label latency.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math
import random
import statistics

from .statistics import wilson

ROUND = 300_000_000
TZ = timezone(timedelta(hours=8))


def local_date(us):
    return datetime.fromtimestamp(us / 1e6, TZ).date().isoformat()


def ordered_markets(markets):
    rows = sorted((dict(m) for m in markets), key=lambda m: m['start_us'])
    previous = None
    for row in rows:
        start = row['start_us']
        if (start % ROUND or row['end_us'] - start != ROUND
                or row['winner'] not in ('UP', 'DOWN')
                or previous is not None and start <= previous):
            raise ValueError('invalid, duplicate or unaligned settled market')
        previous = start
    return rows


def split_days(markets):
    days = sorted({local_date(m['start_us']) for m in markets})
    if len(days) < 5:
        raise ValueError('need at least five observed dates for chronological comparison')
    a, b = max(1, int(len(days) * .6)), max(2, int(len(days) * .8))
    return {day: 'train' if i < a else 'validation' if i < b else 'test'
            for i, day in enumerate(days)}


def sequence_rows(markets, candles):
    """Build next-round targets only across exactly adjacent settled markets.

    Price features include only complete candles ending at/before decisionUs.
    A run's candle sum is present only if every candle in that run exists.
    """
    markets = ordered_markets(markets)
    bars = {b['open_us']: b for b in candles}
    if len(bars) != len(candles):
        raise ValueError('duplicate candle')
    # Causal Wilder ATR14; missing candles reset the warm-up.
    atr_by_end, previous, atr, warm = {}, None, None, []
    for b in sorted(candles, key=lambda b: b['open_us']):
        if (b['open_us'] % ROUND or b['end_us'] - b['open_us'] != ROUND
                or not 0 < b['low'] <= min(b['open'], b['close'])
                <= max(b['open'], b['close']) <= b['high']):
            raise ValueError('invalid five-minute candle')
        contiguous = previous is not None and previous['end_us'] == b['open_us']
        if not contiguous:
            atr, warm = None, []
        tr = max(b['high'] - b['low'], abs(b['high'] - previous['close']),
                 abs(b['low'] - previous['close'])) if contiguous else b['high'] - b['low']
        warm.append(tr)
        if atr is None and len(warm) == 14:
            atr = sum(warm) / 14
        elif atr is not None:
            atr = (13 * atr + tr) / 14
        atr_by_end[b['end_us']] = atr
        previous = b
    days = split_days(markets)
    rows, annotated = [], []
    run, segment = [], 0
    previous = None
    for m in markets:
        adjacent = previous is not None and m['start_us'] == previous['end_us']
        if not adjacent:
            run = []
            segment += 1
        if not run or m['winner'] != run[-1]['winner']:
            run = []
        run.append(m)
        b = bars.get(m['start_us'])
        annotated.append({**m, 'day': local_date(m['start_us']), 'split': days[local_date(m['start_us'])],
                          'runLength': len(run), 'segment': segment,
                          'returnBps': 1e4 * math.log(b['close'] / b['open']) if b else None,
                          'rangeBps': 1e4 * (b['high'] - b['low']) / b['open'] if b else None,
                          'binanceDirection': ('UP' if b['close'] > b['open'] else 'DOWN'
                                               if b['close'] < b['open'] else 'TIE') if b else None})
        previous = m
    for i, current in enumerate(annotated[:-1]):
        following = annotated[i + 1]
        if following['start_us'] != current['end_us']:
            continue
        run_start = i - current['runLength'] + 1
        run_prices = [bars.get(x['start_us']) for x in annotated[run_start:i + 1]]
        run_move = (sum(1e4 * math.log(b['close'] / b['open']) for b in run_prices)
                    if all(run_prices) else None)
        row = {**current, 'targetStartUs': following['start_us'], 'decisionUs': current['end_us'],
               'targetWinner': following['winner'], 'reversed': following['winner'] != current['winner'],
               # Assign a target to its target date, including at midnight.
               'day': following['day'], 'split': following['split'], 'runMoveBps': run_move}
        for n in (3, 6, 12):
            window = annotated[max(0, i - n + 1):i + 1]
            ok = len(window) == n and window[-1]['start_us'] - window[0]['start_us'] == (n - 1) * ROUND
            row[f'upCount{n}'] = sum(x['winner'] == 'UP' for x in window) if ok else None
        price_window = [bars.get(current['start_us'] - j * ROUND) for j in reversed(range(3))]
        atr = atr_by_end.get(current['end_us'])
        row['move3Atr'] = ((price_window[-1]['close'] - price_window[0]['open']) / atr
                          if all(price_window) and atr and atr > 0 else None)
        rows.append(row)
    return annotated, rows, days


def quantile(values, q):
    x = sorted(values)
    if not x:
        return None
    at = (len(x) - 1) * q
    lo, hi = math.floor(at), math.ceil(at)
    return x[lo] + (x[hi] - x[lo]) * (at - lo)


def bootstrap_lift(cases, train_up, seed=7601, repetitions=1500):
    """Resample whole target dates. Sparse-date intervals remain exploratory."""
    grouped = defaultdict(lambda: [0, 0.])
    for row, prediction in cases:
        expected = train_up if prediction == 'UP' else 1 - train_up
        day = grouped[row['day']]
        day[0] += 1
        day[1] += (prediction == row['targetWinner']) - expected
    values = list(grouped.values())
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    draws = []
    for _ in range(repetitions):
        sample = rng.choices(values, k=len(values))
        draws.append(sum(v[1] for v in sample) / sum(v[0] for v in sample))
    return [quantile(draws, .025), quantile(draws, .975)]


def score(cases, train_up, *, bootstrap=False):
    n = len(cases)
    correct = sum(row['targetWinner'] == p for row, p in cases)
    expected = sum(train_up if p == 'UP' else 1 - train_up for _, p in cases) / n if n else None
    return {'n': n, 'correct': correct, 'accuracy': correct / n if n else None,
            'wilson95': wilson(correct, n), 'baselineAccuracy': expected,
            'lift': correct / n - expected if n else None,
            'dayBootstrapLift95': bootstrap_lift(cases, train_up) if bootstrap and n else None,
            'dates': len({row['day'] for row, _ in cases}),
            'predictedUp': sum(p == 'UP' for _, p in cases),
            'predictedDown': sum(p == 'DOWN' for _, p in cases)}


def describe(rows, train_up):
    return score([(r, 'DOWN' if r['winner'] == 'UP' else 'UP') for r in rows], train_up)


def rules():
    result = []
    for n in (2, 3, 4, 5, 6):
        for reverse in (True, False):
            result.append((f'streak{n}_{"reverse" if reverse else "follow"}',
                           f'连续≥{n}局后{"反向" if reverse else "顺向"}',
                           lambda r, n=n, reverse=reverse: (
                               ('DOWN' if r['winner'] == 'UP' else 'UP') if reverse else r['winner']
                           ) if r['runLength'] >= n else None))
    for n, threshold in ((6, 4), (6, 5), (12, 8), (12, 9)):
        result.append((f'imbalance{n}_{threshold}', f'近{n}局同方向≥{threshold}局后反向',
                       lambda r, n=n, threshold=threshold: None if r[f'upCount{n}'] is None else
                       'DOWN' if r[f'upCount{n}'] >= threshold else
                       'UP' if n - r[f'upCount{n}'] >= threshold else None))
    for threshold in (.5, 1., 1.5, 2.):
        result.append((f'amplitude3_{threshold:g}', f'近3局净位移≥{threshold:g}倍ATR14后反向',
                       lambda r, threshold=threshold: None if r['move3Atr'] is None else
                       'DOWN' if r['move3Atr'] >= threshold else
                       'UP' if r['move3Atr'] <= -threshold else None))
    return result


def permutation_check(markets, repetitions=1500, seed=7602):
    """Preserve UP/DOWN counts within date and contiguous segment.

    Statistic counts transitions only within these blocks; no invented gap or
    overnight transitions enter either the observed or shuffled distribution.
    """
    grouped = defaultdict(list)
    for m in markets:
        grouped[(m['day'], m['segment'])].append(m['winner'])
    blocks = [v for v in grouped.values() if len(v) > 1]
    observed = sum(sum(a != b for a, b in zip(v, v[1:])) for v in blocks)
    n = sum(len(v) - 1 for v in blocks)
    if not n:
        return {'transitions': 0, 'pTwoSided': None}
    rng = random.Random(seed)
    draws = []
    for _ in range(repetitions):
        flips = 0
        for v in blocks:
            x = v[:]
            rng.shuffle(x)
            flips += sum(a != b for a, b in zip(x, x[1:]))
        draws.append(flips)
    mean = statistics.mean(draws)
    return {'transitions': n, 'reversals': observed, 'observedRate': observed / n,
            'shuffleMeanRate': mean / n,
            'shuffle95': [quantile(draws, .025) / n, quantile(draws, .975) / n],
            'pTwoSided': (1 + sum(abs(x - mean) >= abs(observed - mean) for x in draws)) / (repetitions + 1),
            'permutations': repetitions, 'seed': seed, 'blocks': len(blocks)}


def analyze(markets, candles):
    annotated, rows, days = sequence_rows(markets, candles)
    train = [m for m in annotated if m['split'] == 'train']
    train_up = sum(m['winner'] == 'UP' for m in train) / len(train)
    splits = ('all', 'train', 'validation', 'test')
    tables, checks = {}, []
    for split in splits:
        chosen = rows if split == 'all' else [r for r in rows if r['split'] == split]
        table = []
        for side in ('UP', 'DOWN'):
            for k in range(1, 10):
                cases = [r for r in chosen if r['winner'] == side and
                         (r['runLength'] == k if k < 9 else r['runLength'] >= k)]
                table.append({'side': side, 'streak': k, 'label': str(k) if k < 9 else '9+',
                              **describe(cases, train_up)})
        tables[split] = table
    for key, name, predict in rules():
        cases = [(r, p) for r in rows if (p := predict(r)) is not None]
        checks.append({'id': key, 'name': name, 'splits': {
            split: score(cases if split == 'all' else [(r, p) for r, p in cases if r['split'] == split],
                         train_up, bootstrap=True) for split in splits}})
    completed_runs = []
    for i, m in enumerate(annotated):
        following = annotated[i + 1] if i + 1 < len(annotated) else None
        if following is None or following['segment'] != m['segment'] or following['winner'] != m['winner']:
            completed_runs.append({'side': m['winner'], 'length': m['runLength'],
                                   'endUs': m['end_us'], 'censoredAtGapOrEnd':
                                   following is None or following['segment'] != m['segment']})
    daily = []
    for day, split in days.items():
        ms = [m for m in annotated if m['day'] == day]
        returns = [m['returnBps'] for m in ms if m['returnBps'] is not None]
        rs = [r for r in rows if r['day'] == day]
        daily.append({'date': day, 'split': split, 'markets': len(ms), 'coverage': len(ms) / 288,
                      'up': sum(m['winner'] == 'UP' for m in ms),
                      'meanAbsoluteReturnBps': statistics.mean(map(abs, returns)) if returns else None,
                      'rmsReturnBps': math.sqrt(statistics.mean(x*x for x in returns)) if returns else None,
                      **describe(rs, train_up)})
    matched = [m for m in annotated if m['binanceDirection'] in ('UP', 'DOWN')]
    return {'markets': annotated, 'transitions': rows, 'days': days,
            'summary': {'settledMarkets': len(annotated), 'adjacentPairs': len(rows),
                        'segments': len({m['segment'] for m in annotated}),
                        'up': sum(m['winner'] == 'UP' for m in annotated),
                        'down': sum(m['winner'] == 'DOWN' for m in annotated),
                        'firstUs': annotated[0]['start_us'], 'lastUs': annotated[-1]['end_us'],
                        'trainingUpRate': train_up, 'binanceMatchedMarkets': len(matched),
                        'binanceDirectionMismatch': sum(m['winner'] != m['binanceDirection'] for m in matched),
                        'binanceMissing': sum(m['returnBps'] is None for m in annotated),
                        'binanceTies': sum(m['binanceDirection'] == 'TIE' for m in annotated),
                        'maxUpRun': max(m['runLength'] for m in annotated if m['winner'] == 'UP'),
                        'maxDownRun': max(m['runLength'] for m in annotated if m['winner'] == 'DOWN')},
            'streakTables': tables, 'ruleComparisons': checks, 'runs': completed_runs,
            'daily': daily, 'permutation': permutation_check(annotated)}
