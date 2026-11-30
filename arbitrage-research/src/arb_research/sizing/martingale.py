"""Frozen analyze_martingale_candidates.py semantics, shared by historical and configured experiments."""
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from ..features import SECOND
from ..execution.budget import buy_budget
from ..evaluation.statistics import wilson
SIZING_MODEL_VERSION = "t065-finite-doubling-v1"

def local(us):
    return datetime.fromtimestamp(us / SECOND, ZoneInfo("Asia/Shanghai")).isoformat()


def replay(entries, rounds=1, bankroll=100., settlement_delay=60, fee_mult=1.):
    """Only settled past outcomes affect the next budget; never scale a fill."""
    pnl = peak = drawdown = fees = spent = cycle_pnl = 0.
    available = step = streak = max_streak = wins = negative_win_cycles = cap_hits = cycles = 0
    losses_followed = losses_followed_by_loss = 0
    previous_won = None
    ledger, reasons, daily = [], Counter(), defaultdict(lambda: [0., 0., 0])
    max_budget = 0.
    for e in sorted(entries, key=lambda r: r['executionUs']):
        if e['executionUs'] < available:
            reasons['waiting_for_settlement'] += 1
            continue
        budget = float(2 ** step)
        if budget > bankroll + pnl + 1e-9:
            reasons['bankroll_stop'] += 1
            break
        planned = buy_budget(e.get('decisionLevels', e['levels']), budget, fee_mult)
        if planned is None:
            reasons['insufficient_decision_depth'] += 1
            continue
        fill = buy_budget(e['levels'], budget, fee_mult)
        if fill is None:
            reasons['insufficient_full_stake_depth'] += 1
            continue
        if fee_mult == 1. and e['odds'] == 'net_cost_le_050' and fill['effectivePrice'] > .50 + 1e-9:
            reasons['resized_price_constraint'] += 1
            continue
        if fee_mult == 1. and e['strategy'] == 'M6' and (e['pOutcome'] is None or e['pOutcome'] - fill['effectivePrice'] < .05 - 1e-9):
            reasons['resized_probability_edge'] += 1
            continue
        net = (fill['quantity'] if e['won'] else 0.) - fill['cost']
        pnl += net; cycle_pnl += net; spent += fill['cost']; fees += fill['fee']
        peak = max(peak, pnl); drawdown = max(drawdown, peak - pnl)
        max_budget = max(max_budget, budget)
        if previous_won is False:
            losses_followed += 1
            losses_followed_by_loss += int(not e['won'])
        previous_won = e['won']
        streak = 0 if e['won'] else streak + 1
        max_streak = max(max_streak, streak)
        wins += int(e['won'])
        available = max(e['endUs'] + settlement_delay * SECOND, e.get('labelAvailableUs') or 0)
        day = local(e['executionUs'])[:10]
        daily[day][0] += net; daily[day][1] += fill['cost']; daily[day][2] += 1
        ledger.append({'marketId': e['marketId'], 'entryTime': local(e['executionUs']),
                       'executionUs': e['executionUs'], 'side': e['side'], 'remaining': e['remaining'],
                       'round': step + 1, 'budget': budget, 'won': e['won'], **fill,
                       'pnl': net, 'cumulativePnl': pnl, 'cashAfterSettlement': bankroll + pnl,
                       'cyclePnlAtTrade': cycle_pnl})
        cap_loss = not e['won'] and step + 1 >= rounds
        if e['won'] or cap_loss:
            cycles += 1
            negative_win_cycles += int(e['won'] and cycle_pnl < -1e-8)
            cap_hits += int(cap_loss and rounds > 1)
            step = 0; cycle_pnl = 0.
        else:
            step += 1
    n = len(ledger)
    prices = [r['vwap'] for r in ledger]
    summary = {'n': n, 'wins': wins, 'losses': n - wins, 'winRate': wins / n if n else None,
               'winRateCI95': wilson(wins, n), 'netPnl': pnl, 'spent': spent, 'fees': fees,
               'roi': pnl / spent if spent else None, 'maxDrawdown': drawdown,
               'maxConsecutiveLosses': max_streak, 'maxBudget': max_budget,
               'lossFollowCount': losses_followed,
               'lossAfterLoss': losses_followed_by_loss / losses_followed if losses_followed else None,
               'closedCycles': cycles, 'negativeWinningCycles': negative_win_cycles,
               'capLossCycles': cap_hits, 'unfinishedCycleTrades': step, 'unfinishedCyclePnl': cycle_pnl,
               'startingBankroll': bankroll, 'endingBankroll': bankroll + pnl,
               'settlementDelaySeconds': settlement_delay, 'feeMultiplier': fee_mult,
               'rejections': dict(reasons), 'averageVwap': sum(prices) / n if n else None,
               'daily': dict(daily)}
    return summary, ledger
