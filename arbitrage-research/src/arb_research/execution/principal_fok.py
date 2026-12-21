"""Independent hypothetical BUY FOK cohort. No live SDK, config or order IO.

The 1U maker floor is a versioned scenario assumption, not a venue lookup.
A visible book cannot establish exchange acceptance of a sub-minimum FOK.
"""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

from . import venue_fok as fok

PROFILE = 'v2-fok-principal-v2'
POLICY = dict(fok.POLICY, version=PROFILE, amountMode='principal', amountPolicyVersion=2,
              minOrderPolicy='venue', assumedMinPrincipal='1', roundingBuffer='0.001',
              belowMinShares='conditional-simulation-only', inventoryProbe='total-1U',
              sourceFutureToleranceMs=0)
CENT = D('.01')


def fee_ratio(cap, rate, exponent):
    # V2 amounts v2: bound fee / USDC at any eligible fill, not just at cap.
    if not rate or exponent == 1:
        return rate
    lower = D('.000001')
    price = lower if exponent < 1 else min(cap, max(lower, (exponent - 1) / (2 * exponent - 1)))
    return fok.fee_per_share(price, rate, exponent) / price


def encode(nominal, strategy_cap, rules):
    """Freeze signed quantity and total risk before the delayed depth check."""
    nominal = fok.number(nominal, minimum='.01')
    principal = nominal.quantize(CENT, rounding=ROUND_FLOOR)
    if principal < D(POLICY['assumedMinPrincipal']):
        raise fok.OrderRejected('minimum_principal', '低于本对照假设的最低编码本金1U，不自动加额')
    tick = fok.number(rules.get('tickSize'))
    if tick not in fok.SHARE_DECIMALS:
        raise fok.OrderRejected('unsupported_tick', '不支持的价格步长')
    cap = fok.legal_cap(strategy_cap, rules)
    shares = (principal / cap).quantize(D(10) ** -fok.SHARE_DECIMALS[tick], rounding=ROUND_FLOOR)
    rate = fok.number(rules.get('rate'), minimum=0, maximum=1)
    exponent = fok.number(rules.get('exponent'), minimum=0, maximum=10)
    ratio = fee_ratio(cap, rate, exponent)
    reserve = ((principal * ratio + D(POLICY['roundingBuffer'])).quantize(CENT, rounding=ROUND_CEILING)
               if ratio else D(0))
    budget = principal + reserve
    unit = fok.fee_per_share(cap, rate, exponent)
    if (not shares or principal >= shares * (cap + D('.0001')) or
            (budget / (1 + unit / cap)).quantize(CENT, rounding=ROUND_FLOOR) < principal):
        raise fok.OrderRejected('encoding_precision', '无法保留编码本金或价格保护，不自动调整金额')
    return dict(profile=PROFILE, orderType='FOK', nominalAmount=str(nominal), amountMode='principal',
                amountPolicyVersion=2, principal=str(principal), feeReserve=str(reserve), budget=str(budget),
                cap=str(cap), shares=str(shares), makerAmount=str(int(principal*1_000_000)),
                takerAmount=str(int(shares*1_000_000)), rules=dict(rules),
                minimumWarning=shares < fok.number(rules.get('minShares'), minimum='.000001'))


def verify(position, rules):
    """Validate persisted evidence, including the warning and fee reservation."""
    if not position.get('nominalAmount') or not position.get('strategyCap'):
        raise fok.OrderRejected('missing_order_evidence', '缺少原始本金或策略限价，不补成交')
    expected = encode(position['nominalAmount'], position['strategyCap'], rules)
    if (expected != position.get('executionOrder') or position.get('executionRules') != rules or
            any(position.get(k) != expected[k] for k in ('budget', 'feeReserve', 'amountMode', 'cap'))):
        raise fok.OrderRejected('missing_order_evidence', '本金、手续费预留或编码证据不一致，不补成交')
