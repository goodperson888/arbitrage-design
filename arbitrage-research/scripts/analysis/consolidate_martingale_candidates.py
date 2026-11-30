#!/usr/bin/env python3
"""T087: consolidate frozen martingale results; do not replay strategies."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from math import isclose
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.round_accounting import old_rounds

BASE = ROOT / 'outputs/research_tests'
OUT = BASE / 't087_martingale_candidate_inventory_20261130'
T085 = BASE / 't085_martingale_round_audit_20261130'
T086 = BASE / 't086_bounded_follow_20261130/20261130T124342280632Z'
REPORT = '全部少于11连亏倍投候选汇总.md'
SCOPE = ROOT / 'docs/全部少于11连亏倍投候选整理口径_T087.md'
HASHES = {}
OLD = {
    'T065': 't065_martingale_candidates_20261118',
    'T066': 't066_rsi_persistent_crossings_20261118',
    'T067': 't067_regime_martingale_candidates_20261118',
    'T068': 't068_atr_candidates_20261118',
    'T070': 't070_supertrend_direction_20261120',
    'T071': 't071_supertrend_robustness_20261120',
    'T072': 't072_supertrend_timeframes_20261120',
    'T073': 't073_ema_filters_20261120',
    'T074': 't074_entry_scope_20261121',
}
PARTS = ('completedPnl', 'failurePnl', 'stopPnl', 'gapPnl', 'unfinishedPnl')
ACCOUNTING = (
    'completedPnl', 'completedRounds', 'negativeWinningRounds', 'mixedClosedPnl',
    'failurePnl', 'failures', 'stopPnl', 'stopped', 'gapPnl', 'gapRounds',
    'unfinishedPnl', 'unfinishedLosses', 'stopLosses', 'maxChainLosses',
    'partitionComplete', 'gapHandling',
)


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def remember(path):
    HASHES[str(path.relative_to(ROOT))] = digest(path)


def load(path):
    remember(path)
    return json.loads(path.read_text(encoding='utf-8'))


def verify_manifest(path, field):
    data = load(path)
    for name, expected in data[field].items():
        target = ROOT / name
        if digest(target) != expected:
            raise ValueError(f'frozen input changed: {name}')
        remember(target)
    return len(data[field])


def classification(r):
    if not r['n']:
        return 'no_trades'
    chain = r.get('maxChainLosses')
    if r['failures'] or (chain is not None and chain >= 11):
        return 'eleven_loss_failure'
    raw = r['maxLosses'] < 11
    segment = r.get('maxLossesWithinSegment')
    observed = raw or (segment is not None and segment < 11)
    if not observed:
        return 'recorded_losses_at_least_11'
    if r['stopped']:
        return 'stopped_before_11_in_chain'
    return 'strict_under_11' if raw else 'segment_only_under_11'


def check(r):
    if r['partitionComplete']:
        actual = sum(r.get(k) or 0. for k in PARTS)
        if not isclose(actual, r['netPnl'], abs_tol=1e-7):
            raise ValueError(f'P&L does not reconcile: {r["label"]}')
    if r['maxLossesWithinSegment'] is not None and r['maxLossesWithinSegment'] > r['maxLosses']:
        raise ValueError(f'segment streak exceeds full ledger: {r["label"]}')
    r['classification'] = classification(r)
    r['endingCapital'] = 2047. + r['netPnl']
    r.setdefault('side', 'BOTH')
    return r


def bounded_record(row, path):
    n, h = row['threshold'], row['horizon']
    result = dict(
        study='T086', rule=f'N{n}H{h}', threshold=n, horizon=h, variant='',
        cutoffSeconds=row['cutoffSeconds'], source=row['source'],
        profile=row['profile'], split=row['split'], side='BOTH',
        label=f'T086/{n}／{h} 首次连续{n}局同向，最多跟{h}局',
        sourceFile=str(path.relative_to(ROOT)), n=row['n'], wins=row['wins'],
        winRate=row['winRate'], netPnl=row['netPnl'],
        maxLosses=row['maxConsecutiveLosses'],
        maxLossesWithinSegment=row['maxConsecutiveLossesWithinSegment'],
        maxBudget=row['maxBudget'], maxDrawdown=row['maxDrawdown'],
        publicationLagMs=5000 if row['profile'] == 'candleLag5' else 1000,
        netWithoutBestTrade=row['netWithoutBestTrade'],
        nextBudget=None if row['stopped'] else 2 ** row['unfinishedLosses'],
        **{k: row[k] for k in ACCOUNTING},
    )
    return check(result)


def old_single_direction():
    catalog = load(BASE / 't073_ema_filters_20261120/historical_catalog.json')
    names = {(r['study'], r['rule']): r['name'] for r in catalog['mainControls']}
    selected, excluded = [], []
    for study, folder in OLD.items():
        path = BASE / folder / 'results.json'
        for r in load(path):
            if not (r['side'] in ('UP', 'DOWN') and r['sizing'] == 'martin11_2047'
                    and r['split'] == 'all' and r['delayMs'] == 300
                    and r['odds'] == 'gross_le_050'):
                continue
            if study in ('T071', 'T072', 'T074') and r['publicationLagMs'] != 1000:
                continue
            if study == 'T073' and r['variant'] not in ('NONE', '15m-E', '60m-E'):
                continue
            rule = r.get('rule', r.get('strategy'))
            variant = r.get('variant', r.get('profile', ''))
            name = names.get((study, rule), rule)
            record = check(dict(
                study=study, rule=rule, variant=variant, cutoffSeconds=None,
                source='binance_closed', profile='main', split='all', side=r['side'],
                label=f'{study}/{rule} {name} {variant} [{r["side"]}]',
                sourceFile=str(path.relative_to(ROOT)), n=r['n'], wins=r['wins'],
                winRate=r['winRate'], netPnl=r['netPnl'],
                maxLosses=r['maxConsecutiveLosses'], maxLossesWithinSegment=None,
                maxBudget=r['maxBudget'], maxDrawdown=r['maxDrawdown'],
                publicationLagMs=r.get('publicationLagMs'), **old_rounds(r),
            ))
            (selected if record['classification'] == 'strict_under_11' else excluded).append(record)
    return selected, excluded


def mature_records():
    path = BASE / 't069_fixed_direction_martingale_20261118/results.json'
    data = load(path)
    rows = []
    for side, g in data['groups'].items():
        r = g['scenarios']['martin11_2047']
        failures = r['elevenLossCycles']
        tail = r['unclosedCyclePnl']
        stopped = bool(r['skipped'].get('bankroll_stop'))
        record = check(dict(
            study='T069', rule='mature', variant='', cutoffSeconds=None,
            source='original_mature', profile='main', split='all', side=side,
            label=f'T069 原成熟0.80–0.85尾盘 [{side}]',
            sourceFile=str(path.relative_to(ROOT)), dates=g['dates'],
            n=r['trades'], wins=r['wins'], winRate=r['winRate'], netPnl=r['netPnl'],
            maxLosses=r['maxConsecutiveLosses'], maxLossesWithinSegment=None,
            maxBudget=r['maxPrincipalPerTrade'], maxCashCost=r['maxCashCostPerTrade'],
            maxDrawdown=r['maxSettledEquityDrawdown'], publicationLagMs=None,
            completedPnl=r['netPnl'] - tail if not failures else None,
            completedRounds=r['closedCycles'] - failures,
            negativeWinningRounds=None, mixedClosedPnl=0.,
            failurePnl=None if failures else 0., failures=failures,
            stopPnl=0., stopped=stopped, gapPnl=None, gapRounds=None,
            unfinishedPnl=tail, unfinishedLosses=r['unclosedNextRound'] - 1,
            stopLosses=0, maxChainLosses=None, partitionComplete=not failures,
            gapHandling='legacy_no_gap_reset', feeBudget='principal_plus_fee',
        ))
        if record['classification'] == 'strict_under_11':
            rows.append(record)
    return rows


def money(value):
    return '未分拆' if value is None else f'{value:+.2f}'


def streak(r):
    segment = r.get('maxLossesWithinSegment')
    return f'{segment if segment is not None else "未分段"}／{r["maxLosses"]}'


def table(lines, rows):
    lines.extend([
        '| 策略 | 成交／完成轮 | 连亏：片段／串接 | 归1U完成轮收益U | 缺口中断U | 结尾未完U（亏数） | 截止净收益U | 最大单注U |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ])
    for r in rows:
        gap = '旧版未截断' if r['gapPnl'] is None else money(r['gapPnl'])
        lines.append(
            f'| {r["label"]} | {r["n"]}／{r["completedRounds"]} | {streak(r)} | '
            f'{money(r["completedPnl"])} | {gap} | {money(r["unfinishedPnl"])}（{r["unfinishedLosses"]}） | '
            f'{money(r["netPnl"])} | {r["maxBudget"]:.0f} |')
    lines.append('')


def make_report(primary, strict, conditional, stopped, official, singles, mature, aliases):
    rows086 = [r for r in primary if r['study'] == 'T086'
               and r['classification'] in ('strict_under_11', 'segment_only_under_11')]
    lines = [
        '# T087：全部少于11连亏倍投候选汇总', '',
        '整理日期2026-11-30。本页合并已归档结果，没有重跑策略、增加行情或改变实盘。主表采用双向共享2047U、1U起步、亏后翻倍、赢后归1U、最多11单（1至1024U）。', '',
        '主要样本为北京时间2026-08-21至2026-10-03的3752个结算市场、20个观测日期；近期回放3510个相邻目标、57个连续数据片段，有缺口，不是连续43天，也不是11月Windows新数据。T069原成熟模型仅到09-06，单独展示。', '',
        f'合并后有{len(primary)}条币安全段主参数账户，严格串接少于11连亏且无失败/停单{len(strict)}条；仅连续片段少于11次且无失败/停单{len(conditional)}条；片段不足11次但资金已停止{len(stopped)}条。是参数账户数，包含旧控制、EMA与时间窗版本，不能当成独立有效策略数。', '',
        '## 收益和连亏怎么看', '',
        '“完成轮”只指赢一次后归1U的资金链。跟随窗口到期后等待新信号仍承接倍投档位；数据缺口重置不算赢后完成。归1U也可能整轮亏损，风险表保留负收益完成轮数。', '',
        '近期总收益＝完成轮＋11单失败＋资金停止＋缺口中断＋结尾未完成。尾部和缺口里的失败单已经结算，不能当作浮亏删除。无失败/停单的表中总收益就是完成轮、缺口和尾部三项之和。截止余额＝2047U＋截止净收益。', '',
        '连亏同时展示连续片段与原始账本串接值；缺口之间的失败交易被账本相邻排列，不代表未观测期间仍连续失败。机器清单另保留同一资金链最大亏损数。旧引擎没有按缺口截断，写“旧版未截断”，不把未知项填0。', '',
        '主组沿用冻结手续费与历史盘口模拟成交，默认300ms订单。旧T070未额外模拟K线公布延迟；T071/T072/T074选1秒公布，T073保留原信号时序。近期K线晚到1秒、严格价<0.50、盘口≤2秒并按放大金额重验深度；最新T086禁末60秒。不同价格/时间/信号模型不混作统一排名。', '',
        '## 最新固定方向跟随：全部无11单失败和资金停止的主参数', '',
        'N／H＝首次连续N局同向后，在后续最多H个紧邻市场固定跟触发方向，赢一次就停。未成交或等待结算也消耗窗口；窗口结束未赢等待新信号但不回1U。N=5/6、H=1沿用T083，以下列出便于比较，严格主表不重复计数。', '',
    ]
    # Include the two deduplicated H1 controls in the presentation only.
    display = rows086 + [a['record'] for a in aliases]
    display.sort(key=lambda r: (r['threshold'], r['horizon']))
    table(lines, display)
    lines += [
        '4／2须单列：连续片段8次、资金链8次，但跨缺口串接11次。它属于“片段内未满11次”，不属于“整个已记录账本串接仍未满11次”。5／3、5／4分别为片段5次/串接7次，5／5为片段7次/串接9次。此处补全此前只展示连续片段的口径。', '',
        '### 次数增加是否一定赚更多', '',
        '| N／H | 笔数 | 胜率 | 完成轮 | 截止净收益U | 1秒下单净收益U | 固定1U净收益U | 最大单注U | 去最佳一笔后的账面U |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    focus = {(4, 2), (5, 2), (5, 4), (5, 5), (6, 2), (6, 3)}
    for r in display:
        if (r['threshold'], r['horizon']) not in focus:
            continue
        lines.append(f'| {r["threshold"]}／{r["horizon"]} | {r["n"]} | {r["winRate"]:.2%} | '
                     f'{r["completedRounds"]} | {money(r["netPnl"])} | {money(r["pressure"]["netPnl"])} | '
                     f'{money(r["fixedNetPnl"])} | {r["maxBudget"]:.0f} | {money(r["netWithoutBestTrade"])} |')
    lines += [
        '', '5／5比5／2多40笔，却少赚37.01U；最大单注由64增至128U，完成轮只多9轮。比5／4多9笔、主组多赚15.60U，但最大单注由32增至128U。5／5可以保留为高频候选，当前结果不支持次数越多收益就越好。', '',
        '4／2主组+1221.99U，1秒订单下变为−64.98U：完成轮+300.96U、缺口中断−365.94U、尾部0。主组最大盈利一笔约1280.29U，去掉该笔的账面总额为−58.30U，说明利润集中；这不是重跑删除该笔后的路径。', '',
        '六连2/3局的固定1U及1秒订单对照均为正，单注最高16U；但独立起步末段分别只有4/5笔。它们适合继续冻结观察，现有数量不足以定为成熟策略。', '',
        '## 严格串接少于11次：全部双向共享主参数', '',
        '不按正收益再次筛选；净亏损且尾部未完的A6＋1小时EMA等也保留。下列旧对照不相加为组合收益。', '',
    ]
    for study in sorted({r['study'] for r in strict}):
        subset = [r for r in strict if r['study'] == study]
        lines += [f'### {study}：{len(subset)}条', '']
        table(lines, subset)
    lines += ['## 仅连续片段少于11次：缺口条件候选', '']
    table(lines, conditional)
    lines += [
        '## 尚未11单全输但余额不足停止：不作为正常尾部未完', '',
        '| 策略 | 笔数 | 连亏：片段／串接 | 完成轮收益U | 缺口中断U | 停单链已亏U | 截止净收益U | 截止余额U |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for r in stopped:
        lines.append(f'| {r["label"]} | {r["n"]} | {streak(r)} | {money(r["completedPnl"])} | '
                     f'{money(r["gapPnl"])} | {money(r["stopPnl"])} | {money(r["netPnl"])} | {r["endingCapital"]:.2f} |')
    lines += ['', '以上N4/H3、H5停在同一资金链10次失败，下一档需1024U，实际余额已不足；不能因为还没下到第11单就算资金可持续。', '',
              '## 资金压力与赢后归1U仍亏的轮数', '',
              '1秒压力是独立重放总账户结果，包含缺口、尾部及停单损失；不是把主组金额乘系数。', '',
              '| 策略 | 最大单注U | 最大回撤U | 归1U仍亏轮数 | 1秒下单：净收益U／串接连亏／状态 |',
              '|---|---:|---:|---:|---|']
    for r in strict + conditional:
        p = r.get('pressure')
        if p:
            status = '、'.join((['11单失败'] if p['failures'] else []) + (['资金停单'] if p['stopped'] else [])) or '未停'
            pressure = f'{money(p["netPnl"])}／{p["maxLosses"]}／{status}'
        else:
            pressure = '无同口径数据'
        lines.append(f'| {r["label"]} | {r["maxBudget"]:.0f} | {r["maxDrawdown"]:.2f} | '
                     f'{r["negativeWinningRounds"]} | {pressure} |')
    lines += ['', '## 官方结果触发对照：单独保留', '',
              '以下采用官方结果实际可获得时刻触发，不能用来替代币安触发的机会数；不是新增回测。', '']
    table(lines, official)
    lines += ['## 旧单方向结果与原成熟尾盘：单独附录', '',
              f'另保留{len(singles)}条旧UP/DOWN独立账户和{len(mature)}条T069原成熟模型。完整表见[单方向附录](单方向及原成熟模型附录.md)，不能把两方向结果相加冒充双向共享账户。', '',
              'T069使用0.80–0.85高价入场、本金费用另计；低价组是含费预算。其赢后归1U不等于整轮回本，也不能据高胜率替代低价组赔率。', '',
              '## 来源、重复项和复现', '',
              '仅删除经过T086控制复现的N5/H1与T083/F5禁末60秒、N6/H1与T083/F6禁末60秒两条重复主记录。其余旧报告NONE、baseline或相同时间窗控制保留来源标签，不当成独立策略。', '',
              'T065–T074已有主参数、T079/T082/T083/T084轮次审计和T086矩阵纳入清单；T078/T080/T081重复控制由后续版本覆盖。更早研究若没有11档资金链统计，不编造对应收益。不同盘口模型、不同资金或时间压力不额外包装为新主策略。', '',
              '所有历史次数只是本段观测，尚未看到11次失败不代表未来不会出现；反复查看旧留后段也不是新的样本外。下一步应固定少量版本，用新增连续数据和相同执行约束观察。', '',
              '脚本：`scripts/analysis/consolidate_martingale_candidates.py`；运行：`.venv/bin/python scripts/analysis/consolidate_martingale_candidates.py`。拒绝覆盖已有归档。`results.json`保留全部主账户、分类、压力、旧单方向及控制别名，`manifest.json`保存输入哈希及核对计数。', '']
    return '\n'.join(lines)


def main():
    if OUT.exists():
        raise SystemExit('Refusing to overwrite existing T087 artifacts')
    remember(Path(__file__).resolve())
    remember(SCOPE)
    remember(ROOT / 'src/arb_research/evaluation/round_accounting.py')
    verified = dict(T085=verify_manifest(T085 / 'manifest.json', 'inputHashes'),
                    T086=verify_manifest(T086 / 'manifest.json', 'inputs'))
    older = load(T085 / 'results.json')
    path086 = T086 / 'statistics.json'
    data086 = load(path086)
    primary = [check(deepcopy(r)) for r in older['primary']]
    official = [check(deepcopy(r)) for r in older['official']]
    aliases = []
    index086 = {(r['threshold'], r['horizon'], r['cutoffSeconds'], r['sizing'], r['profile'], r['split']): r
                for r in data086}
    if len(index086) != len(data086):
        raise ValueError('duplicate T086 account keys')
    for row in data086:
        if not (row['cutoffSeconds'] == 60 and row['sizing'] == 'martin11'
                and row['profile'] == 'main' and row['split'] == 'all'):
            continue
        r = bounded_record(row, path086)
        for profile, key in [('delay1000', 'pressure'), ('candleLag5', 'candlePressure')]:
            r[key] = bounded_record(index086[(row['threshold'], row['horizon'], 60, 'martin11', profile, 'all')], path086)
        fixed = index086[(row['threshold'], row['horizon'], 60, 'fixed', 'main', 'all')]
        r['fixedNetPnl'], r['fixedN'] = fixed['netPnl'], fixed['n']
        if row['horizon'] == 1 and row['threshold'] in (5, 6):
            old = next(x for x in primary if x['study'] == 'T083' and x['rule'] == f'F{row["threshold"]}'
                       and x['cutoffSeconds'] == 60)
            for key in ('n', 'wins', 'maxLosses', 'maxBudget', *ACCOUNTING, 'netPnl'):
                if isinstance(r[key], float):
                    if not isclose(r[key], old[key], abs_tol=1e-7):
                        raise ValueError(f'control mismatch: {key}')
                elif r[key] != old[key]:
                    raise ValueError(f'control mismatch: {key}')
            aliases.append(dict(alias=r['label'], canonical=old['label'], record=r))
        else:
            primary.append(r)
    groups = {name: [r for r in primary if r['classification'] == name]
              for name in ('strict_under_11', 'segment_only_under_11', 'stopped_before_11_in_chain')}
    strict, conditional, stopped = groups.values()
    if (len(primary), len(strict), len(conditional), len(stopped), len(aliases)) != (137, 80, 1, 2, 2):
        raise ValueError('unexpected candidate reconciliation counts')
    singles, excluded_singles = old_single_direction()
    mature = mature_records()
    report = make_report(primary, strict, conditional, stopped, official, singles, mature, aliases)
    appendix = ['# T087：旧单方向与原成熟模型附录', '',
                'UP/DOWN各自是独立2047U账户；用户以双向交易为主，下面仅留作完整历史索引，不相加利润、胜率或连亏。旧组不按缺口截断资金链，连亏为原串接口径。', '',
                '## 原成熟尾盘模型', '',
                '样本为2026-08-21至09-06；本金1U、费用另计，最大单注列为本金，不代表含费现金支出。归1U完成轮按无11档失败的已关闭资金链分拆；原摘要未提供负收益完成轮数。', '']
    table(appendix, mature)
    for study in sorted({r['study'] for r in singles}):
        appendix += [f'## {study}', '']
        table(appendix, [r for r in singles if r['study'] == study])
    for name, expected in HASHES.items():
        if digest(ROOT / name) != expected:
            raise RuntimeError(f'input changed during consolidation: {name}')
    counts = dict(Counter(r['classification'] for r in primary))
    result = dict(id='T087', primary=primary, strict=strict, conditional=conditional, stopped=stopped,
                  official=official, singleDirection=singles, excludedSingleDirection=excluded_singles,
                  mature=mature, aliases=aliases)
    OUT.mkdir()
    (OUT / REPORT).write_text(report, encoding='utf-8')
    (OUT / '单方向及原成熟模型附录.md').write_text('\n'.join(appendix), encoding='utf-8')
    (OUT / 'results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    outputs = {p.name: digest(p) for p in OUT.iterdir() if p.is_file()}
    manifest = dict(id='T087', createdAt=datetime.now(timezone.utc).isoformat(), inputHashes=HASHES,
                    verifiedFrozenInputs=verified, inputsUnchanged=True, primaryCount=len(primary),
                    classifications=counts, duplicateControls=len(aliases), officialCount=len(official),
                    independentDirectionCount=len(singles), matureCount=len(mature),
                    newBacktests=False, newOutOfSampleData=False, outputHashes=outputs)
    (OUT / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(dict(report=str(OUT / REPORT), primary=len(primary), counts=counts,
                          aliases=len(aliases), singles=len(singles), mature=len(mature),
                          inputHashes=len(HASHES), frozenInputsVerified=verified), ensure_ascii=False))


if __name__ == '__main__':
    main()
