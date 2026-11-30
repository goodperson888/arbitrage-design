"""Frozen analyze_supertrend_timeframes.py semantics, shared by historical and configured experiments."""
import math
from . import MINUTE
TIMEFRAMES = (1, 5, 15)


def build_supertrend(bars, timeframe, period=14, factor=3.):
    """T070 recursion with an explicit bar duration, leaving frozen code intact."""
    if timeframe not in TIMEFRAMES or period < 1 or factor <= 0:
        raise ValueError('invalid Supertrend parameters')
    times, values, seed = [], [], []
    previous = None
    atr = upper = lower = direction = None
    confirmed = False
    for bar in bars:
        if bar['open_us'] % (timeframe * MINUTE) or bar['end_us'] - bar['open_us'] != timeframe * MINUTE:
            raise ValueError('wrong timeframe bar')
        if previous is None or bar['open_us'] != previous['end_us']:
            previous = None
            atr = upper = lower = direction = None
            seed, confirmed = [], False
        tr = bar['high'] - bar['low']
        if previous is not None:
            tr = max(tr, abs(bar['high'] - previous['close']), abs(bar['low'] - previous['close']))
        if atr is None:
            seed.append(tr)
            if len(seed) == period:
                atr = math.fsum(seed) / period
        else:
            atr = (atr * (period - 1) + tr) / period
        flip = None
        if atr is not None:
            midpoint = (bar['high'] + bar['low']) / 2
            basic_upper, basic_lower = midpoint + factor * atr, midpoint - factor * atr
            old_direction = direction
            upper = basic_upper if upper is None or basic_upper < upper or previous['close'] > upper else upper
            lower = basic_lower if lower is None or basic_lower > lower or previous['close'] < lower else lower
            if direction is None:
                direction = 'DOWN'
            elif direction == 'DOWN' and bar['close'] > upper:
                direction = 'UP'
            elif direction == 'UP' and bar['close'] < lower:
                direction = 'DOWN'
            if old_direction is not None and direction != old_direction:
                flip, confirmed = direction, True
        line = lower if direction == 'UP' else upper if direction == 'DOWN' else None
        values.append({'barEndUs': bar['end_us'], 'close': bar['close'], 'atr': atr, 'tr': tr,
                       'upper': upper, 'lower': lower, 'line': line, 'rawDirection': direction,
                       'direction': direction if confirmed and atr is not None and atr > 0 else None,
                       'flip': flip if atr is not None and atr > 0 else None})
        times.append(bar['end_us'])
        previous = bar
    return times, values
