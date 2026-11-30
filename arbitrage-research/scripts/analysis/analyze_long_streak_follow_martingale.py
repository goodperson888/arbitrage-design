#!/usr/bin/env python3
"""T082: exact four/five/six-round follow, with complete T081 controls."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from arb_research.evaluation.round_cycles import BookTape
from arb_research.evaluation.streak_follow import streak_follow_trigger
from arb_research.evaluation.exact_streak_follow import exact_streak_follow_trigger
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from arb_research.evaluation.cycle_extensions import contiguous_segments, loss_continuity
from arb_research.features.candles import aggregate_bars
from analyze_round_cycles import audit_accounts
from analyze_f1_martingale import audit_episodes, load, dump, digest, date

PREVIOUS = ROOT/'outputs/research_tests/t081_streak_follow_martingale_20261130/20261130T071333144487Z'
BOOK_CONTROL = ROOT/'outputs/research_tests/t078_round_cycles_20261126/20261126T145452306721Z/manifest.json'
CASES = ROOT/'outputs/research_tests/t077_previous_round_20261125/20261125T145249571983Z/cases.json.gz'
FROZEN = ROOT/'outputs/research_tests/t065_martingale_candidates_20261118'
PLAN = ROOT/'docs/连续四五六局同向单次跟随倍投验证计划_T082.md'
PROFILES = {'main': (300, 1), 'delay1000': (1000, 1), 'candleLag5': (300, 5)}
ACCOUNTS = [('fixed', 100.), ('martin11', 2047.), ('martin11', 100.)]
RULES = ('F1', 'F2', 'F3', 'F4', 'F5', 'F6')


def render(results, manifest):
    def pick(source, rule, sizing, capital, profile='main', split='all'):
        key = (source, rule, sizing, capital, profile, split)
        return next(r for r in results if tuple(r[k] for k in
                    ('source', 'rule', 'sizing', 'capital', 'profile', 'split')) == key)
    lines = ['# T082：连续四/五/六局同向后，只跟一次的有限倍投', '',
             f'生成（UTC）：{manifest["createdAt"]}。历史时间均为北京时间。', '',
             f'[扫描前冻结计划](../../../../docs/{PLAN.name})。本地2026-08-21至10-03、20个观测日期，'
             f'3752个官方结算市场、3510个相邻目标、{manifest["continuousTargetSegments"]}个连续目标区间；没有11月远端新增数据。', '',
             '## 规则与执行', '',
             '- F4/F5/F6：首次连续同向达到四/五/六局，下一局只跟一次。继续同向不重复触发，必须有此前相反边界；逐根重建完整历史，不用旧5局封顶字段。F1/F2/F3完整复现T081为控制。',
             '- 例DOWN、UP、UP、UP、UP后F4在下一局买UP一次；五/六局版同理。各策略是独立账户，两个方向共用本金，策略利润不能相加。',
             '- 输后仅在下一个新触发加倍，方向可随新信号改变；赢后回1U。无信号、忙时忽略、未成交不升档，也不清空之前损失。每个触发只尝试该局，提交失败不补单。',
             '- 11档1、2…1024U；11次全亏记资金链失败，重置1U等新机会；余额不足下一档则账户停止。100/2047U初始本金，固定1U/100U控制。两个方向共享资金，最多一笔待结算。',
             '- 每档成交价严格0<p<0.50，每秒观察，决策/执行的盘口源与接收年龄均≤2秒；主组300ms下单、已收盘币安K线1秒可用；压力1000ms下单或K线5秒可用。每笔预算重验全额深度，费用每份0.07*p*(1-p)，0.01份向下取整，最多0.01U预算零头。此为冻结回测口径，不承诺当前实盘费率或最小订单。',
             '- 最终输赢用Poly官方结果；持有到结算，收到标签且结束至少60秒后资金释放。官方信号版本必须等全部所需标签到达，不拿事后结果提前下单。',
             '- 缺口终止资金链，已成交亏损保留；末尾未完成单列。连续记录最长连亏只在缺失目标市场处重置，跨午夜不重置。各时间分段单独启动账户，旧分段不是新增样本外。', '']
    for source, title in [('binance_closed', '币安已收盘5分钟方向'), ('official', '实际收到的官方结果方向')]:
        lines += [f'## {title}：主组', '',
                  '|信号/资金方式/本金U|胜/笔|胜率|净收益U|最终余额U|连续记录最长连亏|最大预算U|最大回撤U|11档失败链|资金停止|缺口影响链|末尾未完成链|',
                  '|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|']
        for rule in RULES:
            for sizing, capital in ACCOUNTS:
                r = pick(source, rule, sizing, capital)
                rate = '—' if r['winRate'] is None else f'{r["winRate"]:.1%}'
                lines.append(f'|{rule}/{sizing}/{capital:.0f}|{r["wins"]}/{r["n"]}|{rate}|'
                             f'{r["netPnl"]:+.3f}|{r["endingCapital"]:.3f}|{r["maxConsecutiveLossesWithinSegment"]}|'
                             f'{r["maxBudget"]:.0f}|{r["maxDrawdown"]:.3f}|{r["elevenLossEpisodes"]}|'
                             f'{r["stopped"]}|{r["gapAbandonedEpisodes"]}|{r["unfinishedEpisodes"]}|')
        lines += ['', '### 分时间与执行压力', '',
                  '|信号/资金/本金U|前段笔/收益U|验证段笔/收益U|后段笔/收益U|1秒下单笔/收益U/11档失败链|K线5秒可用笔/收益U|主组去最佳单U|',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for rule in RULES:
            for sizing, capital in ACCOUNTS:
                parts = [pick(source, rule, sizing, capital, split=s) for s in ('train', 'validation', 'test')]
                slow = pick(source, rule, sizing, capital, profile='delay1000')
                lag = pick(source, rule, sizing, capital, profile='candleLag5')
                cells = '|'.join(f'{r["n"]}/{r["netPnl"]:+.3f}' for r in parts)
                lines.append(f'|{rule}/{sizing}/{capital:.0f}|{cells}|{slow["n"]}/{slow["netPnl"]:+.3f}/'
                             f'{slow["elevenLossEpisodes"]}|{lag["n"]}/{lag["netPnl"]:+.3f}|'
                             f'{pick(source, rule, sizing, capital)["netWithoutBestTrade"]:+.3f}|')
        lines += ['', '### 首胜整链与方向归因', '',
                  '|信号/资金/本金U|开始链数|首胜结束链|首胜但整链亏|UP胜/笔/收益U|DOWN胜/笔/收益U|',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for rule in RULES:
            for sizing, capital in ACCOUNTS:
                r = pick(source, rule, sizing, capital)
                cells = '|'.join(f'{r["bySide"][side]["wins"]}/{r["bySide"][side]["n"]}/'
                                 f'{r["bySide"][side]["netPnl"]:+.3f}' for side in ('UP', 'DOWN'))
                lines.append(f'|{rule}/{sizing}/{capital:.0f}|{r["episodesStarted"]}|{r["firstWinEpisodes"]}|'
                             f'{r["negativeWinningEpisodes"]}|{cells}|')
        lines.append('')
    lines += ['## 主组及1秒下单：11档失败与资金停止链', '',
              '|来源/场景/信号/本金U|链号/终止原因|亏损笔|首笔执行|末笔执行|跨缺口数|链损益U|最后余额U|延长同链下一档U|',
              '|---|---|---:|---|---|---:|---:|---:|---:|']
    for e in manifest['failureExamples']:
        lines.append(f'|{e["source"]}/{e["profile"]}/{e["rule"]}/{e["capital"]:.0f}|{e["episodeId"]}/'
                     f'{e["status"]}|{e["losses"]}|{date(e["firstExecutionUs"])}|{date(e["lastExecutionUs"])}|'
                     f'{e["targetGaps"]}|{e["pnl"]:+.3f}|{e["lastCash"]:.3f}|{e["nextBudget"]:.0f}|')
    lines += ['', '跨缺口数0说明首末交易之间目标市场连续，并不表示每局有信号或每毫秒有盘口。'
              '11档失败后按规则重置，表中下一档是假如延长同链。逐笔模拟成交及连续性证据见failure_examples.json。', '',
              '## 审计与局限', '',
              f'- {manifest["checks"]["accountLedgersChecked"]}账户、'
              f'{manifest["checks"]["fillsCheckedAcrossIndependentScenarios"]}条跨场景记录，时序/盘口年龄/金额/单机会轮次违规0；'
              f'{manifest["episodeChecks"]}条资金链档位、损益及结束状态审计通过。重复历史的场景不是独立样本。',
              f'- F1/F2/F3控制{manifest["legacyAccountChecks"]}账户的汇总、逐笔、逐机会、逐资金链完全复现T081；'
              f'完整历史触发重建{manifest["legacyTriggerChecks"]}项与T081一致。'
              '资金引擎内部沿用F1单次尝试模式，外部规则字段/实际信号为F1至F6；每个新触发都只在目标局尝试一次。',
              '- 原始文件指纹匹配T065、每市场盘口SHA匹配T078，扫描前后代码与输入SHA一致。'
              'SQLite只读事务，输入与源代码快照保留。固定1U与倍投预算会改变成交机会。',
              '- K线补拉历史没有真实网络接收时刻，1/5秒是执行假设；快照成交不包含全部队列竞争、真实回执、赎回成本或网络故障。'
              '跨缺口重置不能代表缺口期间的实盘表现。',
              '- 不修改现有策略、不启动采集或实盘。运行`.venv/bin/python scripts/analysis/analyze_long_streak_follow_martingale.py`生成新的独立时间戳目录。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = ROOT/'outputs/research_tests/t082_long_streak_follow_martingale_20261130'/created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    paths = [Path(__file__), PLAN, CASES, BOOK_CONTROL, FROZEN/'manifest.json', FROZEN/'binance_official_1m.json.gz', FROZEN/'official_label_arrivals.json',
             *[PREVIOUS/p for p in ('manifest.json', 'statistics.json', 'ledgers.json.gz', 'opportunities.json.gz', 'episodes.json.gz')],
             *[ROOT/'scripts/analysis'/p for p in ('analyze_f1_martingale.py', 'analyze_round_cycles.py')],
             *[ROOT/'src/arb_research'/p for p in ('evaluation/streak_follow.py', 'evaluation/exact_streak_follow.py', 'evaluation/opportunity_martingale.py',
                 'evaluation/round_cycles.py', 'evaluation/direction_reversion.py', 'evaluation/cycle_extensions.py',
                 'execution/budget.py', 'data_access/alignment.py', 'features/candles.py')]]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    cases = load(CASES)
    segments = contiguous_segments(cases)
    bars, candle_audit = aggregate_bars(load(FROZEN/'binance_official_1m.json.gz')['bars'], 5)
    bar_map = {b['open_us']: b for b in bars}
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    sources = [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')]
    assert sources == load(FROZEN/'manifest.json')['sourceFiles'], 'historical sources changed'
    arrivals = load(FROZEN/'official_label_arrivals.json')['markets']
    official = {}
    for m in con.execute("SELECT market_id,start_us,end_us,winner FROM markets WHERE winner IN ('UP','DOWN') ORDER BY start_us"):
        a = arrivals.get(m['market_id'])
        if a:
            assert a['winner'] == m['winner'] and a['availableUs'] >= m['end_us']
        assert m['start_us'] not in official, 'duplicate official market start'
        official[m['start_us']] = {'winner': m['winner'], 'availableUs': a['availableUs'] if a else None}
    accounts = {(source, profile, rule, sizing, capital, split): OpportunityMartingaleAccount(sizing, capital, delay)
                for source in ('binance_closed', 'official') for profile, (delay, lag) in PROFILES.items()
                for rule in RULES for sizing, capital in ACCOUNTS for split in ('all', 'train', 'validation', 'test')}
    previous_books = load(BOOK_CONTROL)['bookRowsSha256ByMarket']
    book_hashes = {}
    signal_sides = {}
    trigger_checks = 0
    for i, case in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (case['marketId'],))]
        h = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        assert h == previous_books[case['marketId']], 'book tape changed'
        book_hashes[case['marketId']] = h
        tape = BookTape(rows)
        signals = {(source, lag, rule): exact_streak_follow_trigger(case, rule, source, bar_map, official, lag)
                   for source in ('binance_closed', 'official') for lag in (1, 5) for rule in RULES}
        for source in ('binance_closed', 'official'):
            for lag in (1, 5):
                for rule in ('F1', 'F2', 'F3'):
                    assert signals[source, lag, rule] == streak_follow_trigger(case, rule, source, bar_map, lag), (case['marketId'], source, rule)
                    trigger_checks += 1
        for (source, lag, rule), signal in signals.items():
            if signal:
                assert signal['side'] == signal['referenceSide']
                signal_sides[source, lag, rule, case['marketId']] = signal['side']
        for (source, profile, rule, sizing, capital, split), account in accounts.items():
            if split == 'all' or split == case['split']:
                account.process(case, signals[source, PROFILES[profile][1], rule], tape)
        if (i+1)%500 == 0 or i+1 == len(cases):
            print(f'markets {i+1}/{len(cases)}; ledger rows {sum(len(a.ledger) for a in accounts.values())}', flush=True)
    con.close()
    old_stats = {'|'.join(str(r[k]) for k in ('source', 'profile', 'rule', 'sizing', 'capital', 'split')): r
                 for r in load(PREVIOUS/'statistics.json')}
    old_ledgers = load(PREVIOUS/'ledgers.json.gz')
    old_opportunities = load(PREVIOUS/'opportunities.json.gz')
    old_episodes = load(PREVIOUS/'episodes.json.gz')
    results, ledgers, opportunities, episodes, examples, legacy_accounts = [], {}, {}, {}, [], 0
    case_positions = {c['startUs']: i for i, c in enumerate(cases)}
    for key, account in accounts.items():
        source, profile, rule, sizing, capital, split = key
        r = account.finish()
        r.update(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital, split=split)
        r.update(loss_continuity(account.ledger, segments))
        encoded = '|'.join(map(str, key))
        for trade in account.ledger:
            assert trade['side'] == signal_sides[source, PROFILES[profile][1], rule, trade['marketId']]
            assert trade['round'] == 1, 'single-entry opportunity repeated'
        if rule in ('F1', 'F2', 'F3'):
            assert r == old_stats[encoded], ('old summary mismatch', encoded)
            assert account.ledger == old_ledgers[encoded], ('old ledger mismatch', encoded)
            assert account.cycles == old_opportunities[encoded], ('old opportunities mismatch', encoded)
            assert account.episodes == old_episodes[encoded], ('old episodes mismatch', encoded)
            legacy_accounts += 1
        if sizing == 'martin11' and split == 'all' and profile in ('main', 'delay1000'):
            for e in account.episodes:
                if e['status'] not in ('eleven_losses', 'bankroll_stop'):
                    continue
                ts = [t for t in account.ledger if t['episodeId'] == e['episodeId']]
                segs = {segments[t['startUs']] for t in ts}
                assert len(segs) == 1, 'failure chain crossed gap'
                between = cases[case_positions[ts[0]['startUs']]:case_positions[ts[-1]['startUs']]+1]
                gaps = sum(a['endUs'] != b['startUs'] for a, b in zip(between, between[1:]))
                assert gaps == 0
                examples.append(dict(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital,
                                     **e, firstExecutionUs=ts[0]['executionUs'], lastExecutionUs=ts[-1]['executionUs'],
                                     segments=len(segs), targetMarketsBetween=len(between), targetGaps=gaps,
                                     nextBudget=2**e['losses'], lastCash=ts[-1]['cashAfterSettlement'], tradesDetail=ts))
        results.append(r)
        ledgers[encoded], opportunities[encoded], episodes[encoded] = account.ledger, account.cycles, account.episodes
    checks = audit_accounts(accounts)
    episode_checks = audit_episodes(accounts)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed during scan: {p}'
    manifest = dict(id='T082', version='long-exact-streak-single-follow-finite-stakes-v1', createdAt=created.isoformat(), inputs=hashes,
                    bookRowsSha256ByMarket=book_hashes, profiles=PROFILES, rules=RULES, accounts=ACCOUNTS, checks=checks,
                    candleAudit=candle_audit, targetMarkets=len(cases), continuousTargetSegments=len(set(segments.values())),
                    legacyAccountChecks=legacy_accounts, legacyTriggerChecks=trigger_checks, episodeChecks=episode_checks,
                    failureExamples=[{k: v for k, v in e.items() if k != 'tradesDetail'} for e in examples],
                    liveStrategiesChanged=False, newOutOfSampleData=False,
                    reportTimeZone='Asia/Shanghai', clientTimeZone='Asia/Jakarta')
    dump(out/'manifest.json', manifest)
    dump(out/'statistics.json', results)
    dump(out/'ledgers.json.gz', ledgers)
    dump(out/'opportunities.json.gz', opportunities)
    dump(out/'episodes.json.gz', episodes)
    dump(out/'failure_examples.json', examples)
    dump(out/'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py', '.md')})
    (out/'连续四五六局同向单次跟随有限倍投验证.md').write_text(render(results, manifest), encoding='utf-8')
    print(json.dumps({'out': str(out), 'checks': checks, 'legacyAccounts': legacy_accounts, 'triggerChecks': trigger_checks, 'episodesChecked': episode_checks}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
