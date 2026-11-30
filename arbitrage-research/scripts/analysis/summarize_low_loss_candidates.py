#!/usr/bin/env python3
"""Compile existing reports; no new trading signals or parameter search."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'src'))
from analyze_f1_martingale import load, dump, digest

BASE = ROOT/'outputs/research_tests'
PATHS = dict(
    history=BASE/'t073_ema_filters_20261120/historical_catalog.json',
    ema=BASE/'t073_ema_filters_20261120/results.json',
    scope=BASE/'t074_entry_scope_20261121/results.json',
    reversal=BASE/'t079_extended_round_cycles_20261128/20261128T082237586770Z/statistics.json',
    follow=BASE/'t082_long_streak_follow_martingale_20261130/20261130T072809854101Z/statistics.json',
    cutoff=BASE/'t083_follow_entry_deadline_20261130/20261130T075307742253Z/statistics.json')


def summarize(run):
    paths = {**PATHS,'current':run/'statistics.json','currentManifest':run/'manifest.json',
             'failures':run/'failure_examples.json','script':Path(__file__)}
    hashes = {str(p.relative_to(ROOT)):digest(p) for p in paths.values()}
    data = {k:load(v) for k,v in PATHS.items()}
    current = load(run/'statistics.json')
    assert load(run/'manifest.json')['id']=='T084'
    records = []

    def add(origin,r,label,side='BOTH',source='binance_closed',cutoff=None,notes='',report=None):
        streak = r.get('maxConsecutiveLossesWithinSegment',r['maxConsecutiveLosses'])
        if not r['n'] or streak >= 12:
            return
        stopped = r.get('stopped',bool(r.get('rejections',{}).get('bankroll_stop')))
        failures = r.get('chainFailures',r.get('elevenLossEpisodes',r.get('elevenLossCycles',r.get('capLossCycles',0))))
        records.append(dict(origin=origin,label=label,side=side,source=source,cutoffSeconds=cutoff,
                            n=r['n'],wins=r['wins'],winRate=r['winRate'],netPnl=r['netPnl'],
                            maxLosses=streak,maxBudget=r['maxBudget'],maxDrawdown=r['maxDrawdown'],
                            stopped=stopped,elevenFailures=failures,sizing=r.get('sizing','fixed'),
                            profitable=r['netPnl']>0,notes=notes,report=report,
                            streakBasis='continuous_segment' if 'maxConsecutiveLossesWithinSegment' in r else 'original_full_ledger'))

    # The old machine catalog includes all main controls, including losing ones.
    for row in data['history']['mainControls']:
        add(row['study'],row['all'],f'{row["rule"]} {row["name"]}',row['side'],
            notes=f'公布延迟{row["publicationLagMs"]}ms；末段{row["test"]["n"]}笔/{row["test"]["netPnl"]:+.3f}U',
            report=row['source'])
    for r in data['history']['matureDifferentExecutionModel']:
        records.append(dict(origin='T064/T069',label='原0.80–0.85成熟尾盘策略',side=r['side'],
                            source='original_mature',cutoffSeconds=None,n=r['n'],wins=r['wins'],
                            winRate=r['wins']/r['n'],netPnl=r['netPnl'],maxLosses=r['maxConsecutiveLosses'],
                            maxBudget=1.,maxDrawdown=r['maxDrawdown'],stopped=None,elevenFailures=None,
                            sizing='fixed_principal_fee_extra',profitable=r['netPnl']>0,dates=r['dates'],
                            notes='本金1U、费用另计；不是低价含费预算模型，独立方向，不能合计账户',
                            report='outputs/research_tests/t069_fixed_direction_martingale_20261118/固定全UP全DOWN有限倍投验证.md',
                            streakBasis='original_full_ledger'))
    # Explicit EMA filters only: ES is equivalent to E; X is a coverage control.
    for r in data['ema']:
        if (r['side']=='BOTH' and r['split']=='all' and r['delayMs']==300 and r['odds']=='gross_le_050'
                and r['variant'] in ('NONE','15m-E','60m-E') and r['sizing'] in ('fixed','martin11_2047')):
            add('T073',r,f'{r["rule"]}/{r["variant"]}',notes='EMA已收盘数据过滤；与原报告相同盘口模型',
                report='outputs/research_tests/t073_ema_filters_20261120/大周期EMA过滤验证.md')
    for r in data['scope']:
        if (r['split']=='all' and r['delayMs']==300 and r['publicationLagMs']==1000 and r['odds']=='gross_le_050'
                and r['sizing'] in ('fixed','martin11_2047')):
            add('T074',r,f'{r["strategy"]}/{r["profile"]}',notes='K线1秒公布；名义价格≤0.50，主参数对照',
                report='outputs/research_tests/t074_entry_scope_20261121/入场范围放宽对照.md')
    for origin,key in (('T079','reversal'),('T082','follow'),('T083','cutoff'),('T084','current')):
        for r in current if key=='current' else data[key]:
            if r['split']!='all' or r['profile']!='main' or (r['sizing']!='fixed' and r['capital']!=2047.):
                continue
            if key=='reversal' and not r['rule'].startswith('R'):
                continue
            if key=='follow' and r['rule'] in ('F5','F6'):
                continue  # Superseded by the three-window T083 account replay.
            if key=='current' and r['rule'] in ('F1','F5','F6'):
                continue  # Controls are already catalogued above.
            add(origin,r,r['rule'],source=r['source'],cutoff=r.get('cutoffSeconds',0),
                notes='严格价格<0.50；币安K线1秒可用或官方标签实际到达，最终按官方结果',
                report=str((run/'实体吞没首次换向与十字星反买验证.md').relative_to(ROOT)) if key=='current' else str(PATHS[key].relative_to(ROOT)))

    lines = ['# 少于12连亏的历史候选与T084新想法结论', '',
             '整理日期2026-11-30。历史北京时间2026-08-21至10-03，20个观测日期、57个相邻目标连续片段，'
             '非连续43天；无11月Windows新增数据。以下含费收益都是冻结历史回放结果。', '',
             '## 先读结论', '',
             '有值得继续观察的候选；目前没有足够依据把任何一条称为已证实可靠的盈利马丁。'
             '按用户“不到12连亏”保留所有符合的主参数记录，但另分盈利、亏损、资金停单和11档失败。'
             '11档包含首单1U，最高1024U，11次全亏已经失败；不是等到第12次才失败。', '',
             'F5/F6固定与倍投均盈利，延迟压力全段也为正；F6样本更少。'
             'R7可保留低优先级研究；R6固定亏损、压力单注1024U。F2/R5主组倍投利润高，但1秒下单会大亏，不能只看主组。', '',
             '本次实体吞没降低原F1连亏，但仍负收益。两个十字星版本在10%/20%阈值均出现11档失败，未筛出新盈利候选。', '',
             '## 近期连续次数策略：币安已收盘方向、共享账户', '',
             'F表示首次达到对应连续次数后只跟下一局一次，亏后等下次新信号；'
             'R表示首次达到次数后固定反买直到首胜。主组300ms下单、K线1秒可用。'
             'F5/F6采用最新禁止末60秒，其他为原全时间结果，不能把时间窗混同。', '',
             '|策略/尾部禁入秒|固定胜/笔|固定收益U|固定连亏|倍投胜/笔|倍投收益U|倍投连亏|倍投最大注U|1秒下单倍投收益U|',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for rule,rows,cutoff in [('F2',data['follow'],0),('F5',data['cutoff'],60),('F6',data['cutoff'],60),
                             ('R5',data['reversal'],0),('R6',data['reversal'],0),('R7',data['reversal'],0)]:
        def pick(sizing,profile):
            return next(r for r in rows if r['source']=='binance_closed' and r['rule']==rule and r['split']=='all'
                        and r['profile']==profile and r['sizing']==sizing and (sizing=='fixed' or r['capital']==2047.)
                        and r.get('cutoffSeconds',0)==cutoff)
        f,m,slow = pick('fixed','main'),pick('martin11','main'),pick('martin11','delay1000')
        lines.append(f'|{rule}/{cutoff}|{f["wins"]}/{f["n"]}|{f["netPnl"]:+.3f}|{f["maxConsecutiveLossesWithinSegment"]}|'
                     f'{m["wins"]}/{m["n"]}|{m["netPnl"]:+.3f}|{m["maxConsecutiveLossesWithinSegment"]}|'
                     f'{m["maxBudget"]:.0f}|{slow["netPnl"]:+.3f}|')
    lines += ['', 'F2固定版本14连亏，不符合筛选，只有主组倍投数值符合；1秒下单又出现11档失败。'
              'F5去最佳一单后倍投−3.553U，利润集中；F6后段仅2笔全败，不能因为总胜率较高就忽略。'
              'R7末段固定亏损。各策略独立运行，利润不能直接相加。', '',
              '## 旧策略中仍符合的双向固定金额候选', '',
              '旧模型名义价≤0.50，与近期严格<0.50不同；T073前的默认时间窗通常剩余270–30秒。'
              '原始最长连亏跨数据缺口不重置，比连续片段筛选更严格；不将它与近期指标冒充同一口径。'
              '仅列固定金额全段正收益；时间/价格放宽与EMA变体另表。', '',
              '|来源/规则|胜/笔|胜率|固定净收益U|最长连亏|末段笔/净收益U|',
              '|---|---:|---:|---:|---:|---:|']
    for row in data['history']['mainControls']:
        r = row['all']
        if row['side']=='BOTH' and r['n'] and r['netPnl']>0 and r['maxConsecutiveLosses']<12:
            lines.append(f'|{row["study"]}/{row["rule"]} {row["name"]}|{r["wins"]}/{r["n"]}|{r["winRate"]:.2%}|'
                         f'{r["netPnl"]:+.3f}|{r["maxConsecutiveLosses"]}|{row["test"]["n"]}/{row["test"]["netPnl"]:+.3f}|')
    lines += ['', 'S13只有6笔，S3约26–29笔，不能按100%或90%以上样本胜率直接排名。'
              'D1在1秒K线可用口径为51笔39胜；旧0秒口径52笔40胜，不是新增一批数据。', '',
              '## ATR及EMA双向共享账户：T073固定对照', '',
              'E指已收盘15分钟/1小时EMA20方向过滤；ES与E数学等价、X只是数据覆盖对照，避免重复列为策略。'
              'NONE原策略保留；这里仅列全段正收益、少于12连亏，完整金额方案见机器清单。', '',
              '|规则/过滤|胜/笔|胜率|固定收益U|最长连亏|', '|---|---:|---:|---:|---:|']
    for r in records:
        if r['origin']=='T073' and r['side']=='BOTH' and r['sizing']=='fixed' and r['profitable']:
            lines.append(f'|{r["label"]}|{r["wins"]}/{r["n"]}|{r["winRate"]:.2%}|{r["netPnl"]:+.3f}|{r["maxLosses"]}|')
    lines += ['', 'A5为ATR归一化开盘距离≥1.0，A6≥1.5，A7为ATR突破延续。'
              'A5/A6末段合计表现转弱，EMA有些全段结果较好但末段少，不是新增验证样本。', '',
              '## T074低价范围变化：只列符合筛选的主组', '',
              '公布1秒、300ms订单、名义价≤0.50；两个方向共享；固定初始100U、倍投2047U。'
              'baseline原窗口，price_only去0.30下限，time_only去270–30秒窗口，price_time两者都去。', '',
              '|规则/范围|金额|胜/笔|净收益U|最长连亏|11档失败/停单|', '|---|---|---:|---:|---:|---|']
    for r in records:
        if r['origin']=='T074':
            lines.append(f'|{r["label"]}|{r["sizing"]}|{r["wins"]}/{r["n"]}|{r["netPnl"]:+.3f}|'
                         f'{r["maxLosses"]}|{r["elevenFailures"]}/{r["stopped"]}|')
    lines += ['', '放宽并不必然更好：S1_n10全放开末段转亏；D1全放开25连亏（固定）/19连亏（倍投），已经被本筛选排除。', '',
              '## 本次新想法：禁止末60秒', '',
              '|规则|固定胜/笔|固定收益U|固定连亏|倍投收益U|倍投连亏|11档失败/停单|',
              '|---|---:|---:|---:|---:|---:|---|']
    for rule in ('EG','D10','D20','DS10','DS20'):
        pair = [next(r for r in current if r['rule']==rule and r['cutoffSeconds']==60 and r['profile']=='main'
                     and r['split']=='all' and r['sizing']==s) for s in ('fixed','martin11')]
        f,m = pair
        lines.append(f'|{rule}|{f["wins"]}/{f["n"]}|{f["netPnl"]:+.3f}|{f["maxConsecutiveLossesWithinSegment"]}|'
                     f'{m["netPnl"]:+.3f}|{m["maxConsecutiveLossesWithinSegment"]}|{m["chainFailures"]}/{m["stopped"]}|')
    lines += ['', 'EG=实体吞没首次换向；D=有方向十字星，10/20为实体占整根振幅的百分比；DS再要求前根同向。'
              '开收相等的无方向十字星排除。新十字星四版在北京时间2026-10-01 02:02:28至04:01:38，'
              '同一连续片段内各发生11次亏损，链亏约2046.982U，无数据缺口；不是末尾未走完。'
              '之后重置的新链亏损仍计入连续记录，所以账户最长能达到12次，即使每条倍投链最多11档。', '',
              'EG在300ms下单倍投−530.548U，1秒下单却+456.126U，而固定两种都亏，体现成交路径敏感；'
              '不能挑较好延迟场景称为有效策略。十字星10%/20%与前根同向均未改善结论。', '',
              '## 低于12连亏但亏损/停单：近期反例', '',
              '|来源/信号来源/规则/禁入秒|金额|笔数|净收益U|连亏|11档失败|资金停单|',
              '|---|---|---:|---:|---:|---:|---|']
    for r in records:
        if r['origin'] in ('T079','T082','T083','T084') and (not r['profitable'] or r['stopped'] or r['elevenFailures']):
            lines.append(f'|{r["origin"]}/{r["source"]}/{r["label"]}/{r["cutoffSeconds"]}|{r["sizing"]}|'
                         f'{r["n"]}|{r["netPnl"]:+.3f}|{r["maxLosses"]}|{r["elevenFailures"]}|{r["stopped"]}|')
    lines += ['', '官方标签信号必须等结果实际收到，及时覆盖很少，不能把币安即时信号的频率与官方结果胜率混用。'
              '旧100U倍投因资金不足提前停单的结果未纳入本轮主清单，避免假装低连亏有效。', '',
              '## 原成熟尾盘策略：单列不同赔率与费用口径', '',
              '原0.80–0.85主动成交/动量等条件，2026-08-21至09-06旧样本；固定1U本金、费用另计，'
              '不能与低价含费预算账户直接排名或合并方向。', '',
              '|方向|胜/笔|胜率|固定收益U|最长连亏|', '|---|---:|---:|---:|---:|']
    for r in data['history']['matureDifferentExecutionModel']:
        lines.append(f'|{r["side"]}|{r["wins"]}/{r["n"]}|{r["wins"]/r["n"]:.2%}|{r["netPnl"]:+.3f}|{r["maxConsecutiveLosses"]}|')
    lines += ['', '该组也符合不到12连亏，但约0.80入场的赔率与约0.50以下不同；不能据低连亏就套用同一翻倍回本结论。', '',
              '## 完整来源与覆盖', '',
              f'机器清单`低于12连亏候选.json`共{len(records)}条主组记录，含正收益、负收益、单方向与共享账户；'
              '不是独立策略数量，时间窗/资金方式/过滤变体不能相加成独立证据。'
              '以上核心表以双向共享为主；旧UP/DOWN独立结果保留在机器清单及原历史汇总，不把两者收益直接相加。', '',
              '[旧历史低连亏正收益汇总](../../t073_ema_filters_20261120/历史低连亏正收益候选汇总.md)；'
              '[T073 EMA对照](../../t073_ema_filters_20261120/大周期EMA过滤验证.md)；'
              '[T074范围对照](../../t074_entry_scope_20261121/入场范围放宽对照.md)；'
              '[本次完整回测](实体吞没首次换向与十字星反买验证.md)。', '',
              '本汇总覆盖T065–T073旧主清单、T073明确定义的EMA过滤、T074主价格口径，'
              '及T079/T082/T083/T084近期主组；T001–T063不同成交模型仍在总索引，不宣称穷尽全部旧研究。'
              '扫描不同阈值/压力场景不作为额外好策略塞进主清单。数据在同一历史上反复研究，所有候选仍需冻结后观察新数据。', '']
    for p in paths.values():
        assert digest(p)==hashes[str(p.relative_to(ROOT))]
    dump(run/'低于12连亏候选.json',records)
    (run/'低于12连亏候选与本次结论.md').write_text('\n'.join(lines),encoding='utf-8')
    dump(run/'candidate-summary-manifest.json',dict(createdAt=datetime.now(timezone.utc).isoformat(),inputs=hashes,
         records=len(records),sourceSnapshot=Path(__file__).read_text(encoding='utf-8'),
         historicalFilterOnly=True,newBacktests=False,coreManifestChanged=False))
    print(f'candidate summary: {len(records)} records; {run}')


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',required=True,type=Path)
    run = parser.parse_args().run.resolve()
    run.relative_to(BASE.resolve())
    assert run.is_dir()
    summarize(run)
