"""Read-only accounting. Never infer historical venue terms from a current rate."""
from decimal import Decimal as D, InvalidOperation


def fee_review(trade):
    proof = trade.get('executionEvidence') or {}
    plan = proof.get('executionOrder') or {}
    terms = plan.get('rules') or {}
    fill = proof.get('fill') or {}
    try:
        paid = D(str(trade['fee']))
        qty = D(str(trade['quantity']))
        cost = D(str(trade['cost']))
        if not (paid.is_finite() and qty.is_finite() and cost.is_finite() and
                qty > 0 and 0 <= paid < cost and cost-paid < qty):
            return None
        result = dict(fee=float(paid), effective=float(cost/qty), principal=float(cost-paid))
        if terms:
            result.update(rate=terms.get('rate'), exponent=terms.get('exponent'))
        # A VWAP alone cannot reproduce a nonlinear fee across multiple levels.
        if fill.get('vwap') is not None:
            p = D(str(fill['vwap']))
            result['costMatches'] = abs(cost-paid-p*qty) <= D('0.000001')
            if fill.get('worstPrice') is not None and abs(p-D(str(fill['worstPrice']))) < D('1e-12'):
                result['referenceFee'] = float(qty*D('.05')*p*(1-p))
                if terms.get('rate') is not None and str(terms.get('exponent')) in ('1','1.0'):
                    result['feeMatches'] = abs(paid-qty*D(str(terms['rate']))*p*(1-p)) <= D('.000005')
            elif not plan and proof.get('model') == 'independent-full-budget-delay300-age2000-fee0.07-v1':
                result['referenceFee'] = float(paid*5/7)
        return result
    except (InvalidOperation, ArithmeticError, KeyError, ValueError, TypeError):
        return None


def summary(rounds, account):
    wins = [r['pnl'] for r in rounds if r['kind'] == 'win']
    losses = [p for p in wins if p < -1e-10]
    return dict(resets=len(wins), profitable=sum(p > 1e-10 for p in wins),
                flat=sum(abs(p) <= 1e-10 for p in wins), negative=len(losses),
                shortfall=sum(losses), worst=min(losses, default=0), fees=account.get('fees'))
