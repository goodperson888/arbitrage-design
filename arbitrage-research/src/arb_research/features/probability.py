"""Frozen analyze_martingale_candidates.py semantics, shared by historical and configured experiments."""
import math


def probability_price_cap(probability):
    """Known at decision time; enforces edge on every possible filled share."""
    lo, hi = 0., .5
    for _ in range(45):
        mid = (lo + hi) / 2
        if mid + .07 * mid * (1 - mid) <= probability - .05:
            lo = mid
        else:
            hi = mid
    return lo


def probability_feature(cross, indicator, remaining):
    if cross is None or indicator is None or indicator['sigma'] is None or remaining <= 0:
        return None
    z = math.log(cross[2] / cross[3]) / (indicator['sigma'] * math.sqrt(remaining / 60))
    return max(-8., min(8., z))


def predict(model, z):
    if not model or z is None:
        return None
    score = max(-30., min(30., model['intercept'] + model['slope'] * z))
    return 1 / (1 + math.exp(-score))
