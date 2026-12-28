"""Read-only accounting. Never infer historical venue terms from a current rate."""
from decimal import Decimal as D, InvalidOperation
from math import fsum, isclose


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


def risk_review(trades, newest_rounds, event):
    """Partition only settlements in (peak, trough], never charge a later reset twice."""
    start, end = event['startTs'], event['endTs']
    settled = [t for t in trades if t['pnl'] is not None]
    if (sum(r['trades'] for r in newest_rounds) != len(settled)
            or any(t.get('sequence') is None or t.get('releaseUs') is None for t in settled)
            or (end is not None and start is None)):
        return {'verified': False}
    settled.sort(key=lambda t: t['sequence'])
    report = dict(verified=True, maxRoundLoss=0, worstNet=0, gapRounds=0, gapPnl=0,
                  openPnl=0, openTrades=0, breakdown={}, trades=0, wins=0, losses=0)
    offset = 0
    for r in reversed(newest_rounds):
        batch = settled[offset:offset+r['trades']]
        offset += r['trades']
        if not batch or not isclose(fsum(float(t['pnl']) for t in batch), r['pnl'], abs_tol=1e-8):
            return {'verified': False}
        if r['kind']=='gap':
            report['gapRounds'] += 1
            report['gapPnl'] += r['pnl']
        if r['open']:
            report.update(openPnl=r['pnl'],openTrades=r['trades'])
        report['worstNet'] = min(report['worstNet'],r['pnl'])
        balance = 0.0
        count = 0
        change = 0.0
        for i, t in enumerate(batch,1):
            value = float(t['pnl'])
            balance += value
            if -balance > report['maxRoundLoss']:
                report.update(maxRoundLoss=-balance, roundStart=r['startTs'], roundLow=t['releaseUs'],
                              roundTrades=i, roundNet=r['pnl'], roundKind=r['kind'])
            if end is None or not start < t['releaseUs'] <= end:
                continue
            count += 1
            change += value
            report['wins' if t['won'] else 'losses'] += 1
        if not count:
            continue
        # A later winning bet or later gap was not part of this drawdown.
        if r['open'] or r['endTs'] > end:
            kind = 'openAtLow'
        elif count != len(batch):
            kind = 'partial'
        elif r['kind']=='win' and r['pnl'] < -1e-10:
            kind = 'shortfall'
        else:
            kind = r['kind']
        group = report['breakdown'].setdefault(kind,dict(rounds=0,trades=0,pnl=0))
        group['rounds'] += 1
        group['trades'] += count
        group['pnl'] += change
        report['trades'] += count
    net = fsum(g['pnl'] for g in report['breakdown'].values())
    if not isclose(net, -event['lossU'], abs_tol=1e-8):
        return {'verified': False}
    return report
