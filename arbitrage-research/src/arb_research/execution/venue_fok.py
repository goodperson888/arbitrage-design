"""Public-data-only FOK model matching V2's pinned 0.22.0 order encoding.

No signer, wallet, SDK client or order endpoint belongs in this module. The
frozen research liquidity model is intentionally left untouched.
"""
from decimal import Decimal as D, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP

PROFILE = 'v2-fok-v1'
SHARE_DECIMALS = {D('.1'): 3, D('.01'): 4, D('.005'): 5, D('.0025'): 6,
                  D('.001'): 5, D('.0001'): 6}
POLICY = dict(version=PROFILE, orderType='FOK', feeModel='market-rate-exponent',
              encoding='polymarket-client-0.22.0', depthUsagePct=100,
              additionalSlippageLimit=None, metadataMaxAgeMs=30000,
              quantityModel='signed-shares', feeRounding='per-price-level-0.00001')


class OrderRejected(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def number(value, *, minimum=None, maximum=None):
    try:
        if isinstance(value, bool):
            raise ValueError('boolean')
        result = D(str(value))
        if not result.is_finite() or (minimum is not None and result < D(str(minimum))) or (
                maximum is not None and result > D(str(maximum))):
            raise ValueError('range')
        return result
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise OrderRejected('invalid_metadata', '市场执行参数缺失或无效') from exc


def fee_per_share(price, rate, exponent):
    return rate * (price * (1 - price)) ** exponent


def metadata_fee(metadata, market, now):
    if not metadata or metadata.get('status') != 'ready' or not market or (
            metadata.get('marketId') != market['marketId'] or
            metadata.get('conditionId') != market['conditionId'] or
            metadata.get('tokenByOutcome') != market['tokenByOutcome']):
        raise OrderRejected('metadata_unavailable', '等待本场公开费率、价格步长和最小份额')
    if not 0 <= now - int(metadata.get('atUs', 0)) <= 30_000_000:
        raise OrderRejected('metadata_stale', '市场执行参数超过30秒或在决策时间之后')
    return dict(rate=str(number(metadata.get('rate'), minimum=0, maximum=1)),
                exponent=str(number(metadata.get('exponent'), minimum=0, maximum=10)))


def constraints(metadata, market, side, now):
    result = metadata_fee(metadata, market, now)
    row = metadata.get('books', {}).get(side, {})
    if row.get('tokenId') != market['tokenByOutcome'][side]:
        raise OrderRejected('metadata_token_mismatch', '执行参数的Token不属于本场方向')
    tick = number(row.get('tickSize'))
    if tick not in SHARE_DECIMALS:
        raise OrderRejected('unsupported_tick', '价格步长不受V2固定SDK支持')
    result.update(tickSize=str(tick), minShares=str(number(row.get('minShares'), minimum='.000001')),
                  orderType='FOK')
    return result


def legal_cap(strategy_cap, rules):
    tick = number(rules['tickSize'])
    cap = (number(strategy_cap) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    if not tick <= cap <= 1 - tick:
        raise OrderRejected('invalid_cap', '策略限价没有合法价格步长；不自动抬价')
    return cap


def quote_budget(levels, budget, cap, *, rate, exponent):
    """V2's full-budget quote, also used for its theoretical 1U signal probe."""
    left = budget = number(budget, minimum='.01')
    cap, rate, exponent = number(cap), number(rate, minimum=0, maximum=1), number(exponent, minimum=0, maximum=10)
    quantity = principal = fee = worst = D(0)
    for raw_price, raw_size in sorted(levels, key=lambda x: number(x[0])):
        price, size = number(raw_price), number(raw_size, minimum=0)
        if not (0 < price <= cap and size):
            continue
        unit = fee_per_share(price, rate, exponent)
        take = (min(size, left / (price + unit)) / D('.01')).to_integral_value(rounding=ROUND_FLOOR) * D('.01')
        if take <= 0:
            continue
        quantity += take
        principal += take * price
        fee += take * unit
        left -= take * (price + unit)
        worst = price
        if left <= D('.01'):
            break
    if left > D('.01') or not quantity:
        return None
    return {k: str(v) for k, v in dict(quantity=quantity, principal=principal, fee=fee,
        cost=principal+fee, vwap=principal/quantity, effectivePrice=(principal+fee)/quantity,
        worstPrice=worst).items()}


def prepare(levels, budget, strategy_cap, rules):
    budget, cap = number(budget, minimum='.01'), legal_cap(strategy_cap, rules)
    quote = quote_budget(levels, budget, cap, rate=rules['rate'], exponent=rules['exponent'])
    if not quote:
        raise OrderRejected('insufficient_depth', '合法限价内不足完整含费预算')
    unit = fee_per_share(cap, number(rules['rate']), number(rules['exponent']))
    requested = number(quote['principal']).quantize(D('.01'), rounding=ROUND_FLOOR)
    amount = min(requested, budget / (1 + unit / cap)).quantize(D('.01'), rounding=ROUND_FLOOR)
    shares = (amount / cap).quantize(D(10) ** -SHARE_DECIMALS[number(rules['tickSize'])], rounding=ROUND_FLOOR)
    if amount <= 0 or shares <= 0 or amount >= shares * (cap + D('.0001')):
        raise OrderRejected('encoding_precision', 'V2订单取整后不能保持价格保护')
    if shares < number(rules['minShares']):
        raise OrderRejected('minimum_shares', f"编码{shares}份，低于模拟器采用的盘口最小{rules['minShares']}份，不自动加额")
    return dict(profile=PROFILE, orderType='FOK', budget=str(budget), cap=str(cap),
                principal=str(amount), shares=str(shares), makerAmount=str(int(amount*1000000)),
                takerAmount=str(int(shares*1000000)), rules=dict(rules), quote=quote)


def fill_fok(levels, order):
    """Atomic snapshot fill of SIGNED quantity; never spend the leftover budget.

    Actual exchanges can split one level into multiple trade reports. Per-level
    fee rounding is a documented approximation until real reports are present.
    """
    left = target = number(order['shares'], minimum='.000001')
    cap, budget = number(order['cap']), number(order['budget'])
    rules = order['rules']
    rate, exponent = number(rules['rate']), number(rules['exponent'])
    principal = fee = worst = D(0)
    for raw_price, raw_size in sorted(levels, key=lambda x: number(x[0])):
        price, size = number(raw_price), number(raw_size, minimum=0)
        if not (0 < price <= cap and size):
            continue
        take = min(size, left)
        principal += take * price
        fee += (take * fee_per_share(price, rate, exponent)).quantize(D('.00001'), rounding=ROUND_HALF_UP)
        worst = price
        left -= take
        if not left:
            break
    if left:
        raise OrderRejected('fok_not_filled', 'FOK限价内不能完整成交签名份额；零成交，不补单')
    cost = principal + fee
    if cost > budget + D('.000001'):
        raise OrderRejected('budget_exceeded', '含费成交金额超过预算；不模拟成交')
    return {k: str(v) for k, v in dict(quantity=target, principal=principal, fee=fee, cost=cost,
        vwap=principal/target, effectivePrice=cost/target, worstPrice=worst,
        unspentBudget=budget-cost).items()}
