#!/usr/bin/env python3
"""Supplement frozen T089 portfolios with same-market outcome counts."""
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.participation import joint_participation
from arb_research.evaluation.portfolio_inventory import ledger_signature, load, load_inventory

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / 'outputs/T089/20261201T093959773617Z'
REGISTRY = ROOT / 'src/arb_research/live/candidates/inventory_registry.json'
COVERAGE = ROOT / 'outputs/research_tests/t070_supertrend_direction_20261120/market_coverage.json'
PREFERRED = [('T079_R7', f'T086_N6H{h}_60') for h in (3, 4, 5, 2)]


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def retain(variants, archived):
    return all(r['netPnl'] > 0 and not r['identicalLegs']
               and not r['sharedDepth']['conflictingOrders']
               and min(r['legA']['n'], r['legB']['n']) >= 20 and r['oppositeMarkets'] >= 5
               and all(not archived[f'{name}|{r["profile"]}|{r["sizing"]}']['accounting'][field]
                       for name in (r['a'], r['b']) for field in ('failures', 'stopped'))
               for r in variants)


def table(pairs, lookup, specs, profile, sizing):
    lines = ['| 策略A＋策略B | 总参与场 | 合计订单 | A场（赢/输） | B场（赢/输） | 共同场 | 同赢 | 同输 | 一赢一输 | 仅A/仅B场 | A回撤U | B回撤U | 组合回撤U |',
             '|' + '---|' * 13]
    for pair in pairs:
        r = lookup[*pair, profile, sizing]
        name = f'{specs[pair[0]]["name"]}＋{specs[pair[1]]["name"]}'
        lines.append(f'| {name} | {r["tradedMarkets"]} | {r["orders"]} | '
                     f'{r["legAMarkets"]}（{r["legAWins"]}/{r["legALosses"]}） | '
                     f'{r["legBMarkets"]}（{r["legBWins"]}/{r["legBLosses"]}） | '
                     f'{r["bothTradedMarkets"]} | {r["bothWonMarkets"]} | {r["bothLostMarkets"]} | '
                     f'{r["aWonBLostMarkets"] + r["aLostBWonMarkets"]} | '
                     f'{r["onlyAMarkets"]}/{r["onlyBMarkets"]} | {r["legAMaxDrawdown"]:.2f} | '
                     f'{r["legBMaxDrawdown"]:.2f} | {r["maxDrawdown"]:.2f} |')
    return lines


def main():
    original = load(SOURCE / 'manifest.json')
    registry = load(REGISTRY)
    specs = {s['id']: s for s in registry['strategies']}
    paths = {ROOT / name for name in original['inputs']}
    paths.update(SOURCE / name for name in ('manifest.json', 'accounts.json.gz', 'statistics.json.gz'))
    paths.update((Path(__file__), ROOT / 'src/arb_research/evaluation/participation.py',
                  ROOT / 'tests/test_portfolio_participation.py'))
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    for name, expected in original['inputs'].items():
        assert hashes[name] == expected, f'frozen T089 input changed: {name}'
    archived = load(SOURCE / 'accounts.json.gz')
    frozen_rows = load(SOURCE / 'statistics.json.gz')
    accounts, _ = load_inventory(ROOT, specs)
    for key, account in accounts.items():
        assert ledger_signature(account['ledger']) == archived['|'.join(key)]['signature'], key
    markets = [m['marketId'] for m in load(COVERAGE)]
    assert len(set(markets)) == original['observedMarketCoverage'] == 3752
    results, lookup, pairs = [], {}, {}
    for frozen in frozen_rows:
        a, b, profile, sizing = (frozen[k] for k in ('a', 'b', 'profile', 'sizing'))
        left, right = accounts[a, profile, sizing], accounts[b, profile, sizing]
        counts = joint_participation(left['ledger'], right['ledger'], markets)
        for new_key, old_key in [('orders', 'n'), ('tradedMarkets', 'tradedMarkets'),
                                 ('oppositeMarkets', 'oppositeMarkets'), ('sameSideMarkets', 'sameSideMarkets')]:
            assert counts[new_key] == frozen[old_key], (a, b, profile, sizing, new_key)
        assert counts['legAMarkets'] == frozen['legA']['n']
        assert counts['legBMarkets'] == frozen['legB']['n']
        assert counts['legAWins'] + counts['legBWins'] == frozen['wins']
        assert counts['tradedMarkets'] + counts['bothTradedMarkets'] == counts['orders']
        assert counts['onlyAMarkets'] + counts['onlyBMarkets'] + counts['bothTradedMarkets'] == counts['tradedMarkets']
        assert counts['bothWonMarkets'] + counts['bothLostMarkets'] + counts['aWonBLostMarkets'] + counts['aLostBWonMarkets'] == counts['bothTradedMarkets']
        assert counts['onlyAWins'] + counts['bothWonMarkets'] + counts['aWonBLostMarkets'] == counts['legAWins']
        assert counts['onlyBWins'] + counts['bothWonMarkets'] + counts['aLostBWonMarkets'] == counts['legBWins']
        result = dict(a=a, b=b, profile=profile, sizing=sizing, **counts,
                      legAMaxDrawdown=frozen['legA']['maxDrawdown'],
                      legBMaxDrawdown=frozen['legB']['maxDrawdown'], maxDrawdown=frozen['maxDrawdown'])
        results.append(result)
        lookup[a, b, profile, sizing] = result
        pairs.setdefault((a, b), []).append(frozen)
    assert len(results) == 12960 and len(pairs) == 3240 and len(accounts) == 324
    chosen = [p for p, variants in pairs.items() if retain(variants, archived)]
    assert len(chosen) == 7 and set(PREFERRED) <= set(chosen)
    chosen = PREFERRED + [p for p in chosen if p not in PREFERRED]
    all_hedges = [p for p, variants in pairs.items() if any(r['oppositeMarkets'] for r in variants)]
    assert len(all_hedges) == 1251
    all_hedges.sort(key=lambda p: (p not in chosen, -lookup[*p, 'main', 'martin11']['oppositeMarkets'], p))
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], p
    created = datetime.now(timezone.utc)
    output = HERE.parent / 'outputs/T089_PARTICIPATION' / created.strftime('%Y%m%dT%H%M%S%fZ')
    output.mkdir(parents=True, exist_ok=False)
    intro = ['# T089补充：对冲组场次、共同输赢与各腿回撤', '',
             '来自2026-08-21至10-03旧历史（Asia/Jakarta），有缺口。仅补齐冻结账本统计，不新选入场时点、不改资金链、不覆盖原结果。', '',
             'A/B按每行名称先后排列；总参与场数是至少一腿实际成交的去重市场数，合计订单为A场+B场，共同场会计两笔。全部观测覆盖3752场，采集断档外没有数据的市场不补成未下单。', '',
             '同赢/同输只统计双方都实际成交的同一场，以官方结算方向判断；未参与不算输赢。反向持仓自然一赢一输，同赢/同输为0不代表组合不亏。同向共同持仓才可能同赢或同输。', '',
             '回撤是含冻结模拟费用的已结算损益最大回撤，分别给A、B、组合；组合回撤按实际结算释放时点合并计算，不能简单相加各腿回撤。保守持仓权益下界见原T089。', '',
             '固定每笔1U；倍投是各腿独立1U起步、最多11档，每腿2047U，总4094U，费系数0.07。四种场景已逐一核对原场次、收益签名及同场方向。', '',
             '四组连续反买/跟随是共用反7腿的参数替代，不可将各行收益或场数相加当一个组合。其余三组为高回撤对照。', '']
    report = list(intro)
    for profile, sizing, title in [('main', 'martin11', '主场景300ms：独立11档倍投'),
                                   ('main', 'fixed', '主场景300ms：固定1U'),
                                   ('delay1000', 'martin11', '1秒延迟：独立11档倍投'),
                                   ('delay1000', 'fixed', '1秒延迟：固定1U')]:
        report += ['## ' + title, '', *table(chosen, lookup, specs, profile, sizing), '']
    report += ['[全部1251个反向配对的主场景明细](全部反向配对场次输赢与回撤.md)。完整12960场景（含未出现对冲的配对）保存在本目录`participation.json.gz`。', '']
    matrix = intro + ['## 全部1251对：300ms独立11档倍投', '',
                      '保留四场景任一有反向重叠的配对，因此其中一些行在主场景反向场为0。此表不增加筛选；原深度冲突、亏损和停单状态须结合上级对冲配对明细。', '',
                      *table(all_hedges, lookup, specs, 'main', 'martin11'), '']
    (output / '对冲组场次输赢与回撤.md').write_text('\n'.join(report), encoding='utf-8')
    (output / '全部反向配对场次输赢与回撤.md').write_text('\n'.join(matrix), encoding='utf-8')
    with gzip.open(output / 'participation.json.gz', 'wt', encoding='utf-8') as stream:
        json.dump(results, stream, ensure_ascii=False, allow_nan=False)
    manifest = dict(id='T089_PARTICIPATION', createdAt=created.isoformat(), source=str(SOURCE.relative_to(ROOT)),
                    inputs=hashes, accounts=len(accounts), pairs=len(pairs), scenarios=len(results),
                    hedgePairs=len(all_hedges), selectedPairs=[list(p) for p in chosen],
                    liveStrategiesChanged=False, servicesStarted=False, newOutOfSampleData=False)
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(dict(output=str(output), selected=[lookup[*p, 'main', 'martin11'] for p in chosen]), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
