"""Reconcile archived martingale rounds without changing trading or sizing rules."""
from collections import Counter, defaultdict
from math import isclose


def old_rounds(row):
    """Older summaries cannot separate cap-failed closed rounds from winners."""
    failed = row['capLossCycles']
    stopped = bool(row.get('rejections', {}).get('bankroll_stop'))
    tail = row['unfinishedCyclePnl']
    closed = row['netPnl'] - tail
    return dict(completedPnl=closed if not failed else None,
                completedRounds=row['closedCycles'] - failed,
                negativeWinningRounds=row['negativeWinningCycles'],
                mixedClosedPnl=closed if failed else 0.,
                failurePnl=None if failed else 0., failures=failed,
                stopPnl=tail if stopped else 0., stopped=stopped,
                gapPnl=None, gapRounds=None,
                unfinishedPnl=0. if stopped else tail,
                unfinishedLosses=0 if stopped else row['unfinishedCycleTrades'],
                stopLosses=row['unfinishedCycleTrades'] if stopped else 0,
                maxChainLosses=None, partitionComplete=not bool(failed),
                gapHandling='legacy_no_gap_reset')


def chain_rounds(row, chains):
    parts, counts = defaultdict(float), Counter()
    allowed = {'first_win', 'eleven_losses', 'bankroll_stop', 'data_gap', 'open_at_data_end'}
    for chain in chains:
        if chain['status'] not in allowed:
            raise ValueError(f"not a martingale chain: {chain['status']}")
        parts[chain['status']] += chain['pnl']
        counts[chain['status']] += 1
    if not isclose(sum(parts.values()), row['netPnl'], abs_tol=1e-7):
        raise ValueError('chain P&L does not reconcile to the account')
    if sum(c['trades'] for c in chains) != row['n']:
        raise ValueError('chain trade count does not reconcile')
    tail = [c for c in chains if c['status'] == 'open_at_data_end']
    if len(tail) > 1:
        raise ValueError('multiple end-of-data chains')
    return dict(completedPnl=parts['first_win'], completedRounds=counts['first_win'],
                negativeWinningRounds=sum(c['status'] == 'first_win' and c['pnl'] < -1e-8 for c in chains),
                mixedClosedPnl=0., failurePnl=parts['eleven_losses'],
                failures=counts['eleven_losses'], stopPnl=parts['bankroll_stop'],
                stopped=bool(row['stopped']), gapPnl=parts['data_gap'],
                gapRounds=counts['data_gap'], unfinishedPnl=parts['open_at_data_end'],
                unfinishedLosses=tail[0]['losses'] if tail else 0,
                stopLosses=max((c['losses'] for c in chains if c['status'] == 'bankroll_stop'), default=0),
                maxChainLosses=max((c['losses'] for c in chains), default=0),
                gapFlaggedWinningRounds=sum(c['status'] == 'first_win' and c['gapAbandoned'] for c in chains),
                partitionComplete=True, gapHandling='terminate_at_observed_gap')


def eligible(row, accounting):
    return bool(row['n'] and row['maxConsecutiveLosses'] < 11
                and not accounting['failures'] and not accounting['stopped']
                and (accounting['maxChainLosses'] or 0) < 11)
