"""Copy-on-divergence paper controls. The original account is always authoritative."""
from copy import deepcopy


def fork(a, now):
    if a['stopped'] or a['sizing'] != 'martin11' or not (a['step'] or a['position']):
        return None
    b = deepcopy(a)
    b.update(id=a['id']+'|keep', forkUs=now, forkStep=a['step'],
             priorResets=a['gapRounds'], gapPending=False)
    return b


def status(reset, keep):
    return ('both_stop' if keep else 'keep_only') if reset else ('reset_only' if keep else 'both')


def brief(a):
    result = {k:a.get(k) for k in ('wins','losses','pnl','maxDrawdown','maxLossStreak',
        'maxSegmentLossStreak','completedPnl','completedRounds','cyclePnl','gapPnl','gapRounds',
        'step','stopped','stopReason','capLossCycles','cash','noFills','fills','maxBudget',
        'negativeWinCycles','lossStreak','cycleTrades','failurePnl','stopPnl')}
    p = a.get('position')
    return dict(result, pending=bool(a.get('pending')),position=dict(side=p['side'],cost=p['cost']) if p else None)


def projection(a, b):
    # A reset before deployment cannot be undone by cloning today's balance.
    prior = b['priorResets'] if b else a['gapRounds']
    state = status(a['stopped'], (b or a)['stopped'])
    return dict(state='pending' if prior and not b else state,
                prior=prior, fork=b and b['forkUs'], level=b and b['forkStep']+1,
                keep=brief(b) if b else None)
