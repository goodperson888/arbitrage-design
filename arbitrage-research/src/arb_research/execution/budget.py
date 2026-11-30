"""Frozen analyze_martingale_candidates.py semantics, shared by historical and configured experiments."""
import math
EXECUTION_MODEL_VERSION = "t065-budget-v1"


def buy_budget(levels, budget, fee_mult=1., cap=.5):
    remaining, quantity, principal, fee, worst = budget, 0., 0., 0., 0.
    for price, size in sorted((float(p), float(q)) for p, q in levels):
        if not (0 < price <= cap + 1e-10 and size > 0):
            continue
        unit_fee = .07 * fee_mult * price * (1 - price)
        take = math.floor((min(size, remaining / (price + unit_fee)) + 1e-10) * 100) / 100
        if take <= 0:
            continue
        quantity += take
        principal += take * price
        fee += take * unit_fee
        remaining -= take * (price + unit_fee)
        worst = price
        if remaining <= .01 + 1e-9:
            break
    if remaining > .01 + 1e-9 or quantity <= 0:
        return None
    return {'quantity': quantity, 'principal': principal, 'fee': fee, 'cost': principal + fee,
            'vwap': principal / quantity, 'effectivePrice': (principal + fee) / quantity, 'worst': worst}
