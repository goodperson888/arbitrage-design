"""Frozen analyze_martingale_candidates.py semantics, shared by historical and configured experiments."""
import math
from bisect import bisect_right
from . import MINUTE, SECOND


def build_indicators(bars):
    """Wilder RSI(14), closed 5m EMA12/26, trailing closed-minute volatility."""
    fives, bucket = [], []
    for b in bars:
        if bucket and (b['open_us'] != bucket[-1]['end_us'] or b['open_us'] // (5 * MINUTE) != bucket[0]['open_us'] // (5 * MINUTE)):
            bucket = []
        bucket.append(b)
        if len(bucket) == 5 and bucket[0]['open_us'] % (5 * MINUTE) == 0:
            fives.append((b['end_us'], b['close']))
            bucket = []
    five_times, trends = [], []
    segment, e12, e26, prev = [], None, None, None
    for at, close in fives:
        if prev is not None and at - prev != 5 * MINUTE:
            segment, e12, e26 = [], None, None
        segment.append(close)
        if len(segment) == 12:
            e12 = sum(segment[-12:]) / 12
        elif e12 is not None:
            e12 += 2 / 13 * (close - e12)
        if len(segment) == 26:
            e26 = sum(segment[-26:]) / 26
        elif e26 is not None:
            e26 += 2 / 27 * (close - e26)
        five_times.append(at)
        trends.append(None if e26 is None else ('UP' if e12 > e26 else 'DOWN' if e12 < e26 else None))
        prev = at

    times, values = [], []
    closes, changes, rsis = [], [], []
    gain = loss = previous_rsi = None
    state = None
    prev_end = None
    for b in bars:
        if prev_end is not None and b['open_us'] != prev_end:
            closes, changes, rsis = [], [], []
            gain = loss = previous_rsi = state = None
        delta = b['close'] - closes[-1] if closes else None
        closes.append(b['close'])
        rsi = None
        if delta is not None:
            changes.append(delta)
            if len(changes) == 14:
                gain = sum(max(x, 0) for x in changes) / 14
                loss = sum(max(-x, 0) for x in changes) / 14
            elif len(changes) > 14:
                gain = (gain * 13 + max(delta, 0)) / 14
                loss = (loss * 13 + max(-delta, 0)) / 14
            if gain is not None:
                rsi = 50. if gain == loss == 0 else 100. if loss == 0 else 100 - 100 / (1 + gain / loss)
        m2 = m3 = None
        if rsi is not None:
            if rsi >= 80:
                state = 'DOWN'
            elif rsi <= 20:
                state = 'UP'
            if previous_rsi is not None:
                if previous_rsi >= 80 > rsi and delta < 0:
                    m2 = 'DOWN'
                elif previous_rsi <= 20 < rsi and delta > 0:
                    m2 = 'UP'
                j = bisect_right(five_times, b['end_us']) - 1
                trend = trends[j] if j >= 0 and b['end_us'] - five_times[j] < 5 * MINUTE else None
                if trend == 'UP' and previous_rsi < 50 <= rsi and any(x <= 45 for x in rsis[-3:]) and delta > 0:
                    m3 = 'UP'
                elif trend == 'DOWN' and previous_rsi > 50 >= rsi and any(x >= 55 for x in rsis[-3:]) and delta < 0:
                    m3 = 'DOWN'
            previous_rsi = rsi
            rsis.append(rsi)
        sigma = None
        if len(closes) >= 61:
            returns = [math.log(v / u) for u, v in zip(closes[-61:-1], closes[-60:])]
            sigma = max(.00005, math.sqrt(sum(x * x for x in returns) / 60))
        times.append(b['end_us'])
        values.append({'rsi': rsi, 'M1': state, 'M2': m2, 'M3': m3, 'sigma': sigma,
                       'close': b['close'], 'barEndUs': b['end_us']})
        prev_end = b['end_us']
    return times, values


def indicator_at(indicators, at):
    times, values = indicators
    j = bisect_right(times, at) - 1
    return values[j] if j >= 0 and 0 <= at - times[j] < MINUTE else None
