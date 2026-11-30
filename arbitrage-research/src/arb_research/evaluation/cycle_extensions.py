"""Exact long-streak triggers and gap-aware loss audits for T079."""
from .round_cycles import ROUND, SECOND, direction


def extended_trigger(case, rule, source, bars, official, lag_seconds=1):
    if rule == 'F1':
        k = 1
    elif rule in tuple(f'R{n}' for n in range(2, 8)):
        k = int(rule[1:])
    else:
        raise ValueError('unsupported exact streak')
    start = case['startUs']
    times = [start - i*ROUND for i in range(1, k+2)]
    if source == 'binance_closed':
        history = [bars.get(t) for t in times]
        sides = [direction(b) for b in history]
        ready = start + lag_seconds*SECOND
    elif source == 'official':
        history = [official.get(t) for t in times]
        if any(m is None or m['availableUs'] is None for m in history):
            return None
        sides = [m['winner'] for m in history]
        ready = max(start, *(m['availableUs'] for m in history))
    else:
        raise ValueError('unknown direction source')
    reference = sides[0]
    if (reference not in ('UP', 'DOWN') or any(s != reference for s in sides[:k])
            or sides[k] not in ('UP', 'DOWN') or sides[k] == reference):
        return None
    side = reference if rule == 'F1' else ('DOWN' if reference == 'UP' else 'UP')
    return {'side': side, 'readyUs': ready, 'referenceSide': reference,
            'marketId': case['marketId'], 'source': source}


def contiguous_segments(cases):
    segments, previous, segment = {}, None, 0
    for case in cases:
        if previous is not None and case['startUs'] < previous:
            raise ValueError('overlapping or unordered target markets')
        if previous is None or previous != case['startUs']:
            segment += 1
        if case['endUs']-case['startUs'] != ROUND:
            raise ValueError('target market is not five minutes')
        segments[case['startUs']] = segment
        previous = case['endUs']
    return segments


def loss_continuity(ledger, segments):
    longest, run, previous_segment = [], [], None
    for index, entry in enumerate(ledger, 1):
        segment = segments[entry['startUs']]
        if segment != previous_segment or entry['won']:
            run = []
        previous_segment = segment
        if not entry['won']:
            run.append({'accountTradeIndex': index, 'marketId': entry['marketId'],
                        'startUs': entry['startUs'], 'endUs': entry['endUs'],
                        'executionUs': entry['executionUs'], 'side': entry['side'],
                        'winner': entry['winner'], 'budget': entry['budget'],
                        'vwap': entry['vwap'], 'pnl': entry['pnl'],
                        'cycleId': entry['cycleId'], 'segment': segment})
        if len(run) > len(longest):
            longest = list(run)
    return {'maxConsecutiveLossesWithinSegment': len(longest),
            'longestContinuousLossRun': longest}
