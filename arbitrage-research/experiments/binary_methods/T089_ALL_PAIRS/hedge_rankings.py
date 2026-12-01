#!/usr/bin/env python3
"""Rank every observed opposite-position pair without silently dropping risks."""
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.portfolio_inventory import load

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / 'outputs/T089/20261201T093959773617Z'
PARTICIPATION = HERE.parent / 'outputs/T089_PARTICIPATION/20261201T131710301730Z'
REGISTRY = ROOT / 'src/arb_research/live/candidates/inventory_registry.json'
VARIANTS = [('main', 'fixed'), ('main', 'martin11'), ('delay1000', 'fixed'), ('delay1000', 'martin11')]


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def unique(records):
    seen, result = set(), []
    for record in records:
        identity = tuple(record['equivalentTo'] or (record['a'], record['b']))
        if identity not in seen:
            result.append(record)
            seen.add(identity)
    return result


def performance_table(records, specs):
    lines = ['| 排名 | 策略A＋策略B | 主倍投净U | 1秒倍投净U | 主固定净U | 主反向场/参与场 | 配对部分净U | 组合回撤U | 状态 |',
             '|' + '---|' * 9]
    for rank, record in enumerate(records, 1):
        main, delayed = record['variants']['main|martin11'], record['variants']['delay1000|martin11']
        fixed = record['variants']['main|fixed']
        name = f'{specs[record["a"]]["name"]}＋{specs[record["b"]]["name"]}'
        flags = list(record['riskLabels'])
        if record['priorSeven']:
            flags.append('原七组')
        if not flags:
            flags.append('仍属旧历史探索')
        lines.append(f'| {rank} | {name} | {main["netPnl"]:+.2f} | {delayed["netPnl"]:+.2f} | '
                     f'{fixed["netPnl"]:+.2f} | {main["oppositeMarkets"]}/{main["tradedMarkets"]} | '
                     f'{main["matchedNetPnl"]:+.2f} | {main["maxDrawdown"]:.2f} | {"；".join(flags)} |')
    return lines


def participation_table(records, specs):
    lines = ['| 收益排名 | 策略A＋策略B | 总参与场 | 合计订单 | A场/赢/输 | B场/赢/输 | 共同场 | 同赢/同输 | 反向场 | 仅A/仅B场 | A回撤U | B回撤U | 组合回撤U | 最大链亏A/B | 完成轮净U | 已单列缺口净U | 失败及停止净U | 截止未完成净U |',
             '|' + '---|' * 18]
    for rank, record in enumerate(records, 1):
        main = record['variants']['main|martin11']
        p, accounting = main['participation'], main['accounting']
        a, b = accounting
        gap = a['gapPnl'] + b['gapPnl'] if a['gapPnl'] is not None and b['gapPnl'] is not None else None
        gap_label = f'{gap:+.2f}' if gap is not None else '旧腿未分拆，原链保留'
        name = f'{specs[record["a"]]["name"]}＋{specs[record["b"]]["name"]}'
        lines.append(f'| {rank} | {name} | {p["tradedMarkets"]} | {p["orders"]} | '
                     f'{p["legAMarkets"]}/{p["legAWins"]}/{p["legALosses"]} | '
                     f'{p["legBMarkets"]}/{p["legBWins"]}/{p["legBLosses"]} | '
                     f'{p["bothTradedMarkets"]} | {p["bothWonMarkets"]}/{p["bothLostMarkets"]} | '
                     f'{p["oppositeMarkets"]} | {p["onlyAMarkets"]}/{p["onlyBMarkets"]} | '
                     f'{p["legAMaxDrawdown"]:.2f} | {p["legBMaxDrawdown"]:.2f} | {p["maxDrawdown"]:.2f} | '
                     f'{a["maxChainLosses"]}/{b["maxChainLosses"]} | {a["completedPnl"] + b["completedPnl"]:+.2f} | '
                     f'{gap_label} | {sum(x["failurePnl"] + x["stopPnl"] for x in accounting):+.2f} | '
                     f'{a["unfinishedPnl"] + b["unfinishedPnl"]:+.2f} |')
    return lines


def main():
    original = load(SOURCE / 'manifest.json')
    participation_manifest = load(PARTICIPATION / 'manifest.json')
    registry = load(REGISTRY)
    specs = {s['id']: s for s in registry['strategies']}
    paths = {REGISTRY, Path(__file__)}
    paths.update(SOURCE / name for name in ('manifest.json', 'statistics.json.gz', 'accounts.json.gz'))
    paths.update(PARTICIPATION / name for name in ('manifest.json', 'participation.json.gz'))
    hashes = {str(path.relative_to(ROOT)): digest(path) for path in paths}
    assert hashes[str(REGISTRY.relative_to(ROOT))] == original['inputs'][str(REGISTRY.relative_to(ROOT))]
    for name in ('statistics.json.gz', 'accounts.json.gz', 'manifest.json'):
        key = str((SOURCE / name).relative_to(ROOT))
        assert hashes[key] == participation_manifest['inputs'][key], name
    rows = load(SOURCE / 'statistics.json.gz')
    accounts = load(SOURCE / 'accounts.json.gz')
    participation = {(r['a'], r['b'], r['profile'], r['sizing']): r
                     for r in load(PARTICIPATION / 'participation.json.gz')}
    pairs = defaultdict(dict)
    for row in rows:
        a, b, profile, sizing = (row[k] for k in ('a', 'b', 'profile', 'sizing'))
        p = participation[a, b, profile, sizing]
        assert row['n'] == p['orders'] and row['tradedMarkets'] == p['tradedMarkets']
        assert row['oppositeMarkets'] == p['oppositeMarkets'] and row['sameSideMarkets'] == p['sameSideMarkets']
        assert row['maxDrawdown'] == p['maxDrawdown']
        accounting = [accounts[f'{name}|{profile}|{sizing}']['accounting'] for name in (a, b)]
        flags = []
        if row['netPnl'] <= 0:
            flags.append('净收益非正')
        if any(c['failures'] for c in accounting):
            flags.append('11档失败')
        if any(c['stopped'] for c in accounting):
            flags.append('余额停单')
        if row['sharedDepth']['conflictingOrders']:
            flags.append('同快照深度冲突')
        pairs[a, b][profile, sizing] = dict(
            netPnl=row['netPnl'], matchedNetPnl=row['matchedNetPnl'], matchedQuantity=row['matchedQuantity'],
            oppositeMarkets=row['oppositeMarkets'], sameSideMarkets=row['sameSideMarkets'],
            tradedMarkets=row['tradedMarkets'], maxDrawdown=row['maxDrawdown'],
            sharedDepthConflicts=row['sharedDepth']['conflictingOrders'],
            participation=p, accounting=accounting, flags=flags, periods=row['periods'],
            equivalentTo=row['equivalentTo'], identicalLegs=row['identicalLegs'])
    assert len(specs) == 81 and len(pairs) == 3240 and len(rows) == len(participation) == 12960
    records = []
    for (a, b), variants in pairs.items():
        assert set(variants) == set(VARIANTS)
        if not any(r['oppositeMarkets'] for r in variants.values()):
            continue
        main = variants['main', 'martin11']
        delayed = variants['delay1000', 'martin11']
        both_martingale = all(not v['flags'] and v['oppositeMarkets'] > 0 for v in (main, delayed))
        all_four = all(not v['flags'] for v in variants.values())
        seven = (all_four and all(v['oppositeMarkets'] >= 5 and
                 min(v['participation']['legAMarkets'], v['participation']['legBMarkets']) >= 20 and
                 not v['identicalLegs'] for v in variants.values()))
        labels = []
        for key, name in [(('main', 'martin11'), '主倍投'), (('delay1000', 'martin11'), '1秒倍投')]:
            if variants[key]['flags']:
                labels.append(name + '：' + '、'.join(variants[key]['flags']))
        if any(variants[p, 'fixed']['flags'] for p in ('main', 'delay1000')):
            labels.append('固定金额含净亏/执行问题')
        if main['oppositeMarkets'] == 0:
            labels.append('主倍投无反向记录')
        if delayed['oppositeMarkets'] == 0:
            labels.append('1秒倍投无反向记录')
        if main['oppositeMarkets'] < 5:
            labels.append('主反向不足5场')
        if min(main['participation']['legAMarkets'], main['participation']['legBMarkets']) < 20:
            labels.append('主单腿不足20笔')
        if 'T086_N4H2_60' in (a, b):
            labels.append('含4/2跨断档11连亏条件候选')
        records.append(dict(a=a, b=b, equivalentTo=main['equivalentTo'],
                            mainHasOpposite=main['oppositeMarkets'] > 0, bothMartingaleClear=both_martingale,
                            allFourClear=all_four, priorSeven=seven, riskLabels=labels,
                            variants={f'{p}|{s}': v for (p, s), v in variants.items()}))
    records.sort(key=lambda r: (-r['variants']['main|martin11']['netPnl'], r['a'], r['b']))
    main_records = [r for r in records if r['mainHasOpposite']]
    other_records = [r for r in records if not r['mainHasOpposite']]
    martingale_clear = [r for r in main_records if r['bothMartingaleClear']]
    four_clear = [r for r in main_records if r['allFourClear']]
    seven = [r for r in records if r['priorSeven']]
    assert (len(records), len(main_records), len(other_records), len(seven)) == (1251, 1154, 97, 7)
    assert len(unique(records)) == 944 and len(unique(main_records)) == 863
    assert len(martingale_clear) == 398 and len(unique(martingale_clear)) == 309
    assert len(four_clear) == 328 and len(unique(four_clear)) == 251
    for path in paths:
        assert digest(path) == hashes[str(path.relative_to(ROOT))], path
    created = datetime.now(timezone.utc)
    output = HERE.parent / 'outputs/T089_RANKING' / created.strftime('%Y%m%dT%H%M%S%fZ')
    output.mkdir(parents=True, exist_ok=False)
    intro = ['# 有实际对冲记录的组合：按倍投净收益排序', '',
             '2026-12-01整理。范围是当前纸上模块81条注册定义的全部3240配对；只重排冻结结果，不重选入场时点、不改资金链、不启动服务。旧成熟策略及旧六候选的独立账户未另加进此范围。', '',
             '同一批2026-08-21至10-03旧历史（Asia/Jakarta），有数据缺口、非新增样本外。主场景300ms；压力场景1秒。各腿独立1U起步、最多11档，每腿2047U，总4094U，收益含冻结模拟费系数0.07。', '',
             '排序字段为主场景倍投截止净收益，保留已经结算的未完成轮损益、失败及停止损益，不删除尾部亏损。原旧腿跨缺口承接档位的语义不变，未分拆的缺口不能写成0。', '',
             '“有对冲记录”仅表示同一场实际同时持有相反方向；不保证大部分场次被对冲，不保证回撤下降。表中组合净收益包含全部方向仓位；“配对部分净U”才是等份涨跌抵消部分的含费损益。', '',
             '全部1251对中，1154对主倍投出现过反向持仓，另97对仅在固定金额或1秒场景出现。按四场景历史执行身份去重，分别为944和主场景863种；去重不表示未来信号行为相同。', '',
             '原先7组额外要求各场景至少5场对冲、每腿至少20笔、固定/倍投两种延迟均盈利且无已检出失败/停单/深度冲突，因此不是全部高收益组合。这里取消样本数门槛，风险改为保留标签；原始完整榜连亏损、失败、深度冲突及执行别名都保留。', '',
             '深度检查只诊断相同快照，没有联合重演订单竞争；未检出冲突不等于验证了联合成交。最大回撤是已结算损益回撤，未结算持仓的保守权益下界见原T089。', '']
    report = list(intro)
    for title, subset, limit, explanation in [
        ('固定金额与倍投四场景均盈利且无已检出失败/停单/深度冲突：前20', four_clear, 20,
         '共328对、去重251种；仅要求主倍投至少有一场反向记录，取消每腿20笔、各场景5场对冲门槛。按倍投收益排，仍可能高回撤、对冲少或后段亏损。'),
        ('只要求两种延迟倍投均盈利且有反向记录、无已检出失败/停单/深度冲突：前15', martingale_clear, 15,
         '共398对、去重309种。固定金额可亏损，这一榜不能当信号优势已成立的名单。'),
        ('主倍投有实际反向记录：原始收益前10', main_records, 10,
         '完整1154对，不筛掉失败、停单、净亏或深度冲突。此处前10按历史执行身份去重；高收益也可能在1秒下变成亏损。'),
        ('原先严格七组：按倍投净收益重排', seven, 7,
         '这是原清单按相同字段重排；仍不是所有可研究组合。')]:
        report += ['## ' + title, '', explanation, '',
                   *performance_table(unique(subset)[:limit], specs), '']
    report += ['## 总场次、各腿场次、共同输赢、各腿回撤与轮次', '',
               'A/B按名称前后顺序；总参与场数去重，合计订单=A场+B场。共同场中同赢/同输按官方结果计，未参与不算输赢。以下是首榜前20的明细；完整1251对另表。', '',
               *participation_table(unique(four_clear)[:20], specs), '',
               '[全部配对收益榜](全部对冲配对倍投收益排名.md)保留1154个主场景对冲组合和97个仅其他场景对冲的组合。', '',
               '[全部场次、输赢、回撤与轮次明细](全部对冲配对场次回撤与轮次.md)与收益榜使用相同排名。', '']
    ranking = intro + ['## 主场景倍投实际对冲：全部1154对', '',
                       *performance_table(main_records, specs), '',
                       '## 仅其他场景有实际对冲：97对', '',
                       '本节主场景倍投反向场为0，不能把其他场景的对冲属性套到主场景倍投收益。仍按主场景倍投截止净收益排序，便于核对完整性。', '',
                       *performance_table(other_records, specs), '']
    details = intro + ['## 主场景倍投实际对冲：全部1154对', '',
                       *participation_table(main_records, specs), '',
                       '## 仅其他场景对冲：97对（主场景统计）', '',
                       *participation_table(other_records, specs), '']
    for name, lines in [('对冲属性与倍投收益排名解读.md', report),
                         ('全部对冲配对倍投收益排名.md', ranking),
                         ('全部对冲配对场次回撤与轮次.md', details)]:
        (output / name).write_text('\n'.join(lines), encoding='utf-8')
    with gzip.open(output / 'rankings.json.gz', 'wt', encoding='utf-8') as stream:
        json.dump(records, stream, ensure_ascii=False, allow_nan=False)
    manifest = dict(id='T089_RANKING', createdAt=created.isoformat(), inputs=hashes,
                    source=str(SOURCE.relative_to(ROOT)), participationSource=str(PARTICIPATION.relative_to(ROOT)),
                    counts=dict(definitions=81, allPairs=3240, anyHedge=1251, mainHedge=1154, otherOnly=97,
                                mainUnique=863, anyUnique=944, martingaleClear=398, martingaleUnique=309,
                                fourClear=328, fourUnique=251, previousStrictSeven=7),
                    mainOrder=[[r['a'], r['b']] for r in main_records],
                    otherOrder=[[r['a'], r['b']] for r in other_records],
                    servicesStarted=False, liveStrategiesChanged=False, newOutOfSampleData=False)
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(dict(output=str(output), counts=manifest['counts'],
                         fourClearTop10=[dict(a=r['a'], b=r['b'], netPnl=r['variants']['main|martin11']['netPnl'])
                                        for r in unique(four_clear)[:10]]), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
