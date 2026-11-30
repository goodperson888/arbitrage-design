"""Frozen analyze_martingale_candidates.py semantics, shared by historical and configured experiments."""
import math


def wilson(wins, n):
    if not n:
        return None
    z = 1.95996398454
    p = wins / n; den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [center - half, center + half]
