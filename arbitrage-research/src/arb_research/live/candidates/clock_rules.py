"""Frozen T123 rule membership. Offsets and sequence starts are never collapsed for execution."""
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path

BATCH = 't123-v1'
DIGEST = '85d76e2a35f8523349ef262d7522cc1e8c9291b3c5d97db98d1f914bf2027f48'
REFS = ('固定涨跌', '币安上局', '币安上个时隙', 'Poly 上局', 'Poly 上个时隙')
MODES = ('按时钟', '按成交', '赢后重置')
TRACKS = ('martin300', 'martin1000', 'fixed300', 'fixed1000')


def rotation(w):
    return min(w[i:] + w[:i] for i in range(len(w)))


def directions(ref, word):
    return word.translate(str.maketrans('AB', '顺反' if ref else '涨跌'))


@lru_cache(maxsize=6000)
def core(ref, mode, word):
    canonical = min(rotation(word), rotation(word.translate(str.maketrans('AB', 'BA'))))
    return ref, mode, word, f'{ref}-{mode}-{canonical}'


def title(ref, mode, word):
    seq = directions(ref, word)
    if len(word) == 1:
        seq = '持续' + seq
    elif len(word) > 4:
        seq = ' '.join(f'{len(list(run))}{side}' for side,run in groupby(seq))
    return f'{REFS[ref]} · {seq} · {MODES[mode]}'


def catalogue():
    raw = Path(__file__).with_name('t123.json').read_bytes()
    if sha256(raw).hexdigest() != DIGEST:
        raise ValueError('T123 参数清单校验失败，拒绝更换账户规则')
    groups = defaultdict(list)
    for minutes, ref, mode, word, mask in json.loads(raw):
        rule = core(ref, mode, word)
        while mask:
            bit = mask & -mask
            groups[(minutes, (bit.bit_length()-1)*5)].append(rule)
            mask ^= bit
    return dict(sorted(groups.items()))


def identity(slot, rule):
    return '-'.join(map(str, (*slot, *rule[:3])))


def export_rule(slot, rule, track, anchor):
    ref, mode, word, _ = rule
    return dict(packageType='arbitrage.paper.t123', schemaVersion=1, paperOnly=True,
                batchId=BATCH, catalogueSha256=DIGEST, strategyId=identity(slot, rule),
                name=title(ref, mode, word), minutes=slot[0], offset=slot[1], timezone='Asia/Shanghai',
                anchorUs=anchor, reference=REFS[ref], ref=ref, mode=mode, word=word,
                advance=MODES[mode], sequence=directions(ref, word), delayMs=300 if track%2 == 0 else 1000,
                sizing='martin11' if track < 2 else 'fixed', bankroll=2047, firstBudget=1,
                priceExclusive=.5, remainingExclusive=60, maxAgeMs=2000, feeRate=.07,
                feeIncluded=True, quantityStep=.01, budgetTolerance=.01, settlementWaitSec=60,
                oneAttempt=True, resetAfterGapSec=10, track=TRACKS[track])
