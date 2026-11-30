"""T084 closed five-minute candle signals; account behavior stays in frozen engines."""
from .round_cycles import ROUND, SECOND, direction

PATTERN_RULES = ('EG', 'D10', 'D20', 'DS10', 'DS20')


def body_fraction(bar):
    width = bar['high'] - bar['low']
    return abs(bar['close'] - bar['open']) / width if width > 0 else None


def pattern_trigger(case, rule, bars, lag_seconds=1):
    if rule not in PATTERN_RULES or lag_seconds < 0:
        raise ValueError('unsupported pattern or negative publication lag')
    start = case['startUs']
    current = bars.get(start - ROUND)
    if current is None or current['end_us'] != start:
        return None
    side = direction(current)
    if side is None:
        return None  # An exact open=close candle has no bullish/bearish direction.
    previous = bars.get(start - 2 * ROUND)
    previous_valid = previous is not None and previous['end_us'] == current['open_us']
    if rule == 'EG':
        if not previous_valid or direction(previous) not in ('UP', 'DOWN') or direction(previous) == side:
            return None
        lo, hi = sorted((current['open'], current['close']))
        old_lo, old_hi = sorted((previous['open'], previous['close']))
        if not (lo <= old_lo and hi >= old_hi):
            return None
        entry_side = side
    else:
        fraction = body_fraction(current)
        threshold = .1 if rule.endswith('10') else .2
        if fraction is None or fraction > threshold + 1e-12:
            return None
        if rule.startswith('DS') and (not previous_valid or direction(previous) != side):
            return None
        entry_side = 'DOWN' if side == 'UP' else 'UP'
    return dict(side=entry_side, readyUs=start + lag_seconds * SECOND,
                referenceSide=side, marketId=case['marketId'], source='binance_closed',
                rule=rule, signalOpenUs=current['open_us'], signalEndUs=current['end_us'],
                bodyFraction=body_fraction(current), candle=dict(current),
                precedingCandle=dict(previous) if previous_valid else None)
