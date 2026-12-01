#!/usr/bin/env python3
"""T089: exhaustive two-leg overlays of the frozen inventory; no service start."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
from itertools import combinations
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.portfolio import portfolio
from arb_research.evaluation.portfolio_inventory import OLD, RECENT, ledger_signature, load, load_inventory

HERE = Path(__file__).resolve().parent
REGISTRY = ROOT / 'src/arb_research/live/candidates/inventory_registry.json'
CASES = ROOT / 'outputs/research_tests/t077_previous_round_20261125/20261125T145249571983Z/cases.json.gz'
COVERAGE = ROOT / 'outputs/research_tests/t070_supertrend_direction_20261120/market_coverage.json'


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def dump(path, value):
    with gzip.open(path, 'wt', encoding='utf-8') if str(path).endswith('.gz') else path.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=None if str(path).endswith('.gz') else 2)
        stream.write('\n')


def contributions(trades, boundaries):
    result = {k: dict(n=0, netPnl=0.) for k in ('early', 'middle', 'late')}
    for t in trades:
        part = 'early' if t['startUs'] < boundaries[0] else 'middle' if t['startUs'] < boundaries[1] else 'late'
        result[part]['n'] += 1
        result[part]['netPnl'] += t['pnl']
    return result


def failure(row, accounts):
    parts = [accounts[name, row['profile'], row['sizing']]['accounting'] for name in (row['a'], row['b'])]
    return sum(a['failures'] for a in parts), sum(a['stopped'] for a in parts)


def screen(pair, lookup, accounts, config):
    rows = [lookup[*pair, profile, sizing] for profile in config['profiles'] for sizing in config['sizing']]
    viable = all(r['netPnl'] > 0 and not r['sharedDepth']['conflictingOrders']
                 and not r['identicalLegs'] and not any(failure(r, accounts))
                 and min(r['legA']['n'], r['legB']['n']) >= config['minimumTradesPerLeg'] for r in rows)
    tail = viable and all(r['periods']['late']['netPnl'] > 0 for r in rows)
    mart = [lookup[*pair, profile, 'martin11'] for profile in config['profiles']]
    improves = all(r['drawdownBelowBoth'] for r in mart)
    ratio = max(r['maxDrawdown'] / max(1e-10, min(r['legA']['maxDrawdown'], r['legB']['maxDrawdown'])) for r in mart)
    return dict(viable=viable, tailPositive=tail, improvesBothDelays=improves, drawdownRatio=ratio)


def table(pairs, lookup, specs):
    lines = ['| 组合 | 两腿笔数：倍投主场景 | 固定净U：300ms/1秒 | 倍投净U：300ms/1秒 | 倍投回撤U：300ms/1秒 | 后段贡献U：固定/倍投 |',
             '|---|---|---|---|---|---|']
    for a, b in pairs:
        f, fs = lookup[a,b,'main','fixed'], lookup[a,b,'delay1000','fixed']
        m, ms = lookup[a,b,'main','martin11'], lookup[a,b,'delay1000','martin11']
        lines.append(f"| {a} ＋ {b} | {m['legA']['n']}/{m['legB']['n']} | {f['netPnl']:+.2f}/{fs['netPnl']:+.2f} | "
                     f"{m['netPnl']:+.2f}/{ms['netPnl']:+.2f} | {m['maxDrawdown']:.2f}/{ms['maxDrawdown']:.2f} | "
                     f"{f['periods']['late']['netPnl']:+.2f}/{m['periods']['late']['netPnl']:+.2f} |")
    return lines


def render(rows, accounts, specs, groups, config, manifest, selected):
    lookup = {(r['a'],r['b'],r['profile'],r['sizing']): r for r in rows}
    pairs = list(combinations(specs, 2))
    quality = {pair: screen(pair, lookup, accounts, config) for pair in pairs}
    unique = [pair for pair in pairs if not lookup[*pair,'main','martin11']['equivalentTo']]
    eligible = [pair for pair in unique if quality[pair]['viable']]
    eligible.sort(key=lambda pair: (not quality[pair]['improvesBothDelays'], quality[pair]['drawdownRatio'], -lookup[*pair,'main','fixed']['netPnl']))
    tails = [pair for pair in eligible if quality[pair]['tailPositive']]
    strong = [pair for pair in eligible if quality[pair]['improvesBothDelays']]
    # Interpretation after the full grid, deliberately not a preregistered test.
    discussion = [('T071_S1','T083_F6_60'),
                  ('T071_D1','T073_F_1m_k3_60m-E'),
                  ('T074_S1_n10_time_only','T086_N6H3_60'),
                  ('T072_C_5m_k1p5','T073_F_5m_k3_15m-E')]
    assert all(p in tails for p in discussion)
    text = ['# T089：全部候选配对组合总报告', '',
            f"生成：{manifest['createdAtLocal']}。数据：{manifest['firstMarketLocal']}至{manifest['lastMarketLocal']}（Asia/Jakarta）。", '',
            '81条现有参数身份、3240对、固定与独立11档两种下注、300ms/1秒订单，共12960场景。'
            '复用旧3752市场与近期3510相邻目标的冻结候选，完整复核324个原单腿账户；不是新数据或新增样本外。', '',
            '组合本金4094U、每腿2047U；单腿对照同样4094U，半数保留现金。'
            '每腿独立资金链与原停止行为保持，含历史系数0.07的费用，没有用另一腿盈利重置档位。', '',
            '## 配对效果总览', '',
            '| 下注规则 | 300ms净正组合 | 1秒净正组合 | 两种延迟均回撤低于两单腿 | 任一种延迟有深度冲突 |',
            '|---|---:|---:|---:|---:|']
    for sizing, label in (('fixed','固定1U'), ('martin11','每腿独立11档')):
        both_dd = sum(all(lookup[*p,profile,sizing]['drawdownBelowBoth'] for profile in config['profiles']) for p in pairs)
        conflicts = sum(any(lookup[*p,profile,sizing]['sharedDepth']['conflictingOrders'] for profile in config['profiles']) for p in pairs)
        text.append(f"| {label} | {sum(lookup[*p,'main',sizing]['netPnl']>0 for p in pairs)} | "
                    f"{sum(lookup[*p,'delay1000',sizing]['netPnl']>0 for p in pairs)} | {both_dd} | {conflicts} |")
    text += ['', f"去掉跨来源完全相同的执行组合后有{len(unique)}种执行身份；"
             f"满足两种下注/两种延迟均盈利、每腿至少20笔、无失败停单及深度冲突、两腿不相同的有{len(eligible)}对。"
             f"其中倍投两种延迟回撤均低于各单腿的有{len(strong)}对；再要求两种下注/延迟的后段贡献都正，有{len(tails)}对。", '',
             '这些是同一旧数据上的大量筛选，不能由数量推断未来成功率。基本条件检查的是组合净收益，'
             '其中仍可能包含单独净亏的腿，不能把943对全部称为好策略。收益相加不是对冲证明；'
             '深度冲突为0也只代表未发现相同快照的重复占用，没有模拟完整联合队列。', '',
             '## 适合讨论的四种配法', '',
             '以下是看完矩阵后的解释性选例，不是事前指定的优胜名单。四组在两种下注/订单延迟的后段贡献均正，'
             '但后段只有7—11笔左右，仍远不够定型。', '',
             '| 配法 | 两条原规则 | 主要作用及限制 |',
             '|---|---|---|',
             '| 1分钟翻转＋6连只跟一次 | T071/S1；T083/F6禁末60秒 | 两腿未在同场成交，主要增加不同时间的机会，不能叫同场保险 |',
             '| D1＋1分钟翻转及1小时EMA | T071/D1；T073/F_1m_k3＋60m-E | 距离时间与趋势过滤组合；1小时EMA腿主段只有24笔 |',
             '| ATR10×3翻转放开时间＋6连最多跟3局 | T074/S1_n10 time_only；T086/6／3禁末60秒 | 机会较多，99笔主场景；翻转腿仍允许尾盘，窗口没有被统一改掉 |',
             '| 5分钟趋势与1分钟翻转交集＋5分钟翻转及15分钟EMA | T072/C_5m_k1p5；T073/F_5m_k3＋15m-E | 两腿同属趋势/翻转因子，不能假设独立；原旧规则跨缺口承接档位 |', '',
             *table(discussion, lookup, specs), '',
             '四组的回撤基本保持或高于较低风险的单腿；它们更像增加机会的组合，尚未找到稳定降低两腿最大回撤的对冲。'
             '不要把0.001U左右的成交步长差异当实质改善。原T088反7连＋跟6/5在主延迟略有改善，'
             '在1秒压力下不能同时低于两条单腿，本次结论与它不矛盾。', '',
             '## 优先阅读的组合：按回撤改善排序', '',
             '先按上述固定条件筛选，再按两种延迟中较差的回撤比排序；不按倍投总利润挑第一名。'
             '编号含原规则及参数，详细解释见[单腿清单](全部单腿口径.md)。', '',
             *table(eligible[:12], lookup, specs), '',
             '## 后段同样为正的子集', '',
             '时间边界统一为UTC 09-01 16:00与09-05 16:00。这里是从历史起点持续运行的贡献，'
             '不是分段重新从1U起步；旧报告原train/test日期不同，未直接拼它们的摘要。', '',
             *table(tails[:12], lookup, specs), '',
             '## 家族配对汇总', '',
             '| 家族 | 参数配对数 | 满足基本筛选 | 两种延迟倍投回撤均改善 | 后段均正 |',
             '|---|---:|---:|---:|---:|']
    families = defaultdict(list)
    for p in pairs:
        key = tuple(sorted((specs[p[0]]['group'], specs[p[1]]['group'])))
        families[key].append(p)
    for key, pp in sorted(families.items()):
        text.append(f"| {'＋'.join(groups[g] for g in key)} | {len(pp)} | "
                    f"{sum(p in eligible for p in pp)} | {sum(p in strong for p in pp)} | {sum(p in tails for p in pp)} |")
    text += ['', '## 完成轮和截止账面：优先组合的独立倍投', '',
             '| 组合 | 赢后重置轮净U合计 | 11档失败/停单净U | 缺口已亏U | 尾部净U | 截止净U | 两腿链内最大亏损数 |',
             '|---|---:|---|---|---:|---:|---|']
    for a,b in eligible[:12]:
        aa,bb = (accounts[name,'main','martin11']['accounting'] for name in (a,b))
        gap = '旧腿未分拆' if aa['gapPnl'] is None or bb['gapPnl'] is None else f"{aa['gapPnl']+bb['gapPnl']:+.2f}"
        text.append(f"| {a}＋{b} | {aa['completedPnl']+bb['completedPnl']:+.2f} | "
                    f"{aa['failurePnl']+bb['failurePnl']:+.2f}/{aa['stopPnl']+bb['stopPnl']:+.2f} | "
                    f"{gap} | {aa['unfinishedPnl']+bb['unfinishedPnl']:+.2f} | {lookup[a,b,'main','martin11']['netPnl']:+.2f} | "
                    f"{aa['maxChainLosses']}/{bb['maxChainLosses']} |")
    text += ['', '旧腿的缺口损益未单独拆出：其亏损已经包含在原持续资金链中，不能当作0或从总利润删除。'
             '两腿各自赢后重置，未定义一条“组合赢后归1U”的新资金链。', '',
             '## 风险和边界', '',
             '- 固定金额正收益更适合判断信号是否有边际；倍投收益还受下注顺序、深度和极少数大注赢单影响。',
             '- 旧信号、公布延迟、锚点定义和缺口行为保持原版。它们能组合做历史分析，不等于已经用同一严格信号重测。',
             '- 资金曲线按实际结算时点计算；持仓权益下界按现金加同场UP/DOWN最小份数，不是可成交市价。',
             '- 近期反5连的1秒版本存在11档失败和资金停单，不能以配对合计仍正抹掉；所有压力失败在全矩阵保留。',
             '- 原T088的晚5秒K线压力仍有效；本次统一对比只含两种订单延迟，没有给旧策略编造不存在的晚5秒结果。',
             '- 不自动部署或启动采集。下一步应先冻结少数不重复的组合，使用新连续数据验证。', '',
             '[全部3240对主组与压力矩阵](全部配对矩阵.md)；[全部单腿及窗口](全部单腿口径.md)；'
             '[冻结计划](../../../T089_ALL_PAIRS/plan.md)；[参数](../../../T089_ALL_PAIRS/config.json)。', '']
    selected.update(eligible=[list(p) for p in eligible], strong=[list(p) for p in strong], tailPositive=[list(p) for p in tails],
                    discussionPairs=[list(p) for p in discussion], uniqueExecutionPairs=len(unique), definitions=len(pairs))
    return '\n'.join(text), lookup, eligible


def main():
    config, registry = load(HERE / 'config.json'), load(REGISTRY)
    assert config['feeCoefficient'] == .07
    specs = {s['id']: s for s in registry['strategies']}
    assert len(specs) == 81
    created = datetime.now(timezone.utc)
    out = HERE.parent / 'outputs/T089' / created.strftime('%Y%m%dT%H%M%S%fZ')
    base = ROOT / 'outputs/research_tests'
    paths = {REGISTRY, CASES, COVERAGE, Path(__file__), HERE/'config.json', HERE/'plan.md',
             ROOT/'src/arb_research/evaluation/portfolio.py', ROOT/'src/arb_research/evaluation/portfolio_inventory.py',
             ROOT/'src/arb_research/sizing/martingale.py', ROOT/'src/arb_research/execution/budget.py',
             ROOT/'src/arb_research/features/ema.py', ROOT/'src/arb_research/evaluation/round_accounting.py',
             ROOT/'tests/test_portfolio.py', ROOT/'tests/test_portfolio_inventory.py'}
    for folder in OLD.values():
        paths.update((base/folder/p) for p in ('manifest.json','results.json'))
    paths.update(base/folder/'entries.json.gz' for study,folder in OLD.items() if study != 'T073')
    paths.update(base/OLD['T073']/p for p in ('ema_decisions.json.gz',))
    paths.add(next(base.glob('t068_*/entries.json.gz')))
    for name,folder in RECENT.items():
        paths.update(base/folder/p for p in ('manifest.json','statistics.json','ledgers.json.gz',
                         'cycles.json.gz' if name == 'reverse' else 'episodes.json.gz'))
    hashes = {str(p.relative_to(ROOT)):digest(p) for p in sorted(paths)}
    accounts, used = load_inventory(ROOT, specs)
    assert used <= paths
    coverage = load(COVERAGE)
    order = [c['marketId'] for c in sorted(coverage,key=lambda c:c['startUs'])]
    assert {t['marketId'] for a in accounts.values() for t in a['ledger']} <= set(order)
    singles = {}
    for key,a in accounts.items():
        name,profile,sizing = key
        single,_,_ = portfolio({name:a['ledger']}, config['capitalPerLeg'], config['totalCapital'], order, config['timezone'])
        assert abs(single['maxDrawdown'] - a['stats']['maxDrawdown']) < 1e-7
        a['signature'] = ledger_signature(a['ledger'])
        a['periods'] = contributions(a['ledger'], config['periodBoundariesUs'])
        singles[key] = {k:single[k] for k in ('n','netPnl','maxDrawdown')}
    rows, aliases, pair_ids = [], {}, list(combinations(specs,2))
    for i,(a,b) in enumerate(pair_ids):
        signature = tuple(tuple(sorted((accounts[a,p,s]['signature'],accounts[b,p,s]['signature'])))
                          for p in config['profiles'] for s in config['sizing'])
        equivalent = aliases.get(signature)
        aliases.setdefault(signature,[a,b])
        for profile in config['profiles']:
            for sizing in config['sizing']:
                aa,bb = accounts[a,profile,sizing],accounts[b,profile,sizing]
                row,_,_ = portfolio({a:aa['ledger'],b:bb['ledger']}, config['capitalPerLeg'], config['totalCapital'], order, config['timezone'])
                row.pop('daily')
                row.update(a=a,b=b,profile=profile,sizing=sizing,legA=singles[a,profile,sizing],legB=singles[b,profile,sizing],
                           equivalentTo=equivalent,identicalLegs=aa['signature']==bb['signature'],
                           periods={part:{k:aa['periods'][part][k]+bb['periods'][part][k] for k in ('n','netPnl')}
                                    for part in ('early','middle','late')})
                row['drawdownBelowBoth'] = row['maxDrawdown'] < min(row['legA']['maxDrawdown'],row['legB']['maxDrawdown']) - 1e-8
                assert abs(row['netPnl']-aa['stats']['netPnl']-bb['stats']['netPnl']) < 1e-7
                rows.append(row)
        if (i+1)%200 == 0 or i+1 == len(pair_ids):
            print(f'pairs {i+1}/{len(pair_ids)}; scenarios {len(rows)}',flush=True)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed: {p}'
    cases = load(CASES)
    local = ZoneInfo(config['timezone'])
    manifest = dict(id='T089',createdAt=created.isoformat(),createdAtLocal=created.astimezone(local).isoformat(),
                    firstMarketLocal=datetime.fromtimestamp(min(c['startUs'] for c in coverage)/1e6,local).isoformat(),
                    lastMarketLocal=datetime.fromtimestamp(max(c['endUs'] for c in coverage)/1e6,local).isoformat(),
                    accounts=len(accounts),pairs=len(pair_ids),scenarios=len(rows),inputs=hashes,
                    observedMarketCoverage=len(coverage),adjacentTargets=len(cases),
                    newOutOfSampleData=False,servicesStarted=False,liveStrategiesChanged=False)
    selected = {}
    report,lookup,eligible = render(rows,accounts,specs,registry['groups'],config,manifest,selected)
    out.mkdir(parents=True,exist_ok=False)
    for name,value in (('manifest.json',manifest),('config.json',config),('selection.json',selected),('statistics.json.gz',rows),
                       ('accounts.json.gz',{'|'.join(k):{kk:vv for kk,vv in a.items() if kk!='ledger'} for k,a in accounts.items()})):
        dump(out/name,value)
    dump(out/'source-snapshot.json.gz',{str(p.relative_to(ROOT)):p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py','.md','.json') and 'outputs' not in p.parts})
    (out/'全部候选配对组合总报告.md').write_text(report,encoding='utf-8')
    matrix = ['# T089全部3240对：独立账本叠加', '', '每行都保留：不因为深度冲突、亏损或重复就从表中删除。'
              '完整数值、资金占用和相关性见statistics.json.gz。失败/停单仅指两条倍投资金链。', '',
              '| 组合 | 固定净U：主/1秒 | 倍投净U：主/1秒 | 倍投回撤U：主/1秒 | 倍投失败轮/停单腿：主；1秒 | 深度冲突：主固定/主倍/慢固定/慢倍 | 重复执行组合 |',
              '|---|---|---|---|---|---|---|']
    for a,b in pair_ids:
        f,fs,m,ms = (lookup[a,b,p,s] for p,s in (('main','fixed'),('delay1000','fixed'),('main','martin11'),('delay1000','martin11')))
        conflicts='/'.join(str(r['sharedDepth']['conflictingOrders']) for r in (f,m,fs,ms))
        failures='；'.join('/'.join(map(str,failure(r,accounts))) for r in (m,ms))
        matrix.append(f"| {a}＋{b} | {f['netPnl']:+.2f}/{fs['netPnl']:+.2f} | {m['netPnl']:+.2f}/{ms['netPnl']:+.2f} | "
                      f"{m['maxDrawdown']:.2f}/{ms['maxDrawdown']:.2f} | {failures} | {conflicts} | {'＋'.join(m['equivalentTo']) if m['equivalentTo'] else '—'} |")
    (out/'全部配对矩阵.md').write_text('\n'.join(matrix)+'\n',encoding='utf-8')
    legs = ['# T089全部单腿口径', '', '以下是原清单的参数和时序，没有把所有旧版信号改成新规则。', '',
            '| 编号与名称 | 家族 | 入场价格/剩余秒 | K线公布延迟毫秒 | 数据缺口重置 | 主场景倍投笔数/净U |',
            '|---|---|---|---:|---|---|']
    for name,spec in specs.items():
        a=accounts[name,'main','martin11']['stats']
        legs.append(f"| {name}：{spec['name']} | {registry['groups'][spec['group']]} | {spec['askMin']:.2f}—{spec['askMax']:.2f}；"
                    f"剩{spec['maxRemaining']}—{spec['minRemaining']}秒 | {spec['lagMs']} | {'是' if spec['gapReset'] else '否，旧规则延续档位'} | {a['n']}/{a['netPnl']:+.2f} |")
    (out/'全部单腿口径.md').write_text('\n'.join(legs)+'\n',encoding='utf-8')
    print(json.dumps(dict(output=str(out),eligible=len(selected['eligible']),strong=len(selected['strong']),tailPositive=len(selected['tailPositive'])),ensure_ascii=False))


if __name__ == '__main__':
    main()
