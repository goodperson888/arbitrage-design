"""Read-only evidence for the original inventory's direction → first 1U probe.

One bit per decision second per reason, shared by both account sizes. No
quotes are submitted or reconstructed here. Only the engine can mark a probe.
"""
from decimal import Decimal

from ..portable_strategy.liquidity import SECOND, book_allowed, fresh
from ..portable_strategy.signals import direction


def book_block(spec, book, now):
    if not book:
        return '盘口缺失'
    source, received = book.get('sourceUs'), book.get('receivedUs')
    if not source or not received:
        return '盘口时间戳缺失'
    if not fresh(book, now):
        if now - source > 2 * SECOND:
            return '盘口来源超过2秒'
        if now - received > 2 * SECOND:
            return '盘口接收超过2秒'
        return '盘口时间超前'
    if not book_allowed(spec, book, now):
        prices = [Decimal(str(p)) for p, q in book['asks'] if Decimal(str(p)) > 0 and Decimal(str(q)) > 0]
        if not prices:
            return '有效卖盘缺失'
        return '卖一低于下限' if min(prices) < Decimal(str(spec['askMin'])) else '卖一超出上限'
    # The frozen probe already checked the complete 1U budget on this tick.
    return '限价内深度未通过1U检查'


def record_stage(stage, spec, market, books, feed, data, now, trail, probes):
    start = market['endUs'] - spec['maxRemaining'] * SECOND
    stop = market['endUs'] - spec['minRemaining'] * SECOND
    if not start <= now <= stop or now >= market['endUs']:
        return
    bit = 1 << ((now - start) // SECOND)
    if stage.get('seen', 0) & bit:
        return
    side, reason = None, '校时未就绪或已过期'
    if (feed.get('timeSync') or {}).get('status') == 'synced':
        side, reason, feature = direction(spec, market, feed, data, now, trail)
    group = 'directionBlocks'
    if side:
        if side not in stage.get('firstDirection', {}):
            from .paper_rest import book_evidence
            indicator = feature.get('indicator') or {}
            stage.setdefault('firstEvidence', {})[side] = dict(atUs=now, score=feature.get('score'),
                atr=indicator.get('atr'), barEndUs=indicator.get('barEndUs'), book=book_evidence(books.get(side)))
        probe = probes.get(f'{spec["id"]}|{side}')
        if probe and probe['atUs'] <= now:
            stage.setdefault('firstProbe', {}).setdefault(side, [probe['atUs'], probe['allowed']])
            group = None
        else:
            group = 'probeBlocks'
            book = books.get(side)
            reason = book_block(spec, book, now)
            if reason == '盘口来源超过2秒':
                age = (now - book['sourceUs']) / 1000
                recv = (now - book['receivedUs']) / 1000
                low, high, latest = stage.get('ages', (age, age, recv))
                stage['ages'] = [min(low, age), max(high, age), max(latest, recv)]
        stage.setdefault('firstDirection', {}).setdefault(side, now)
        stage[side] = stage.get(side, 0) | bit
    if group:
        bucket = stage.setdefault(group, {})
        bucket[reason] = bucket.get(reason, 0) | bit
    stage.update(startUs=start, stopUs=stop, lastUs=now, seen=stage.get('seen', 0) | bit)


def merge_stage(target, stage):
    """The first saved observation wins on overlapping seconds across restarts."""
    old = target.get('seen', 0)
    target['lastUs'] = max(target.get('lastUs', 0), stage.get('lastUs', 0))
    target.update(startUs=stage['startUs'], stopUs=stage['stopUs'], seen=old | stage['seen'])
    for key in ('UP', 'DOWN'):
        target[key] = target.get(key, 0) | (stage.get(key, 0) & ~old)
    for group in ('directionBlocks', 'probeBlocks'):
        bucket = target.setdefault(group, {})
        for reason, mask in stage.get(group, {}).items():
            bucket[reason] = bucket.get(reason, 0) | (mask & ~old)
    for key in ('firstDirection', 'firstProbe'):
        bucket = target.setdefault(key, {})
        for side, value in stage.get(key, {}).items():
            bucket[side] = min(bucket.get(side, value), value)
    for side, evidence in stage.get('firstEvidence', {}).items():
        if evidence['atUs'] == target['firstDirection'].get(side):
            target.setdefault('firstEvidence', {}).setdefault(side, evidence)
    if 'ages' in stage:
        a, b, c = stage['ages']
        x, y, z = target.get('ages', stage['ages'])
        target['ages'] = [min(x, a), max(y, b), max(z, c)]


def summarize(stage, until):
    start, stop, seen = stage['startUs'], stage['stopUs'], stage['seen']
    # Closed seconds only. A tick exactly at minRemaining is an inclusive
    # boundary observation, never a required extra second for a finished window.
    expected = max(0, (min(until, stop) - start) // SECOND)
    gaps = []
    for offset in range(expected):
        if seen & (1 << offset):
            continue
        at = start + offset * SECOND
        if gaps and gaps[-1][1] == at - SECOND:
            gaps[-1][1] = at
        else:
            gaps.append([at, at])
    result = dict(version=1, samples=seen.bit_count(), expected=expected,
                  missing=expected - (seen & ((1 << expected)-1)).bit_count(), gaps=gaps,
                  directions={s: stage.get(s, 0).bit_count() for s in ('UP', 'DOWN')},
                  firstProbe=stage.get('firstProbe', {}), firstDirection=stage.get('firstDirection', {}),
                  staleAgeMs=stage.get('ages'))
    if stage.get('firstEvidence'):
        result['firstEvidence'] = stage['firstEvidence']
    for group in ('directionBlocks', 'probeBlocks'):
        counts = {k: v.bit_count() for k, v in stage.get(group, {}).items() if v}
        result[group] = dict(sorted(counts.items(), key=lambda pair: -pair[1]))
    return result
