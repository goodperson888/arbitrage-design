"""Read just one UTC hour of the existing paper observations. No network or writes."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import re
import zlib

SECOND = 1_000_000
BEIJING = timezone(timedelta(hours=8))


def stamp(us):
    return datetime.fromtimestamp(us/SECOND, BEIJING).strftime('%H:%M:%S.%f')[:-3] if us else None


def rows(paths, warnings):
    for path in sorted(paths):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            opener = gzip.open if path.suffix == '.gz' else open
            with opener(path, 'rt', encoding='utf-8') as stream:
                for line in stream:
                    if line.strip():
                        row = json.loads(line)
                        if isinstance(row, dict):
                            yield row
        except (OSError, EOFError, ValueError, zlib.error) as exc:
            warnings.append(f'{path.name} 读取不完整，可能仍在写入 ({type(exc).__name__})')


def replay_window(path, market_id, rule, warnings):
    """Replay rule evidence from one part. Never infer account availability or fills."""
    from collections import deque
    from arb_research.live.candidates.inventory import REGISTRY
    from arb_research.live.entry_stages import record_stage, summarize
    from arb_research.portable_strategy.liquidity import fresh
    from arb_research.portable_strategy.runtime import probe

    spec = next((v for v in REGISTRY['strategies'] if v['id'] == rule), None)
    if not spec or spec['mode'] in ('window', 'engulfing'):
        raise ValueError('请选择原81中采用首个1U机会的规则')
    data, trail, probes, stage, last = {}, deque(maxlen=65), {}, {}, 0
    for row in rows([path], warnings):
        now = row['atUs']
        if now < last:
            raise ValueError('文件存在时间倒退，不能安全顺序回放')
        last = now
        data = row.get('features', data)
        spot, market = row.get('spot'), row['market']
        if fresh(spot, now):
            trail.append(spot)
        if market['marketId'] != market_id:
            continue
        if not spec['minRemaining'] <= (market['endUs']-now)/SECOND <= spec['maxRemaining']:
            continue
        feed = dict(timeSync=row.get('timeSync') or {}, spot=spot, opens={str(market['startUs']):row.get('anchor')})
        if feed['timeSync'].get('status') == 'synced':
            probe(spec, market, row['books'], feed, data, now, trail, probes)
        record_stage(stage, spec, market, row['books'], feed, data, now, trail, probes)
    if not stage:
        return {'规则':rule, '提示':'文件没有本场窗口样本'}
    summary = summarize(stage, stage['stopUs'])
    return {'规则':rule, '规则窗口采样':summary['samples'], '窗口缺秒':summary['missing'],
            '方向达标':summary['directions'], '方向未达标或无法判断':summary['directionBlocks'],
            '首个1U机会前拦截':summary['probeBlocks'], '来源过期时最小最大来源年龄及最大接收年龄ms':summary['staleAgeMs'],
            '首个1U机会':{k:[stamp(v[0]), v[1]] for k, v in summary['firstProbe'].items()},
            '提示':'仅据此文件重算，首个机会附EMA是否放行。缺秒可能包含文件未覆盖的部分，不能推断下单或成交。'}


def inspect_market(directory, market, seconds, *, observation=None, rule=None):
    if not re.fullmatch(r'btc-updown-5m-\d{10}', market):
        raise ValueError('请使用完整的 BTC 五分钟市场标识')
    start = int(market.rsplit('-', 1)[1])
    if start % 300 or any(s < 0 or s >= 300 for s in seconds):
        raise ValueError('市场须对齐五分钟，检查秒数范围为 0 至 299')
    utc = datetime.fromtimestamp(start, timezone.utc)
    day, hour = utc.strftime('%Y-%m-%d'), utc.strftime('%H')
    observations = directory / 'candidates/inventory-v1/observations' / day
    metadata = directory / 'execution_metadata' / f'date={day}' / f'hour={hour}'
    warnings, seen, candles, samples, limits = [], set(), {}, [], {}
    if rule and not observation:
        raise ValueError('规则重算需用 --observation 指定单个快照文件')
    if observation and (not observation.is_file() or observation.is_symlink()):
        raise ValueError('未找到快照文件')
    evidence = {'离线窗口':replay_window(observation, market, rule, warnings)} if rule else {}
    for row in rows([observation] if observation else observations.glob(f'{hour}.*.ndjson.gz'), warnings):
        if (row.get('market') or {}).get('marketId') != market:
            continue
        now = row['atUs']
        offset = now//SECOND - start
        if not 0 <= offset < 300:
            continue
        seen.add(offset)
        for key, series in row.get('features', {}).get('rows', {}).items():
            if key != '1:14:3':
                continue
            for bar in series:
                end = bar['barEndUs']
                if start*SECOND <= end < (start+300)*SECOND:
                    candles[end] = min(candles.get(end, bar['receivedUs']), bar['receivedUs'])
        if offset not in seconds:
            continue
        clock, spot = row.get('timeSync') or {}, row.get('spot') or {}
        def age(value):
            return round((now-value)/1000, 3) if value else None
        quotes = {}
        for side, book in row['books'].items():
            quality = book.get('quality') or {}
            quotes[side] = dict(sequence=quality.get('receiveSequence'), connection=quality.get('connectionId'),
                                ask=next((x[0] for x in book['asks'] if float(x[1]) > 0), None),
                                sourceMs=age(book.get('sourceUs')), receivedMs=age(book.get('receivedUs')))
        samples.append(dict(at=stamp(now), clock=clock.get('status'), localAheadMs=clock.get('localAheadMs'),
                            spot=spot.get('price'), spotAgeMs=age(spot.get('sourceUs')),
                            open=(row.get('anchor') or {}).get('price'), books=quotes))
    for row in rows([] if observation else metadata.glob('part-*.ndjson*'), warnings):
        if row.get('marketId') != market or row.get('status') != 'ready':
            continue
        for side, book in row['books'].items():
            key = (side, book.get('tickSize'), book.get('minShares'), row.get('rate'), row.get('exponent'))
            limits.setdefault(key, []).append(row['atUs'])
    if not seen:
        warnings.append('本机没有找到本场观察，无法判断机会或成交')
    if not limits:
        warnings.append('没有本场成功采集的执行参数记录，最小份额、价格步长与费率未知')
    gaps = []
    for second in range(300):
        if second in seen:
            continue
        if not gaps or gaps[-1][1]+1 != second:
            gaps.append([second, second])
        else:
            gaps[-1][1] = second
    return {**evidence, '市场': market, '北京开场': utc.astimezone(BEIJING).isoformat(), '有记录秒数': len(seen),
            '缺记录区间_开场后秒_含两端': gaps, '指定秒快照': sorted(samples, key=lambda x: x['at']),
            '1分钟ATR14x3收盘及收到时间': [[stamp(t), stamp(candles[t])] for t in sorted(candles)],
            '公开参数采样': [dict(side=s, tick=t, minShares=m, rate=r, exponent=e, samples=len(times),
                               first=stamp(min(times)), last=stamp(max(times))) for (s,t,m,r,e),times in limits.items()],
            '提示': warnings + ['每秒最多一条决策快照，缺记录可含未运行或断网。参数采样不保证某次决策时有效。']}


def main():
    parser = argparse.ArgumentParser(description='只读汇总单场纸上行情、K线收盘接收时间与公开执行参数')
    parser.add_argument('market')
    parser.add_argument('--data-dir', type=Path, default=Path(__file__).resolve().parents[2]/'data/live_monitor')
    parser.add_argument('--seconds', nargs='+', type=int, default=[30, 60, 80, 81, 82, 250])
    parser.add_argument('--observation', type=Path, help='只读指定的单个逐秒快照文件')
    parser.add_argument('--rule', help='按原81规则重算方向与首个1U机会，不回写')
    args = parser.parse_args()
    try:
        print(json.dumps(inspect_market(args.data_dir, args.market, args.seconds,
                                        observation=args.observation, rule=args.rule), ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
