"""Frozen analyze_atr_candidates.py semantics, shared by historical and configured experiments."""
import math
from . import MINUTE


def aggregate_fives(bars):
    result, bucket = [], []
    for b in bars:
        if bucket and (b['open_us'] != bucket[-1]['end_us'] or
                       b['open_us'] // (5 * MINUTE) != bucket[0]['open_us'] // (5 * MINUTE)):
            bucket = []
        bucket.append(b)
        if len(bucket) == 5 and bucket[0]['open_us'] % (5 * MINUTE) == 0:
            result.append({'open_us': bucket[0]['open_us'], 'end_us': b['end_us'],
                           'open': bucket[0]['open'], 'high': max(x['high'] for x in bucket),
                           'low': min(x['low'] for x in bucket), 'close': b['close']})
            bucket = []
    return result


def build_atr(bars, period=14, rank_window=60):
    times, values, trs, atrs, previous = [], [], [], [], None
    tr_sum = atr = None
    for b in bars:
        if previous is None or b['open_us'] != previous['end_us']:
            trs, atrs, tr_sum, atr = [], [], None, None
        tr = (max(b['high'] - b['low'], abs(b['high'] - previous['close']),
                  abs(b['low'] - previous['close'])) if previous else b['high'] - b['low'])
        trs.append(tr)
        if tr_sum is None:
            if len(trs) == period:
                tr_sum = sum(trs); atr = tr_sum / period
        else:
            atr = (atr * (period - 1) + tr) / period
        atrs.append(atr)
        rank = None
        usable = [x for x in atrs[-rank_window:] if x is not None]
        if atr is not None and usable:
            rank = sum(x <= atr + 1e-15 for x in usable) / len(usable)
        values.append({'barEndUs': b['end_us'], 'atr': atr, 'tr': tr, 'rank': rank,
                       'atrBps': 10000 * atr / b['close'] if atr and b['close'] else None,
                       'close': b['close'],
                       'return': math.log(b['close'] / previous['close']) if previous and previous['close'] > 0 else None,
                       'previousTrAtr': (trs[-2] / atrs[-2] if len(trs) >= 2 and atrs[-2] else None)})
        times.append(b['end_us']); previous = b
    return times, values
