"""Frozen analyze_ema_filters.py semantics, shared by historical and configured experiments."""
import math
from collections import defaultdict
from bisect import bisect_right
from . import MINUTE, SECOND


def merge_bars(warmup, original):
    rows, overlaps = {}, 0
    for bar in warmup + original:
        at = bar['open_us']
        if at in rows:
            if rows[at] != bar:
                raise ValueError('overlapping bars differ')
            overlaps += 1
        rows[at] = bar
    return [rows[k] for k in sorted(rows)], overlaps


def aggregate_bars(bars, minutes):
    """Complete UTC buckets only; invalid input fails rather than being filled."""
    if minutes not in (15, 60):
        raise ValueError('unsupported EMA timeframe')
    width = minutes * MINUTE
    groups, previous = defaultdict(list), None
    for b in bars:
        if (b['open_us'] % MINUTE or b['end_us'] - b['open_us'] != MINUTE
                or previous is not None and b['open_us'] <= previous):
            raise ValueError('minute bars must be aligned, ordered and unique')
        vals = [b[k] for k in ('open', 'high', 'low', 'close')]
        if (not all(math.isfinite(v) and v > 0 for v in vals)
                or b['low'] > min(b['open'], b['close'])
                or b['high'] < max(b['open'], b['close']) or b['high'] < b['low']):
            raise ValueError('invalid OHLC')
        groups[b['open_us'] // width * width].append(b)
        previous = b['open_us']
    result = []
    for start, rows in sorted(groups.items()):
        if len(rows) != minutes or any(r['open_us'] != start + i * MINUTE for i, r in enumerate(rows)):
            continue
        result.append({'open_us': start, 'end_us': start + width, 'open': rows[0]['open'],
                       'high': max(r['high'] for r in rows), 'low': min(r['low'] for r in rows),
                       'close': rows[-1]['close']})
    return result, {'completeBars': len(result), 'incompleteBuckets': len(groups) - len(result)}


def build_ema(bars, minutes, period=20):
    times, rows, seed = [], [], []
    ema = previous_end = None
    for bar in bars:
        if previous_end is None or bar['open_us'] != previous_end:
            seed, ema = [], None
        prev = ema
        if ema is None:
            seed.append(bar['close'])
            if len(seed) == period:
                ema = sum(seed) / period
        else:
            ema += 2. / (period + 1) * (bar['close'] - ema)
        ready = ema is not None and prev is not None
        e = ('UP' if bar['close'] > ema else 'DOWN' if bar['close'] < ema else None) if ready else None
        slope = ('UP' if ema > prev else 'DOWN' if ema < prev else None) if ready else None
        end = bar['end_us']
        rows.append({'barEndUs': end, 'availableUs': end + SECOND,
                     'expiresUs': end + minutes * MINUTE, 'ema': ema, 'previousEma': prev,
                     'close': bar['close'], 'ready': ready, 'E': e, 'ES': e if e == slope else None})
        times.append(end + SECOND)
        previous_end = end
    return times, rows


def row_at(series, at):
    j = bisect_right(series[0], at) - 1
    if j < 0:
        return None
    row = series[1][j]
    return row if row['availableUs'] <= at < row['expiresUs'] else None


def allows(variant, side, features):
    if variant == 'NONE':
        return True
    tf, mode = variant.split('-')
    row = features[int(tf[:-1])]
    return bool(row and row['ready'] and (mode == 'X' or row[mode] == side))
