"""Frozen analyze_supertrend_timeframes.py semantics, shared by historical and configured experiments."""
from collections import defaultdict
from . import MINUTE
TIMEFRAMES = (1, 5, 15)


def aggregate_bars(bars, minutes):
    """Keep only complete UTC-aligned groups; never roll across a missing minute."""
    if minutes not in TIMEFRAMES:
        raise ValueError('unsupported timeframe')
    groups = defaultdict(list)
    previous = None
    width = minutes * MINUTE
    for bar in bars:
        if (bar['open_us'] % MINUTE or bar['end_us'] - bar['open_us'] != MINUTE
                or previous is not None and bar['open_us'] <= previous):
            raise ValueError('minute bars must be aligned, ordered and unique')
        if not (0 < bar['low'] <= min(bar['open'], bar['close']) <= max(bar['open'], bar['close']) <= bar['high']):
            raise ValueError('invalid OHLC')
        groups[bar['open_us'] // width * width].append(bar)
        previous = bar['open_us']
    result, rejected = [], 0
    for start, rows in sorted(groups.items()):
        if len(rows) != minutes or any(r['open_us'] != start + i * MINUTE for i, r in enumerate(rows)):
            rejected += 1
            continue
        result.append({'open_us': start, 'end_us': start + width, 'open': rows[0]['open'],
                       'high': max(r['high'] for r in rows), 'low': min(r['low'] for r in rows),
                       'close': rows[-1]['close']})
    return result, {'inputMinuteBars': len(bars), 'completeBars': len(result), 'rejectedIncompleteBuckets': rejected}
