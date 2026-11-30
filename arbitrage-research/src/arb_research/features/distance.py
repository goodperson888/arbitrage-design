"""Historical causal research semantics, shared without script imports."""
import math


def distance_time_score(spot, anchor, atr, remaining, side):
    if spot <= 0 or anchor <= 0 or atr is None or atr <= 0 or remaining <= 0:
        return None
    sign = 1 if side == 'UP' else -1
    return sign * (spot - anchor) / (atr * math.sqrt(remaining / 60))
