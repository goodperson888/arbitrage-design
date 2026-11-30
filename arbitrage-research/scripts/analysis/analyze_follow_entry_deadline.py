#!/usr/bin/env python3
"""T083: re-run F5/F6 accounts with no entries in the final 30/60 seconds."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from arb_research.evaluation.entry_deadline import EntryDeadlineBookTape
from arb_research.evaluation.exact_streak_follow import exact_streak_follow_trigger
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from arb_research.evaluation.cycle_extensions import contiguous_segments, loss_continuity
from arb_research.features.candles import aggregate_bars
from analyze_round_cycles import audit_accounts
from analyze_f1_martingale import audit_episodes, load, dump, digest, date
from analyze_long_streak_follow_martingale import BOOK_CONTROL, CASES, FROZEN, PROFILES

PREVIOUS = ROOT/'outputs/research_tests/t082_long_streak_follow_martingale_20261130/20261130T072809854101Z'
PLAN = ROOT/'docs/五六连跟随禁止尾盘入场验证计划_T083.md'
RULES = ('F5', 'F6')
SIZINGS = ('fixed', 'martin11')
CUTOFFS = (0, 30, 60)
CAPITAL = 2047.


def render(results, manifest):
    def pick(source, rule, sizing, cutoff, profile='main', split='all'):
        key = (source, rule, sizing, cutoff, profile, split)
        return next(r for r in results if tuple(r[k] for k in
                    ('source', 'rule', 'sizing', 'cutoffSeconds', 'profile', 'split')) == key)
    lines = ['# T083：五/六连跟随，禁止尾盘入场', '',
             f'生成（UTC）：{manifest["createdAt"]}。所有历史时刻为北京时间。', '',
             f'[扫描前计划](../../../../docs/{PLAN.name})。同一本地2026-08-21至10-03、20个观测日期、'
             f'3752个官方市场、3510相邻目标、{manifest["continuousTargetSegments"]}个连续片段；有缺口，非11月新增行情。', '',
             '## 规则', '',
             '- F5/F6首次连续同向5/6局后，下一局只跟一次。继续同向不重复；亏后下个新信号加倍、赢后回1U，未成交不升档、不重置。各规则独立，UP/DOWN共用账户。',
             '- 对照全时间、剩余≤30秒禁止、剩余≤60秒禁止。决策和模拟执行都必须严格早于截止；从头重放资金路径，不从旧账本事后删除。原市场结束、官方结果和资金释放时间不改变。',
             '- 只测固定1U与11档1至1024U，两者初始本金均2047U，无100U倍投组。11次全亏记链失败、回1U等新信号，余额不足下一档停止；不注资。',
             '- 每档价格严格低于0.50，每秒观察、源/接收盘口年龄均≤2秒、各预算重验足额深度。主组300ms下单、币安收盘1秒可用；1000ms下单及K线5秒可用压力。首次提交失败本市场不重试。',
             '- 冻结费用每份0.07*p*(1-p)，0.01份向下取整、最多0.01U零头；不是当前实盘费用/最小订单承诺。持有到Poly官方结算，最多一笔未结算，官方标签收到且结束至少60秒后资金可用。',
             '- 缺口终止资金链但不抹掉已成交损失；末尾未完单列。最长连亏只在缺失目标市场重置、跨午夜不重置。各时间分段独立启动，旧分段非新增样本外。', '']
    for source, title in [('binance_closed', '币安已收盘5分钟方向'), ('official', '实际收到的官方方向')]:
        lines += [f'## {title}：主组', '',
                  '|规则/禁入尾部秒/金额|胜/笔|胜率|净收益U|最终余额U|最长连续记录连亏|最大单注U|最大回撤U|11档失败|资金停止|缺口链|末尾未完|',
                  '|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|']
        for rule in RULES:
            for cutoff in CUTOFFS:
                for sizing in SIZINGS:
                    r = pick(source, rule, sizing, cutoff)
                    rate = '—' if r['winRate'] is None else f'{r["winRate"]:.2%}'
                    lines.append(f'|{rule}/{cutoff}/{sizing}|{r["wins"]}/{r["n"]}|{rate}|{r["netPnl"]:+.3f}|'
                                 f'{r["endingCapital"]:.3f}|{r["maxConsecutiveLossesWithinSegment"]}|{r["maxBudget"]:.0f}|'
                                 f'{r["maxDrawdown"]:.3f}|{r["elevenLossEpisodes"]}|{r["stopped"]}|'
                                 f'{r["gapAbandonedEpisodes"]}|{r["unfinishedEpisodes"]}|')
        lines += ['', '### 时间分段、延迟与集中度', '',
                  '|规则/禁入秒/金额|前段笔/收益U|验证段笔/收益U|后段笔/收益U|1秒下单笔/收益U|K线5秒可用笔/收益U|主组去最佳单U|',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for rule in RULES:
            for cutoff in CUTOFFS:
                for sizing in SIZINGS:
                    parts = [pick(source, rule, sizing, cutoff, split=sp) for sp in ('train', 'validation', 'test')]
                    cells = '|'.join(f'{r["n"]}/{r["netPnl"]:+.3f}' for r in parts)
                    slow = pick(source, rule, sizing, cutoff, profile='delay1000')
                    lag = pick(source, rule, sizing, cutoff, profile='candleLag5')
                    lines.append(f'|{rule}/{cutoff}/{sizing}|{cells}|{slow["n"]}/{slow["netPnl"]:+.3f}|'
                                 f'{lag["n"]}/{lag["netPnl"]:+.3f}|{pick(source, rule, sizing, cutoff)["netWithoutBestTrade"]:+.3f}|')
        lines.append('')
    lines += ['## 全段主组及1秒下单：失败/资金停止链', '',
              '|来源/场景/规则/禁入秒|链号/原因|亏损笔数|首笔执行|末笔执行|缺口数|链损益U|末笔后余额U|延长同链下一档U|',
              '|---|---|---:|---|---|---:|---:|---:|---:|']
    for e in manifest['failureExamples']:
        lines.append(f'|{e["source"]}/{e["profile"]}/{e["rule"]}/{e["cutoffSeconds"]}|'
                     f'{e["episodeId"]}/{e["status"]}|{e["losses"]}|{date(e["firstExecutionUs"])}|'
                     f'{date(e["lastExecutionUs"])}|{e["targetGaps"]}|{e["pnl"]:+.3f}|'
                     f'{e["lastCash"]:.3f}|{e["nextBudget"]:.0f}|')
    if not manifest['failureExamples']:
        lines.append('|本轮这些全段场景未出现|—|—|—|—|—|—|—|—|')
    lines += ['', '## 审计与复现', '',
              f'- {manifest["checks"]["accountLedgersChecked"]}账户、'
              f'{manifest["checks"]["fillsCheckedAcrossIndependentScenarios"]}条跨场景记录、'
              f'{manifest["episodeChecks"]}资金链审计通过；截止时序、原市场时间、释放时间、预算及损益校验通过。',
              f'- 零禁入控制{manifest["legacyAccountChecks"]}组复现T082；其中固定1U本金从100改成2047U，'
              '旧组均未资金停止，除初始本金与对应余额平移外，其余汇总、逐笔、逐机会及逐资金链一致；11档2047U组全字段一致。',
              '- 每市场盘口SHA匹配T078，原始文件指纹匹配T065；扫描前后源码/计划/输入SHA一致。'
              '历史K线没有真实逐根接收时刻，快照模拟不含全部队列竞争、真实回执、赎回成本及网络故障。',
              '- 同一行情重复场景不是独立样本；全段正收益不能代替分段和新数据验证；去最佳单仅作集中度诊断，不是删单重跑资金路径。',
              '- 运行`.venv/bin/python scripts/analysis/analyze_follow_entry_deadline.py`生成新时间戳目录。没有改现有策略或执行实盘。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = ROOT/'outputs/research_tests/t083_follow_entry_deadline_20261130'/created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    paths = [Path(__file__), PLAN, CASES, BOOK_CONTROL, FROZEN/'manifest.json', FROZEN/'binance_official_1m.json.gz',
             FROZEN/'official_label_arrivals.json', ROOT/'tests/test_entry_deadline.py',
             *[PREVIOUS/p for p in ('manifest.json', 'statistics.json', 'ledgers.json.gz', 'opportunities.json.gz', 'episodes.json.gz')],
             *[ROOT/'scripts/analysis'/p for p in ('analyze_f1_martingale.py', 'analyze_round_cycles.py', 'analyze_long_streak_follow_martingale.py')],
             *[ROOT/'src/arb_research'/p for p in ('evaluation/entry_deadline.py', 'evaluation/exact_streak_follow.py',
                 'evaluation/streak_follow.py', 'evaluation/opportunity_martingale.py', 'evaluation/round_cycles.py',
                 'evaluation/direction_reversion.py', 'evaluation/cycle_extensions.py', 'execution/budget.py',
                 'data_access/alignment.py', 'features/candles.py')]]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    cases = load(CASES)
    case_map = {c['marketId']: c for c in cases}
    positions = {c['startUs']: i for i, c in enumerate(cases)}
    segments = contiguous_segments(cases)
    bars, candle_audit = aggregate_bars(load(FROZEN/'binance_official_1m.json.gz')['bars'], 5)
    bar_map = {b['open_us']: b for b in bars}
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    assert [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')] == load(FROZEN/'manifest.json')['sourceFiles']
    arrivals = load(FROZEN/'official_label_arrivals.json')['markets']
    official = {}
    for m in con.execute("SELECT market_id,start_us,end_us,winner FROM markets WHERE winner IN ('UP','DOWN') ORDER BY start_us"):
        a = arrivals.get(m['market_id'])
        if a:
            assert a['winner'] == m['winner'] and a['availableUs'] >= m['end_us']
        assert m['start_us'] not in official
        official[m['start_us']] = {'winner': m['winner'], 'availableUs': a['availableUs'] if a else None}
    accounts = {(source, profile, rule, sizing, CAPITAL, cutoff, split): OpportunityMartingaleAccount(sizing, CAPITAL, delay)
                for source in ('binance_closed', 'official') for profile, (delay, lag) in PROFILES.items()
                for rule in RULES for sizing in SIZINGS for cutoff in CUTOFFS for split in ('all', 'train', 'validation', 'test')}
    previous_books = load(BOOK_CONTROL)['bookRowsSha256ByMarket']
    book_hashes, signal_sides = {}, {}
    for i, case in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (case['marketId'],))]
        h = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        assert h == previous_books[case['marketId']], 'book tape changed'
        book_hashes[case['marketId']] = h
        tapes = {cutoff: EntryDeadlineBookTape(rows, cutoff) for cutoff in CUTOFFS}
        signals = {(source, lag, rule): exact_streak_follow_trigger(case, rule, source, bar_map, official, lag)
                   for source in ('binance_closed', 'official') for lag in (1, 5) for rule in RULES}
        for (source, lag, rule), signal in signals.items():
            if signal:
                assert signal['side'] == signal['referenceSide']
                signal_sides[source, lag, rule, case['marketId']] = signal['side']
        for (source, profile, rule, sizing, capital, cutoff, split), account in accounts.items():
            if split == 'all' or split == case['split']:
                account.process(case, signals[source, PROFILES[profile][1], rule], tapes[cutoff])
        if (i+1)%500 == 0 or i+1 == len(cases):
            print(f'markets {i+1}/{len(cases)}; ledger rows {sum(len(a.ledger) for a in accounts.values())}', flush=True)
    con.close()
    old_stats = {'|'.join(str(r[k]) for k in ('source', 'profile', 'rule', 'sizing', 'capital', 'split')): r
                 for r in load(PREVIOUS/'statistics.json')}
    old_ledgers = load(PREVIOUS/'ledgers.json.gz')
    old_opportunities = load(PREVIOUS/'opportunities.json.gz')
    old_episodes = load(PREVIOUS/'episodes.json.gz')
    results, ledgers, opportunities, episodes, examples, legacy_accounts = [], {}, {}, {}, [], 0
    for key, account in accounts.items():
        source, profile, rule, sizing, capital, cutoff, split = key
        r = account.finish()
        r.update(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital, split=split)
        r.update(loss_continuity(account.ledger, segments))
        encoded = '|'.join(map(str, key))
        for t in account.ledger:
            assert t['side'] == signal_sides[source, PROFILES[profile][1], rule, t['marketId']]
            real = case_map[t['marketId']]
            assert t['endUs'] == real['endUs']
            assert t['decisionUs'] < t['executionUs'] < real['endUs']-cutoff*1_000_000
            assert t['releaseUs'] == max(real['endUs']+60_000_000, real['labelAvailableUs'])
            assert t['round'] == 1
        if cutoff == 0:
            old_capital = 100. if sizing == 'fixed' else capital
            old_key = '|'.join(map(str, (source, profile, rule, sizing, old_capital, split)))
            normalized = dict(r, capital=old_capital, startingCapital=old_capital,
                              endingCapital=old_capital+r['netPnl'])
            assert normalized == old_stats[old_key], ('old summary mismatch', encoded)
            old_ts = old_ledgers[old_key]
            assert len(account.ledger) == len(old_ts)
            for t, old in zip(account.ledger, old_ts):
                assert {k: v for k, v in t.items() if k != 'cashAfterSettlement'} == {k: v for k, v in old.items() if k != 'cashAfterSettlement'}
                assert abs(t['cashAfterSettlement']-old['cashAfterSettlement']-(capital-old_capital)) < 1e-8
            assert account.cycles == old_opportunities[old_key]
            assert account.episodes == old_episodes[old_key]
            legacy_accounts += 1
        r['cutoffSeconds'] = cutoff
        if sizing == 'martin11' and split == 'all' and profile in ('main', 'delay1000'):
            for e in account.episodes:
                if e['status'] not in ('eleven_losses', 'bankroll_stop'):
                    continue
                ts = [t for t in account.ledger if t['episodeId'] == e['episodeId']]
                between = cases[positions[ts[0]['startUs']]:positions[ts[-1]['startUs']]+1]
                gaps = sum(a['endUs'] != b['startUs'] for a, b in zip(between, between[1:]))
                assert len({segments[t['startUs']] for t in ts}) == 1 and gaps == 0
                examples.append(dict(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital,
                                     cutoffSeconds=cutoff, **e, firstExecutionUs=ts[0]['executionUs'],
                                     lastExecutionUs=ts[-1]['executionUs'], targetMarketsBetween=len(between),
                                     targetGaps=gaps, nextBudget=2**e['losses'], lastCash=ts[-1]['cashAfterSettlement'], tradesDetail=ts))
        results.append(r)
        ledgers[encoded], opportunities[encoded], episodes[encoded] = account.ledger, account.cycles, account.episodes
    checks = audit_accounts(accounts)
    episode_checks = audit_episodes(accounts)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed during scan: {p}'
    manifest = dict(id='T083', version='follow-real-settlement-entry-deadlines-v1', createdAt=created.isoformat(), inputs=hashes,
                    bookRowsSha256ByMarket=book_hashes, profiles=PROFILES, rules=RULES, sizings=SIZINGS, capital=CAPITAL,
                    cutoffSeconds=CUTOFFS, checks=checks, episodeChecks=episode_checks, legacyAccountChecks=legacy_accounts,
                    candleAudit=candle_audit, targetMarkets=len(cases), continuousTargetSegments=len(set(segments.values())),
                    failureExamples=[{k: v for k, v in e.items() if k != 'tradesDetail'} for e in examples],
                    liveStrategiesChanged=False, newOutOfSampleData=False, reportTimeZone='Asia/Shanghai', clientTimeZone='Asia/Jakarta')
    for filename, data in [('manifest.json', manifest), ('statistics.json', results), ('ledgers.json.gz', ledgers),
                           ('opportunities.json.gz', opportunities), ('episodes.json.gz', episodes), ('failure_examples.json', examples)]:
        dump(out/filename, data)
    dump(out/'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py', '.md')})
    (out/'五六连跟随禁止尾盘入场验证.md').write_text(render(results, manifest), encoding='utf-8')
    print(json.dumps({'out': str(out), 'checks': checks, 'legacyAccounts': legacy_accounts, 'episodesChecked': episode_checks}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
