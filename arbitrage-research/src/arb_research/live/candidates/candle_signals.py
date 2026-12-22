"""Frozen paper catalogue. Re-export the shared candle API for existing hosts."""
import hashlib
import json
from pathlib import Path

from ...portable_strategy.t121 import MINUTE, ROUND, SECOND, CandleBuffer, match

__all__ = ['BATCH', 'RULES', 'MINUTE', 'ROUND', 'SECOND', 'CandleBuffer', 'catalogue', 'match']

BATCH = 't121-v1'
RULES = dict(symbol='BTCUSDT', intervalSeconds=300, lagMs=1000, orderDelayMs=300,
             maxBookAgeMs=2000, exclusivePriceCap='0.50', excludeLastSeconds=60,
             feeRate='0.07', quantityStep='0.01', settlementHoldSeconds=60,
             gapReset=True, stopAfterFailure=True, stopAfterWin=True, firstSubmissionOnly=True,
             sizing='martin11', levels=11, multiplier=2, baseAmount='1', capital='2047')


def fingerprint(groups, specs):
    return hashlib.sha256(json.dumps([BATCH, RULES, groups, specs], sort_keys=True).encode()).hexdigest()


def catalogue():
    groups, specs = {}, {}
    for *params, variants in json.loads(Path(__file__).with_name('t121.json').read_text(encoding='utf8')):
        group = str(min(v[0] for v in variants))
        name = ' · '.join(x for x in params if x not in ('全部','无','不限'))
        ids = []
        for sid, action, h, pool, risk in sorted(variants, key=lambda x:(x[1]=='反',x[2] or 6)):
            uid = f'T121_S{sid}_H{h}'
            ids.append(uid)
            specs[uid] = dict(id=uid, signal=sid, group=group, action=action, horizon=h,
                              pool=pool, historicalGapStreak=risk, minRemaining=60, gapReset=True)
        groups[group] = dict(id=group, name=name, params=params, versions=ids)
    if len(groups) != 392 or len(specs) != 937 or len({s['signal'] for s in specs.values()}) != 543:
        raise ValueError('T121 策略清单不完整')
    return groups, specs, fingerprint(groups, specs)
