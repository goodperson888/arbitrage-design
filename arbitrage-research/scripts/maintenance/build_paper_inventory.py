#!/usr/bin/env python3
"""Compile T087 shared-account definitions into a small distributable registry."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'outputs/research_tests/t087_martingale_candidate_inventory_20261130/results.json'
TARGET = ROOT / 'src/arb_research/live/candidates/inventory_registry.json'


def definition(r):
    study, rule, variant = r['study'], r['rule'], r['variant']
    spec = dict(id='_'.join(str(x) for x in (study, rule, variant, r['cutoffSeconds']) if x not in ('', None)),
                name=r['label'], study=study, rule=rule, variant=variant,
                minRemaining=30, maxRemaining=270, askMin=.30, askMax=.50,
                strictCap=False, lagMs=1000, timeframe=1, period=14, factor=3.,
                emaMinutes=None, gapReset=r['gapHandling'] != 'legacy_no_gap_reset',
                classification=r['classification'], historical=dict(
                    n=r['n'], netPnl=r['netPnl'], maxLosses=r['maxLosses'],
                    maxSegmentLosses=r['maxLossesWithinSegment']))
    if study in ('T079', 'T082', 'T083', 'T084', 'T086'):
        spec.update(group='follow', mode='window', minRemaining=r['cutoffSeconds'] or 0,
                    maxRemaining=300, askMin=0., strictCap=True,
                    threshold=int(rule[1:]) if rule[0] in ('R', 'F') else None,
                    horizon=1, reverse=False)
        if study == 'T079':
            spec.update(group='reverse', horizon=None, reverse=True)
        elif study == 'T084':
            spec.update(group='patterns', mode='engulfing')
        elif study == 'T086':
            spec.update(threshold=r['threshold'], horizon=r['horizon'])
    elif rule in ('A5', 'A6', 'A7'):
        spec.update(group='atr', mode=rule, lagMs=0)
    elif rule.startswith(('P_', 'F_', 'C_')):
        mode, tf, factor = rule.split('_')
        spec.update(group='trend' if mode == 'P' else 'flip', mode=mode,
                    timeframe=int(tf[:-1]), factor=float(factor[1:].replace('p', '.')))
    else:
        mode = rule.split('_')[0]
        spec.update(group='distance' if mode in ('S3', 'S13', 'D1') else 'flip', mode=mode)
        if rule.endswith('_n10'):
            spec['period'] = 10
        if rule.endswith('_k2'):
            spec['factor'] = 2.
        if study == 'T070':
            spec['lagMs'] = 0
    if study == 'T073' and variant != 'NONE':
        spec['emaMinutes'] = int(variant.split('m-')[0])
        spec['group'] = 'ema'
    if study == 'T074':
        if variant in ('price_only', 'price_time'):
            spec['askMin'] = 0.
        if variant in ('time_only', 'price_time'):
            spec.update(minRemaining=0, maxRemaining=300)
    return spec


def main():
    data = json.loads(SOURCE.read_text())
    rows = [definition(r) for r in data['strict'] + data['conditional']]
    assert len(rows) == 81 and len({r['id'] for r in rows}) == 81
    registry = dict(version='inventory-paper-v1', source='T087',
                    sourceSha256=hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
                    groups=dict(follow='同向跟随', reverse='连续后反买', distance='距离与时间',
                                flip='趋势翻转与组合', trend='持续趋势', atr='ATR距离与突破',
                                ema='EMA过滤', patterns='实体吞没'), strategies=rows)
    TARGET.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'{len(rows)} definitions -> {TARGET.relative_to(ROOT)}')


if __name__ == '__main__':
    main()
