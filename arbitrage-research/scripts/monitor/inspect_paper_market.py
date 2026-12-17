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


def inspect_market(directory, market, seconds):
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
    for row in rows(observations.glob(f'{hour}.*.ndjson.gz'), warnings):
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
            quotes[side] = dict(ask=next((x[0] for x in book['asks'] if float(x[1]) > 0), None),
                                sourceMs=age(book.get('sourceUs')), receivedMs=age(book.get('receivedUs')))
        samples.append(dict(at=stamp(now), clock=clock.get('status'), localAheadMs=clock.get('localAheadMs'),
                            spot=spot.get('price'), spotAgeMs=age(spot.get('sourceUs')),
                            open=(row.get('anchor') or {}).get('price'), books=quotes))
    for row in rows(metadata.glob('part-*.ndjson*'), warnings):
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
    return {'市场': market, '北京开场': utc.astimezone(BEIJING).isoformat(), '有记录秒数': len(seen),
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
    args = parser.parse_args()
    try:
        print(json.dumps(inspect_market(args.data_dir, args.market, args.seconds), ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
