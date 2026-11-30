#!/usr/bin/env python3
"""T084: frozen candle patterns, replayed with existing audited execution engines."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from arb_research.evaluation.candle_patterns import PATTERN_RULES, pattern_trigger
from arb_research.evaluation.round_cycles import CycleAccount
from arb_research.evaluation.entry_deadline import EntryDeadlineBookTape
from arb_research.evaluation.exact_streak_follow import exact_streak_follow_trigger
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from arb_research.evaluation.cycle_extensions import contiguous_segments, loss_continuity
from arb_research.features.candles import aggregate_bars
from analyze_round_cycles import audit_accounts
from analyze_f1_martingale import audit_episodes, load, dump, digest, date
from analyze_long_streak_follow_martingale import BOOK_CONTROL, CASES, FROZEN, PROFILES

PLAN = ROOT/'docs/实体吞没首次换向与十字星反买验证计划_T084.md'
T082 = ROOT/'outputs/research_tests/t082_long_streak_follow_martingale_20261130/20261130T072809854101Z'
T083 = ROOT/'outputs/research_tests/t083_follow_entry_deadline_20261130/20261130T075307742253Z'
RULES = (*PATTERN_RULES, 'F1', 'F5', 'F6')
CUTOFFS = (60, 30, 0)
CAPITAL = 2047.
NAMES = dict(EG='首次换向且实体吞没，仅跟一次', D10='10%十字星反买至首胜',
             D20='20%十字星反买至首胜', DS10='前根同向+10%十字星反买至首胜',
             DS20='前根同向+20%十字星反买至首胜', F1='原首次换向仅跟一次',
             F5='五连同向仅跟一次', F6='六连同向仅跟一次')


def control(account, summary, key, previous, names):
    old = previous[names]
    normalized = dict(summary, capital=old['capital'], startingCapital=old['startingCapital'],
                      endingCapital=old['startingCapital']+summary['netPnl'])
    assert normalized == old, ('legacy summary mismatch', key)
    old_trades = previous['ledgers'][names]
    assert len(account.ledger) == len(old_trades)
    for t, before in zip(account.ledger, old_trades):
        assert {k:v for k,v in t.items() if k != 'cashAfterSettlement'} == {
            k:v for k,v in before.items() if k != 'cashAfterSettlement'}, ('legacy trade mismatch', key)
        assert abs(t['cashAfterSettlement']-before['cashAfterSettlement']-(CAPITAL-old['capital'])) < 1e-8
    assert account.cycles == previous['opportunities'][names]
    assert account.episodes == previous['episodes'][names]


def render(results, manifest):
    def pick(rule, sizing, cutoff=60, profile='main', split='all'):
        return next(r for r in results if (r['rule'],r['sizing'],r['cutoffSeconds'],r['profile'],r['split'])
                    == (rule,sizing,cutoff,profile,split))
    lines = ['# T084：实体吞没首次换向与十字星反买', '',
             f'生成UTC：{manifest["createdAt"]}；历史时刻均为北京时间。', '',
             f'[扫描前计划](../../../../docs/{PLAN.name})。3752官方市场、3510相邻目标、20观测日期、57连续片段，'
             '北京时间2026-08-21至10-03。有缺口，没有新增11月数据。', '',
             '实体吞没按实体覆盖、边界含相等；有方向十字星按非零实体/高低振幅≤10%或20%。'
             'DS另要求前根同向，阳十字星买DOWN、阴十字星买UP，固定方向追到首胜后等新信号。'
             'EG只跟下一场一次，倍投等待下次独立吞没信号。K线收盘1秒可用、成交300ms主组。', '',
             '所有规则两个方向共用账户；固定1U与11档1至1024U，初始本金均2047U。'
             '每档价格严格低于0.50、足额新鲜盘口、含冻结手续费，持有到官方结算。'
             '无成交不升档；缺口终止链保留损失；11次全亏记失败，余额不够下一档停止。', '',
             '## 主对照：禁止最后60秒入场', '',
             '|规则|金额方式|胜/笔|胜率|净收益U|最长连续记录连亏|最大注U|最大回撤U|11档失败|资金停单|缺口链/末尾未完|',
             '|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|']
    for rule in RULES:
        for sizing in ('fixed','martin11'):
            r = pick(rule,sizing)
            rate = f'{r["winRate"]:.2%}' if r['n'] else '—'
            lines.append(f'|{rule} {NAMES[rule]}|{sizing}|{r["wins"]}/{r["n"]}|{rate}|{r["netPnl"]:+.3f}|'
                         f'{r["maxConsecutiveLossesWithinSegment"]}|{r["maxBudget"]:.0f}|{r["maxDrawdown"]:.3f}|'
                         f'{r["chainFailures"]}|{r["stopped"]}|{r["gapChains"]}/{r["unfinishedChains"]}|')
    lines += ['', '## 分段、延迟与集中度：禁止最后60秒', '',
              '|规则/金额|前段笔/收益U|验证段笔/收益U|后段笔/收益U|1秒下单笔/收益U/连亏|K线5秒可用笔/收益U|去最佳单U|',
              '|---|---:|---:|---:|---:|---:|---:|']
    for rule in RULES:
        for sizing in ('fixed','martin11'):
            parts = [pick(rule,sizing,split=sp) for sp in ('train','validation','test')]
            cells = '|'.join(f'{r["n"]}/{r["netPnl"]:+.3f}' for r in parts)
            slow, lag = pick(rule,sizing,profile='delay1000'),pick(rule,sizing,profile='candleLag5')
            lines.append(f'|{rule}/{sizing}|{cells}|{slow["n"]}/{slow["netPnl"]:+.3f}/{slow["maxConsecutiveLossesWithinSegment"]}|'
                         f'{lag["n"]}/{lag["netPnl"]:+.3f}|{pick(rule,sizing)["netWithoutBestTrade"]:+.3f}|')
    lines += ['', '## 时间窗敏感性：三个窗从头重放', '',
              '|规则/金额|全时间 笔/净收益U/连亏|禁末30秒 笔/净收益U/连亏|禁末60秒 笔/净收益U/连亏|',
              '|---|---:|---:|---:|']
    for rule in RULES:
        for sizing in ('fixed','martin11'):
            cells = '|'.join(f'{r["n"]}/{r["netPnl"]:+.3f}/{r["maxConsecutiveLossesWithinSegment"]}'
                             for r in [pick(rule,sizing,co) for co in (0,30,60)])
            lines.append(f'|{rule}/{sizing}|{cells}|')
    lines += ['', '## 主组UP/DOWN拆解（同一共享账户的归因）', '',
              '|规则/金额|UP胜/笔/净收益U|DOWN胜/笔/净收益U|', '|---|---:|---:|']
    for rule in PATTERN_RULES:
        for sizing in ('fixed','martin11'):
            r = pick(rule,sizing)
            cells = '|'.join(f'{x["wins"]}/{x["n"]}/{x["netPnl"]:+.3f}' for x in r['bySide'].values())
            lines.append(f'|{rule}/{sizing}|{cells}|')
    lines += ['', '## 失败与审计', '',
              '失败链详见`failure_examples.json`，含全段主组/1秒下单、每个时间窗；'
              '完整账本保留所有损失和数据末尾未完链，没有把末尾亏损删掉。', '',
              f'- {manifest["checks"]["accountLedgersChecked"]}账户、'
              f'{manifest["checks"]["fillsCheckedAcrossIndependentScenarios"]}跨场景成交完成审计；'
              f'{manifest["legacyAccountChecks"]}旧账户汇总、逐笔、机会、资金链复现；'
              f'{manifest["episodeChecks"]}独立机会资金链通过审计。',
              '- 全部成交验证因果时序、源/接收盘口年龄、原结束/资金释放、截止、固定方向、金额和损益。'
              '每市场盘口SHA匹配T078；扫描前后源码、测试、计划、输入SHA一致。',
              f'- 目标前一根无方向开收相等K线{manifest["signalAudit"].get("neutralPreviousCandles",0)}根已排除；'
              '原始信号记录在signals.json.gz，含OHLC、实体占比和可用时间。',
              '- 历史K线采用公布延迟假设，无真实逐根接收时刻；快照不包含全部竞争/排队/回执/赎回成本。'
              '历史少于12连亏不保证未来；11档策略连亏11次已经失败。旧历史反复研究，不能视为新样本外。',
              '- 复现：`.venv/bin/python scripts/analysis/analyze_candle_pattern_cycles.py`。'
              '仅本地只读回测，未启动服务、未改现有策略或下实盘单。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    paths = [Path(__file__),PLAN,CASES,BOOK_CONTROL,FROZEN/'manifest.json',FROZEN/'binance_official_1m.json.gz',
             FROZEN/'official_label_arrivals.json',ROOT/'tests/test_candle_patterns.py',
             *[p/f for p in (T082,T083) for f in ('manifest.json','statistics.json','ledgers.json.gz','opportunities.json.gz','episodes.json.gz')],
             *[ROOT/'scripts/analysis'/p for p in ('analyze_f1_martingale.py','analyze_round_cycles.py','analyze_long_streak_follow_martingale.py')],
             *[ROOT/'src/arb_research'/p for p in ('evaluation/candle_patterns.py','evaluation/round_cycles.py',
                'evaluation/opportunity_martingale.py','evaluation/entry_deadline.py','evaluation/exact_streak_follow.py',
                'evaluation/cycle_extensions.py','evaluation/direction_reversion.py','execution/budget.py',
                'data_access/alignment.py','features/candles.py')]]
    hashes = {str(p.relative_to(ROOT)):digest(p) for p in paths}
    cases = load(CASES)
    case_map = {c['marketId']:c for c in cases}
    positions = {c['startUs']:i for i,c in enumerate(cases)}
    segments = contiguous_segments(cases)
    bars,candle_audit = aggregate_bars(load(FROZEN/'binance_official_1m.json.gz')['bars'],5)
    bar_map = {b['open_us']:b for b in bars}
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro',uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    assert [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')] == load(FROZEN/'manifest.json')['sourceFiles']
    accounts = {(profile,rule,sizing,cutoff,split):
                (OpportunityMartingaleAccount(sizing,CAPITAL,delay) if rule in ('EG','F1','F5','F6')
                 else CycleAccount('R2',sizing,CAPITAL,delay))
                for profile,(delay,lag) in PROFILES.items() for rule in RULES
                for sizing in ('fixed','martin11') for cutoff in CUTOFFS for split in ('all','train','validation','test')}
    previous_books = load(BOOK_CONTROL)['bookRowsSha256ByMarket']
    book_hashes,signal_log,signals_by_id = {},[],{}
    signal_audit = Counter()
    for i,case in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us',(case['marketId'],))]
        h = hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        assert h == previous_books[case['marketId']], 'book tape changed'
        book_hashes[case['marketId']] = h
        tapes = {cutoff:EntryDeadlineBookTape(rows,cutoff) for cutoff in CUTOFFS}
        signals = {(lag,rule): (pattern_trigger(case,rule,bar_map,lag) if rule in PATTERN_RULES else
                   exact_streak_follow_trigger(case,rule,'binance_closed',bar_map,{},lag))
                   for lag in (1,5) for rule in RULES}
        for (lag,rule),signal in signals.items():
            if signal:
                signals_by_id[lag,rule,case['marketId']] = signal
                signal_log.append(dict(lagSeconds=lag,rule=rule,**{k:v for k,v in signal.items() if k != 'rule'}))
                signal_audit[f'{rule}_lag{lag}'] += 1
        prev = bar_map.get(case['startUs']-300_000_000)
        if prev and prev['open'] == prev['close']:
            signal_audit['neutralPreviousCandles'] += 1
        for (profile,rule,sizing,cutoff,split),account in accounts.items():
            if split == 'all' or split == case['split']:
                account.process(case,signals[PROFILES[profile][1],rule],tapes[cutoff])
        if (i+1)%250 == 0 or i+1 == len(cases):
            print(f'markets {i+1}/{len(cases)}; settled cross-scenario trades {sum(len(a.ledger) for a in accounts.values())}',flush=True)
    con.close()
    old = {}
    for name,directory in (('T082',T082),('T083',T083)):
        fields = ('source','profile','rule','sizing','capital',*(['cutoffSeconds'] if name == 'T083' else []),'split')
        old[name] = {'|'.join(str(r[k]) for k in fields):r for r in load(directory/'statistics.json')}
        old[name].update({f:load(directory/(f+'.json.gz')) for f in ('ledgers','opportunities','episodes')})
    results,ledgers,cycles,episodes,failures = [],{},{},{},[]
    legacy_checks = 0
    for key,account in accounts.items():
        profile,rule,sizing,cutoff,split = key
        r = account.finish()
        r.update(source='binance_closed',profile=profile,rule=rule,sizing=sizing,capital=CAPITAL,split=split)
        r.update(loss_continuity(account.ledger,segments))
        if rule in ('F5','F6'):
            r['cutoffSeconds'] = cutoff
            encoded_old = '|'.join(map(str,('binance_closed',profile,rule,sizing,CAPITAL,cutoff,split)))
            control(account,r,key,old['T083'],encoded_old)
            legacy_checks += 1
        elif rule == 'F1' and cutoff == 0:
            old_capital = 100. if sizing == 'fixed' else CAPITAL
            encoded_old = '|'.join(map(str,('binance_closed',profile,rule,sizing,old_capital,split)))
            control(account,r,key,old['T082'],encoded_old)
            legacy_checks += 1
        r['cutoffSeconds'] = cutoff
        op = isinstance(account,OpportunityMartingaleAccount)
        chains = account.episodes if op else account.cycles
        r.update(chainFailures=sum(e['status']=='eleven_losses' for e in chains),
                 unfinishedChains=sum(e['status']=='open_at_data_end' for e in chains),
                 gapChains=sum(e['gapAbandoned'] for e in chains),chainKind='opportunityEpisode' if op else 'fixedSideCycle')
        signals = {c['cycleId']:signals_by_id[PROFILES[profile][1],rule,c['triggerMarketId']] for c in account.cycles}
        for t in account.ledger:
            actual = case_map[t['marketId']]
            sig = signals[t['cycleId']]
            assert sig['readyUs'] == t['cycleSignalReadyUs'] and sig['side'] == t['side']
            assert t['decisionUs'] < t['executionUs'] < actual['endUs']-cutoff*1_000_000
            assert t['endUs'] == actual['endUs']
            assert t['releaseUs'] == max(actual['endUs']+60_000_000,actual['labelAvailableUs'])
            assert t['budget'] == (float(2**((t['episodeStep'] if op else t['round'])-1)) if sizing=='martin11' else 1.)
        assert abs(sum(t['pnl'] for t in account.ledger)-r['netPnl']) < 1e-8
        assert abs(sum(t['pnl'] for t in chains)-r['netPnl']) < 1e-8
        encoded = '|'.join(map(str,key))
        if split == 'all' and profile in ('main','delay1000'):
            for chain in chains:
                if chain['status'] not in ('eleven_losses','bankroll_stop'):
                    continue
                id_key = 'episodeId' if op else 'cycleId'
                ts = [t for t in account.ledger if t.get(id_key)==chain[id_key]]
                between = cases[positions[ts[0]['startUs']]:positions[ts[-1]['startUs']]+1] if ts else []
                gaps = sum(a['endUs']!=b['startUs'] for a,b in zip(between,between[1:]))
                assert gaps == 0
                failures.append(dict(account=encoded,**chain,targetGaps=gaps,tradesDetail=ts,
                                     firstExecution=date(ts[0]['executionUs']) if ts else None,
                                     lastExecution=date(ts[-1]['executionUs']) if ts else None))
        results.append(r)
        ledgers[encoded],cycles[encoded] = account.ledger,account.cycles
        if op:
            episodes[encoded] = account.episodes
    checks = audit_accounts(accounts)
    episode_checks = audit_episodes({k:a for k,a in accounts.items() if isinstance(a,OpportunityMartingaleAccount)})
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed: {p}'
    manifest = dict(id='T084',version='closed-candle-pattern-cycles-v1',createdAt=created.isoformat(),inputs=hashes,
                    profiles=PROFILES,rules=RULES,cutoffSeconds=CUTOFFS,mainCutoffSeconds=60,capital=CAPITAL,
                    bookRowsSha256ByMarket=book_hashes,checks=checks,episodeChecks=episode_checks,
                    legacyAccountChecks=legacy_checks,candleAudit=candle_audit,signalAudit=dict(signal_audit),
                    targetMarkets=len(cases),continuousTargetSegments=len(set(segments.values())),
                    liveStrategiesChanged=False,newOutOfSampleData=False,reportTimeZone='Asia/Shanghai',clientTimeZone='Asia/Jakarta')
    # Create a valid archive only after every replay and audit succeeds.
    out = ROOT/'outputs/research_tests/t084_candle_pattern_cycles_20261130'/created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True,exist_ok=False)
    for filename,data in [('manifest.json',manifest),('statistics.json',results),('ledgers.json.gz',ledgers),
                          ('cycles.json.gz',cycles),('episodes.json.gz',episodes),('signals.json.gz',signal_log),
                          ('failure_examples.json',failures)]:
        dump(out/filename,data)
    dump(out/'source-snapshot.json.gz',{str(p.relative_to(ROOT)):p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py','.md')})
    (out/'实体吞没首次换向与十字星反买验证.md').write_text(render(results,manifest),encoding='utf-8')
    print(json.dumps(dict(out=str(out),checks=checks,legacyAccountChecks=legacy_checks),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
