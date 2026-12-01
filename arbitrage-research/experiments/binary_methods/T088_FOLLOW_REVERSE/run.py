#!/usr/bin/env python3
"""T088: read-only, timestamp-aligned portfolio study of frozen executions."""
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.portfolio import archived_items, portfolio
from arb_research.evaluation.round_accounting import chain_rounds

HERE = Path(__file__).resolve().parent
BASE = ROOT / 'outputs/research_tests'
SOURCES = {
    'reverse': BASE / 't079_extended_round_cycles_20261128/20261128T082237586770Z',
    'deadline': BASE / 't083_follow_entry_deadline_20261130/20261130T075307742253Z',
    'follow': BASE / 't086_bounded_follow_20261130/20261130T124342280632Z',
}
REGISTRY = ROOT / 'src/arb_research/live/candidates/inventory_registry.json'
CASES = BASE / 't077_previous_round_20261125/20261125T145249571983Z/cases.json.gz'
KEEP = ('marketId', 'startUs', 'endUs', 'executionUs', 'releaseUs', 'decisionUs',
        'side', 'winner', 'won', 'quantity', 'fee', 'cost', 'pnl', 'budget',
        'bookSourceUs', 'bookReceivedUs', 'levels')


def load(path):
    with gzip.open(path, 'rt', encoding='utf-8') if str(path).endswith('.gz') else path.open(encoding='utf-8') as stream:
        return json.load(stream)


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def dump(path, value):
    with gzip.open(path, 'wt', encoding='utf-8') if str(path).endswith('.gz') else path.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=None if str(path).endswith('.gz') else 2)
        stream.write('\n')


def source_key(spec, profile, split, sizing):
    if spec['group'] == 'reverse':
        source = 'reverse'
        parts = ('binance_closed', profile, spec['rule'], sizing, 100. if sizing == 'fixed' else 2047., split)
    elif spec['minRemaining'] == 30:
        source = 'deadline'
        parts = ('binance_closed', profile, spec['rule'], sizing, 2047., 30, split)
    else:
        source = 'follow'
        parts = (spec['threshold'], spec['horizon'], spec['minRemaining'], sizing, profile, split)
    return source, '|'.join(map(str, parts))


def statistic_key(source, row):
    if source == 'reverse':
        parts = (row['source'], row['profile'], row['rule'], row['sizing'], row['capital'], row['split'])
    elif source == 'deadline':
        parts = (row['source'], row['profile'], row['rule'], row['sizing'], row['capital'], row['cutoffSeconds'], row['split'])
    else:
        parts = (row['threshold'], row['horizon'], row['cutoffSeconds'], row['sizing'], row['profile'], row['split'])
    return '|'.join(map(str, parts))


def pretty(spec):
    if spec['group'] == 'reverse':
        return f"反{spec['threshold']}连"
    return f"跟{spec['threshold']}/{spec['horizon']}·禁末{spec['minRemaining']}秒"


def number(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def failure_counts(row):
    parts = (row['accountingA'], row['accountingB'])
    return f"{sum(p['failures'] for p in parts)}/{sum(p['stopped'] for p in parts)}"


def findings(results, specs):
    selected = {(r['reverse'], r['follow'], r['profile'], r['split'], r['sizing']): r for r in results}
    def pick(a, b, sizing='martin11', profile='main', split='all'):
        return selected[a, b, profile, split, sizing]
    rows = [r for r in results if r['profile'] == 'main' and r['split'] == 'all']
    text = ['## 本次结论', '',
            '两套策略可以同时记账，但这次没有证明它们能稳定抵消独立倍投的尾部风险。'
            '合计盈利只是两腿利润相加；能否互补，要同时看回撤、资金占用、同场实际份数与延迟后是否仍成立。', '',
            '| 下注规则 | 主场景盈利组合/48 | 回撤低于两条单腿/48 | 有合计深度冲突的组合/48 |',
            '|---|---:|---:|---:|']
    for sizing, name in (('fixed', '固定1U'), ('martin11', '每腿独立11档')):
        subset = [r for r in rows if r['sizing'] == sizing]
        text.append(f"| {name} | {sum(r['netPnl'] > 0 for r in subset)} | "
                    f"{sum(r['drawdownBelowBoth'] for r in subset)} | "
                    f"{sum(r['sharedDepth']['conflictingOrders'] > 0 for r in subset)} |")
    fast = pick('T079_R5', 'T083_F5_60')
    slow = pick('T079_R5', 'T083_F5_60', profile='delay1000')
    text += ['', f"例如反5连＋跟5/1：300ms订单时净{fast['netPnl']:+.2f}U，回撤{fast['maxDrawdown']:.2f}U；"
             f"改为1秒后净{slow['netPnl']:+.2f}U、回撤{slow['maxDrawdown']:.2f}U。"
             f"1秒反买腿发生{slow['accountingA']['failures']}次11档失败，并资金停单，跟随没有把它保护住。", '',
             '## 完整矩阵中值得继续观察的两组', '',
             '下面两组是看完48组后筛出的探索结果，不在事前八组之内。不能把事后筛选和旧时间分段称为新增验证。', '',
             '| 组合 | 固定1U净U/回撤U | 倍投笔数/胜率 | 倍投净U/回撤U | 1秒倍投净U/回撤U | 主/1秒/晚5秒深度冲突 |',
             '|---|---|---|---|---|---|']
    for follow in ('T086_N6H3_60', 'T086_N6H5_60'):
        r = pick('T079_R7', follow)
        f = pick('T079_R7', follow, 'fixed')
        d = pick('T079_R7', follow, profile='delay1000')
        lag = pick('T079_R7', follow, profile='candleLag5')
        text.append(f"| 反7连＋{pretty(specs[follow])} | {f['netPnl']:+.2f}/{f['maxDrawdown']:.2f} | "
                    f"{r['n']}/{100*r['winRate']:.1f}% | {r['netPnl']:+.2f}/{r['maxDrawdown']:.2f} | "
                    f"{d['netPnl']:+.2f}/{d['maxDrawdown']:.2f} | "
                    f"{r['sharedDepth']['conflictingOrders']}/{d['sharedDepth']['conflictingOrders']}/{lag['sharedDepth']['conflictingOrders']} |")
    r = pick('T079_R7', 'T086_N6H5_60')
    gain = min(r['legA']['maxDrawdown'], r['legB']['maxDrawdown']) - r['maxDrawdown']
    text += ['', f"反7连＋跟6/5是唯一主场景倍投回撤低于两条单腿的组合：两腿各自回撤"
             f"{r['legA']['maxDrawdown']:.2f}/{r['legB']['maxDrawdown']:.2f}U，组合{r['maxDrawdown']:.2f}U，"
             f"只减少{gain:.2f}U。同场反向成交仅{r['oppositeMarkets']}场，不是每场互相保险；"
             f"最大同时占用{r['maxLockedCost']:.2f}U，持仓权益保守下界回撤{r['maxEquityFloorDrawdown']:.2f}U。", '',
             '| 探索组合 | 前/中/后段倍投净U | 后段笔数/胜率 | 后段固定1U净U |',
             '|---|---|---|---:|']
    for follow in ('T086_N6H3_60', 'T086_N6H5_60'):
        parts = [pick('T079_R7', follow, split=p) for p in ('train', 'validation', 'test')]
        fixed_tail = pick('T079_R7', follow, 'fixed', split='test')
        text.append(f"| 反7连＋{pretty(specs[follow])} | "
                    + '/'.join(f"{p['netPnl']:+.2f}" for p in parts)
                    + f" | {parts[-1]['n']}/{100*parts[-1]['winRate']:.1f}% | {fixed_tail['netPnl']:+.2f} |")
    text += ['', '两组后段固定1U均为负，且倍投仅十几笔，暂时只适合冻结观察。'
             '跟6/3的固定下注表现更好；跟6/5的这段倍投收益更高，不能据此认定后者有更强预测力。', '',
             '| 探索组合 | 两腿赢后重置轮净U合计 | 缺口前已亏U | 尾部未完成U | 截止净U | 单腿最大链内连亏：反买/跟随 |',
             '|---|---:|---:|---:|---:|---|']
    for follow in ('T086_N6H3_60', 'T086_N6H5_60'):
        r = pick('T079_R7', follow)
        a, b = r['accountingA'], r['accountingB']
        text.append(f"| 反7连＋{pretty(specs[follow])} | {a['completedPnl']+b['completedPnl']:+.2f} | "
                    f"{a['gapPnl']+b['gapPnl']:+.2f} | {a['unfinishedPnl']+b['unfinishedPnl']:+.2f} | "
                    f"{r['netPnl']:+.2f} | {a['maxChainLosses']}/{b['maxChainLosses']} |")
    text += ['', '这是两条独立资金链的轮次合计，没有定义“组合赢一次就归1U”。'
             '上述两组在主场景、1秒订单与K线晚5秒场景均没有11档失败或资金停单，仍需保留缺口已亏部分。', '',
             '“跟6/3或6/5”表示首次连续6局同向后，后续最多3局或5局都买触发时的方向，赢一次即停，禁末60秒入场。'
             '“反7连”表示7局连续同向后买反方向，持续到赢一次；两腿的原入场规则均保留。', '',
             '下一步可先冻结这两组，用新的连续数据记录；若讨论状态切换或共享资金，需要另列规则再测。'
             '本次不升级策略，也不修改实时清单。']
    return text


def report(results, accounts, config, manifest, specs):
    selected = {(r['reverse'], r['follow'], r['profile'], r['split'], r['sizing']): r for r in results}
    def pick(a, b, sizing='martin11', profile='main', split='all'):
        return selected[a, b, profile, split, sizing]
    def label(a, b):
        return pretty(specs[a]) + '＋' + pretty(specs[b])
    text = ['# T088：连续后反买与同向跟随互补组合', '',
            f"生成时间：{manifest['createdAtLocal']}。报告时间为Asia/Jakarta。", '',
            f"数据：{manifest['firstMarketLocal']}至{manifest['lastMarketLocal']}，3510个相邻目标市场、57连续片段。"
            '复用冻结真实盘口模拟成交及官方结算，不是新增样本外，也不是实盘收益。', '',
            '[冻结计划](../../../T088_FOLLOW_REVERSE/plan.md)；[参数](../../../T088_FOLLOW_REVERSE/config.json)。', '',
            '## 资金与解释', '',
            '组合总本金4094U，两腿各2047U；单腿对照也用4094U，其中2047U保留现金，原账户及其保护条件保持不变。'
            '固定单注1U或每腿独立11档，双向共享每腿资金链。没有共享档位、跨腿借款或组合亏损后加倍。', '',
            '这里合并的是逐笔执行/结算事件，不是只加最终收益。收益含冻结费率系数0.07的手续费；缺口、失败和尾部已亏部分不删除。'
            '已结算P&L回撤不同于市价回撤；保守下界按现金加同场UP/DOWN最小份数计算，不假设能随时按理想价卖出。', '',
            *findings(results, specs), '',
            '## 事前列出的八组：固定1U', '',
            '| 组合 | 反买净U | 跟随净U | 组合净U | 反买/跟随/组合回撤U | 最大占用U | 深度冲突订单 |',
            '|---|---:|---:|---:|---|---:|---:|']
    for a, b in config['primaryPairs']:
        r = pick(a, b, 'fixed')
        text.append(f"| {label(a,b)} | {r['legA']['netPnl']:+.3f} | {r['legB']['netPnl']:+.3f} | {r['netPnl']:+.3f} | "
                    f"{r['legA']['maxDrawdown']:.3f}/{r['legB']['maxDrawdown']:.3f}/{r['maxDrawdown']:.3f} | "
                    f"{r['maxLockedCost']:.3f} | {r['sharedDepth']['conflictingOrders']} |")
    text += ['', '## 同样八组：每腿独立11档倍投', '',
             '| 组合 | 反买净U | 跟随净U | 组合净U | 反买/跟随/组合回撤U | 最大占用U | 权益下界回撤U | 深度冲突订单 |',
             '|---|---:|---:|---:|---|---:|---:|---:|']
    for a, b in config['primaryPairs']:
        r = pick(a, b)
        text.append(f"| {label(a,b)} | {r['legA']['netPnl']:+.3f} | {r['legB']['netPnl']:+.3f} | {r['netPnl']:+.3f} | "
                    f"{r['legA']['maxDrawdown']:.3f}/{r['legB']['maxDrawdown']:.3f}/{r['maxDrawdown']:.3f} | "
                    f"{r['maxLockedCost']:.3f} | {r['maxEquityFloorDrawdown']:.3f} | {r['sharedDepth']['conflictingOrders']} |")
    text += ['', '## 配对、方向与相关性：上述八组倍投', '',
             '| 组合 | 反买/跟随笔数 | 同场反向/同向 | 配对部分净U | 配对后剩余部分净U | 市场/日相关性 | 合计深度冲突订单 |',
             '|---|---|---|---:|---:|---|---:|']
    for a, b in config['primaryPairs']:
        r = pick(a, b)
        text.append(f"| {label(a,b)} | {r['legA']['n']}/{r['legB']['n']} | {r['oppositeMarkets']}/{r['sameSideMarkets']} | "
                    f"{r['matchedNetPnl']:+.3f} | {r['oppositeResidualNetPnl']:+.3f} | "
                    f"{number(r['marketPnlCorrelation'])}/{number(r['activeUnionDayPnlCorrelation'])} | {r['sharedDepth']['conflictingOrders']} |")
    text += ['', '配对部分和剩余部分仅分解同场反向成交市场，二者相加为这些市场的P&L，不是整套组合的全部收益。'
             '按份数配对，不能用两边下注金额相等来认定完全对冲。相关性包含一腿闲置为零的市场；日相关性使用活跃日并集。', '',
             '## 完整48组主场景矩阵', '',
             '冲突订单大于0的行只是独立账本叠加，不能视为联合可执行组合。未发现冲突也不代表已经模拟完整队列竞争。', '',
             '| 组合 | 固定净U/回撤U | 倍投净U/回撤U | 倍投回撤低于两条单腿 | 固定/倍投深度冲突订单 |',
             '|---|---|---|---|---|']
    for a in specs.values():
        if a['group'] != 'reverse':
            continue
        for b in specs.values():
            if b['group'] != 'follow':
                continue
            r, f = pick(a['id'], b['id']), pick(a['id'], b['id'], 'fixed')
            text.append(f"| {label(a['id'],b['id'])} | {f['netPnl']:+.3f}/{f['maxDrawdown']:.3f} | "
                        f"{r['netPnl']:+.3f}/{r['maxDrawdown']:.3f} | {'是' if r['drawdownBelowBoth'] else '否'} | "
                        f"{f['sharedDepth']['conflictingOrders']}/{r['sharedDepth']['conflictingOrders']} |")
    text += ['', '完整矩阵保留控制身份；若参数产生同一账本，不当成独立发现。全部结果均为同一旧数据上的探索。', '',
             '## 完整48组倍投延迟压力', '',
             '失败/停单分别是两条原资金链的11档失败轮数、资金已停腿数，不以组合盈利清除。', '',
             '| 组合 | 1秒净U/回撤U | 1秒失败/停单 | 1秒深度冲突 | K线晚5秒净U/回撤U | 晚5秒失败/停单 | 晚5秒深度冲突 |',
             '|---|---|---|---:|---|---|---:|']
    for a in specs.values():
        if a['group'] != 'reverse':
            continue
        for b in specs.values():
            if b['group'] != 'follow':
                continue
            slow = pick(a['id'], b['id'], profile='delay1000')
            lag = pick(a['id'], b['id'], profile='candleLag5')
            text.append(f"| {label(a['id'], b['id'])} | {slow['netPnl']:+.3f}/{slow['maxDrawdown']:.3f} | "
                        f"{failure_counts(slow)} | {slow['sharedDepth']['conflictingOrders']} | "
                        f"{lag['netPnl']:+.3f}/{lag['maxDrawdown']:.3f} | {failure_counts(lag)} | "
                        f"{lag['sharedDepth']['conflictingOrders']} |")
    text += ['', '## 八组倍投UP/DOWN归因：主场景', '',
             '| 组合 | UP笔数/胜率 | UP净U | DOWN笔数/胜率 | DOWN净U |',
             '|---|---|---:|---|---:|']
    for a, b in config['primaryPairs']:
        r = pick(a, b)
        up, down = r['bySide']['UP'], r['bySide']['DOWN']
        text.append(f"| {label(a,b)} | {up['n']}/{number(up['winRate']*100 if up['winRate'] is not None else None, 1)}% | "
                    f"{up['netPnl']:+.3f} | {down['n']}/{number(down['winRate']*100 if down['winRate'] is not None else None, 1)}% | "
                    f"{down['netPnl']:+.3f} |")
    text += ['', '## 八组倍投时间分段：各段重新从1U起步', '',
             '## 八组倍投时间分段：各段重新从1U起步', '',
             '| 组合 | 前段净U/回撤U | 中段净U/回撤U | 后段净U/回撤U |', '|---|---|---|---|']
    for a, b in config['primaryPairs']:
        values = [pick(a, b, split=part) for part in ('train', 'validation', 'test')]
        text.append('| ' + label(a,b) + ' | ' + ' | '.join(f"{v['netPnl']:+.3f}/{v['maxDrawdown']:.3f}" for v in values) + ' |')
    text += ['', '## 每腿完成轮、缺口和未完成轮：主场景倍投', '',
             '| 单腿 | 笔数 | 原始/片段连亏 | 赢后重置轮净U | 缺口净U | 11档失败/停单净U | 尾部净U | 截止净U |',
             '|---|---:|---|---:|---:|---|---:|---:|']
    for key, a in accounts.items():
        name, profile, split, sizing = key
        if (profile, split, sizing) != ('main', 'all', 'martin11'):
            continue
        r, c = a['stats'], a['accounting']
        text.append(f"| {name} | {r['n']} | {r['maxConsecutiveLosses']}/{r['maxConsecutiveLossesWithinSegment']} | "
                    f"{c['completedPnl']:+.3f} | {c['gapPnl']:+.3f} | {c['failurePnl']:+.3f}/{c['stopPnl']:+.3f} | "
                    f"{c['unfinishedPnl']:+.3f} | {r['netPnl']:+.3f} |")
    text += ['', '## 限制和复现', '',
             '- 两腿沿用各自入场截止；反买原版允许尾盘，部分跟随禁末30或60秒。这里验证现有版本的组合，不把差异归因为纯方向。',
             '- 没有用组合P&L重定义11连亏。单腿即使被另一腿的盈利覆盖，也仍保留原11档失败或资金停止记录。',
             '- 同向同盘口订单仅做合计深度诊断；有冲突时不可视为联合可执行结果，策略受竞争影响后的新资金链需要另行联动重跑。',
             '- 权益下界是一组同时持仓在最坏二元结果下的保守边界，不是市价、VaR或预测亏损。没有模拟主动配对或提前卖出。',
             '- 原历史有57片段，缺口重置保留已亏损；不能把整个日期跨度当连续实盘。旧分段和延迟数据已被看过，不是新验证集。',
             f"- {manifest['accountChecks']}个原参数账本逐项复核，{len(results)}组组合场景；源文件运行前后指纹一致。", '',
             '复现：在arbitrage-research执行 `.venv/bin/python experiments/binary_methods/T088_FOLLOW_REVERSE/run.py`。', '']
    return '\n'.join(text)


def main():
    config = load(HERE / 'config.json')
    assert config['feeCoefficient'] == .07, 'frozen ledgers use the historical .07 fee coefficient'
    created = datetime.now(timezone.utc)
    out = HERE.parent / 'outputs/T088' / created.strftime('%Y%m%dT%H%M%S%fZ')
    specs = {s['id']: s for s in load(REGISTRY)['strategies'] if s['group'] in ('follow', 'reverse')}
    assert len(specs) == 19
    lookups = defaultdict(dict)
    for s in specs.values():
        for profile in config['profiles']:
            for split in config['splits']:
                for sizing in config['sizing']:
                    source, key = source_key(s, profile, split, sizing)
                    lookups[source][key] = (s['id'], profile, split, sizing)
    paths = [Path(__file__), HERE / 'config.json', HERE / 'plan.md', REGISTRY, CASES,
             ROOT / 'src/arb_research/evaluation/portfolio.py', ROOT / 'src/arb_research/evaluation/round_accounting.py',
             ROOT / 'src/arb_research/execution/budget.py', ROOT / 'tests/test_portfolio.py']
    for name, folder in SOURCES.items():
        paths += [folder / p for p in ('manifest.json', 'statistics.json', 'ledgers.json.gz',
                                       'cycles.json.gz' if name == 'reverse' else 'episodes.json.gz')]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    accounts = {}
    for source, folder in SOURCES.items():
        wanted = lookups[source]
        summaries = {statistic_key(source, r): r for r in load(folder / 'statistics.json')}
        chains_name = 'cycles.json.gz' if source == 'reverse' else 'episodes.json.gz'
        chains = dict(archived_items(folder / chains_name, wanted))
        count = 0
        for encoded, trades in archived_items(folder / 'ledgers.json.gz', wanted):
            row = summaries[encoded]
            assert len(trades) == row['n'] and sum(t['won'] for t in trades) == row['wins']
            assert abs(sum(t['pnl'] for t in trades) - row['netPnl']) < 1e-7
            assert abs(sum(t['fee'] for t in trades) - row['fees']) < 1e-7
            assert all(t['labelAvailableUs'] <= t['releaseUs'] and t['endUs'] + 60_000_000 <= t['releaseUs'] for t in trades)
            for t in trades:
                assert 0 <= t['executionUs'] - t['bookSourceUs'] <= 2_000_000
                assert 0 <= t['executionUs'] - t['bookReceivedUs'] <= 2_000_000
            accounts[wanted[encoded]] = dict(stats=row, accounting=chain_rounds(row, chains[encoded]),
                                             ledger=[{k: t[k] for k in KEEP} for t in trades])
            count += 1
        assert count == len(wanted), (source, count, len(wanted))
        print(f'{source}: {count} frozen accounts reconciled', flush=True)
    cases = load(CASES)
    results, curves, pairs, standalones = [], {}, {}, {}
    for key, a in accounts.items():
        name, profile, split, sizing = key
        order = [c['marketId'] for c in cases if split == 'all' or c['split'] == split]
        standalone, _, _ = portfolio({name: a['ledger']}, config['capitalPerLeg'], config['totalCapital'], order, config['timezone'])
        assert abs(standalone['maxDrawdown'] - a['stats']['maxDrawdown']) < 1e-7
        standalones[key] = standalone
    for profile in config['profiles']:
        for split in config['splits']:
            order = [c['marketId'] for c in cases if split == 'all' or c['split'] == split]
            for sizing in config['sizing']:
                for a in [s for s in specs.values() if s['group'] == 'reverse']:
                    for b in [s for s in specs.values() if s['group'] == 'follow']:
                        ka, kb = (a['id'], profile, split, sizing), (b['id'], profile, split, sizing)
                        row, curve, matched = portfolio({a['id']: accounts[ka]['ledger'], b['id']: accounts[kb]['ledger']},
                            config['capitalPerLeg'], config['totalCapital'], order, config['timezone'])
                        row.update(reverse=a['id'], follow=b['id'], profile=profile, split=split, sizing=sizing,
                                   legA={k: standalones[ka][k] for k in ('n', 'netPnl', 'maxDrawdown')},
                                   legB={k: standalones[kb][k] for k in ('n', 'netPnl', 'maxDrawdown')},
                                   accountingA=accounts[ka]['accounting'], accountingB=accounts[kb]['accounting'])
                        row['drawdownBelowBoth'] = row['maxDrawdown'] < min(row['legA']['maxDrawdown'], row['legB']['maxDrawdown']) - 1e-8
                        assert abs(row['netPnl'] - row['legA']['netPnl'] - row['legB']['netPnl']) < 1e-7
                        assert abs(sum(s['netPnl'] for s in row['bySide'].values()) - row['netPnl']) < 1e-7
                        results.append(row)
                        if split == 'all':
                            encoded = '|'.join((a['id'], b['id'], profile, sizing))
                            curves[encoded], pairs[encoded] = curve, matched
        print(f'{profile}: portfolio scenarios complete', flush=True)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed: {p}'
    local = ZoneInfo(config['timezone'])
    manifest = dict(id='T088', createdAt=created.isoformat(), createdAtLocal=created.astimezone(local).isoformat(),
                    firstMarketLocal=datetime.fromtimestamp(cases[0]['startUs'] / 1e6, local).isoformat(),
                    lastMarketLocal=datetime.fromtimestamp(cases[-1]['endUs'] / 1e6, local).isoformat(),
                    accountChecks=len(accounts), pairDefinitions=48, scenarios=len(results), inputs=hashes,
                    newOutOfSampleData=False, historicalFeeCoefficient=.07,
                    execution='frozen independent legs; shared-depth collisions diagnostic only',
                    servicesStarted=False, liveStrategiesChanged=False)
    out.mkdir(parents=True, exist_ok=False)
    dump(out / 'manifest.json', manifest)
    dump(out / 'config.json', config)
    dump(out / 'statistics.json', results)
    dump(out / 'curves.json.gz', curves)
    dump(out / 'matched_positions.json.gz', pairs)
    dump(out / 'accounts.json', {'|'.join(k): dict(stats=a['stats'], accounting=a['accounting']) for k, a in accounts.items()})
    dump(out / 'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py', '.md')})
    (out / '跟随与反买互补组合验证.md').write_text(report(results, accounts, config, manifest, specs), encoding='utf-8')
    brief = ['# T088：互补组合结果解读', '',
             f"历史数据：{manifest['firstMarketLocal']}至{manifest['lastMarketLocal']}；57连续片段，非新增样本外。", '',
             '48组组合，固定1U与每腿独立11档、三种延迟、四种时间分组合计1152场景。'
             '组合及单腿对照总资金均4094U，组合每腿2047U；单腿对照另留2047U现金。'
             '含冻结费率系数0.07的手续费，亏损、缺口及未完成轮均保留。', '',
             *findings(results, specs), '',
             '[全部矩阵、UP/DOWN归因和轮次损益](跟随与反买互补组合验证.md)。', '']
    (out / '结果解读.md').write_text('\n'.join(brief), encoding='utf-8')
    print(json.dumps(dict(output=str(out), accounts=len(accounts), scenarios=len(results)), ensure_ascii=False))


if __name__ == '__main__':
    main()
