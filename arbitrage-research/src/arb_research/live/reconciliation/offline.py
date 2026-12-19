"""Offline replay of exported V2 evidence and explicitly selected paper observations.

Prints JSON to stdout. No account engine, journal, connection, or historical fills.
"""

import argparse
from collections import deque
import gzip
import json
from pathlib import Path

from ...portable_strategy.liquidity import fresh
from ...portable_strategy.runtime import probe
from ...portable_strategy.signals import direction
from ..candidates.inventory import REGISTRY
from ..entry_stages import record_stage, summarize
from ..paper_rest import book_evidence
from .replay import SECOND, ROUND, explain, report_slots


def observations(paths):
    previous = None
    for path in paths:
        features = {}
        with gzip.open(path, 'rb') as stream:
            for line in stream:
                row = json.loads(line)
                now = row['atUs']
                if previous is not None and now // SECOND <= previous // SECOND:
                    raise ValueError('快照存在重叠或逆序，请按时间选择同一台机器的原始分片')
                previous = now
                features = row.get('features', features)
                yield row, features


def replay(report, paths, strategy, sizing):
    spec = next((s for s in REGISTRY['strategies'] if s['id'] == strategy), None)
    if not spec or spec['mode'] in ('window', 'engulfing'):
        raise ValueError('仅支持原81中的逐秒 1U 探测规则')
    slots = report_slots(report)
    wanted = {s['startUs'] for s in slots}
    instants = {s['trace']['atUs'] // SECOND for s in slots if 'trace' in s}
    paper, probes, trail = {}, {}, deque(maxlen=65)
    total = valid = 0
    for row, features in observations(paths):
        at, market, books = row['atUs'], row['market'], row['books']
        start = market['startUs']
        total += 1
        valid += all(fresh(books.get(s), at) for s in ('UP', 'DOWN'))
        if fresh(row.get('spot'), at):
            trail.append(row['spot'])
        if (
            start not in wanted
            or not spec['minRemaining'] <= (market['endUs'] - at) / SECOND <= spec['maxRemaining']
        ):
            continue
        if market['endUs'] != start + ROUND or market['marketId'] != f'btc-updown-5m-{start // SECOND}':
            raise ValueError('原始快照与对照场次不符')
        item = paper.setdefault(start, dict(_mask={}, _ticks={}))
        feed = dict(
            spot=row.get('spot'), timeSync=row.get('timeSync') or {}, opens={str(start): row.get('anchor')}
        )
        first = probes.setdefault(start, {})
        if feed['timeSync'].get('status') == 'synced':
            probe(spec, market, books, feed, features, at, trail, first)
            if at // SECOND in instants:
                side, _, evidence = direction(spec, market, feed, features, at, trail)
                item['_ticks'][at // SECOND] = dict(
                    atUs=at,
                    side=side,
                    score=evidence.get('score'),
                    atr=(evidence.get('indicator') or {}).get('atr'),
                    book=book_evidence(books.get(side)),
                )
        record_stage(item['_mask'], spec, market, books, feed, features, at, trail, first)
    for start, item in paper.items():
        item['stages'] = summarize(item['_mask'], start + ROUND)
    result = [explain(slot, paper.get(slot['startUs'], {}), strategy=strategy, sizing=sizing) for slot in slots]
    return dict(
        observations=total,
        freshBoth=valid,
        rounds=result,
        scope='仅重放冻结方向与1U探测，无法由快照还原账户、风控和成交；缺采为所选分片内窗口缺口',
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', required=True, type=Path)
    parser.add_argument('--strategy', required=True)
    parser.add_argument('--sizing', choices=['martin11', 'fixed'], required=True)
    parser.add_argument('paths', nargs='+', type=Path)
    args = parser.parse_args()
    result = replay(
        json.loads(args.report.read_text(encoding='utf-8-sig')), args.paths, args.strategy, args.sizing
    )
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    main()
