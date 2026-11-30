#!/usr/bin/env python3
"""T080: finite martingale across distinct F1 opportunities, read-only replay."""
from datetime import datetime, timezone, timedelta
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from arb_research.evaluation.round_cycles import BookTape, trigger
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from arb_research.evaluation.cycle_extensions import contiguous_segments, loss_continuity
from arb_research.features.candles import aggregate_bars
from analyze_round_cycles import audit_accounts

PREVIOUS = ROOT/'outputs/research_tests/t078_round_cycles_20261126/20261126T145452306721Z'
CASES = ROOT/'outputs/research_tests/t077_previous_round_20261125/20261125T145249571983Z/cases.json.gz'
FROZEN = ROOT/'outputs/research_tests/t065_martingale_candidates_20261118'
PLAN = ROOT/'docs/首次换向单次跟随有限倍投验证计划_T080.md'
PROFILES = {'main': (300, 1), 'delay1000': (1000, 1), 'candleLag5': (300, 5)}
ACCOUNTS = [('fixed', 100.), ('martin11', 2047.), ('martin11', 100.)]
TZ = timezone(timedelta(hours=8))


def load(path):
    with gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz' else path.open(encoding='utf-8') as f:
        return json.load(f)


def dump(path, data):
    with gzip.open(path, 'wt', encoding='utf-8') if path.suffix == '.gz' else path.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, allow_nan=False, indent=None if path.suffix == '.gz' else 2)
        f.write('\n')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def date(us):
    return datetime.fromtimestamp(us/1e6, TZ).strftime('%Y-%m-%d %H:%M:%S')


def audit_episodes(accounts):
    checked = 0
    for account in accounts.values():
        for episode in account.episodes:
            trades = [t for t in account.ledger if t['episodeId'] == episode['episodeId']]
            assert episode['trades'] == len(trades) and trades
            assert episode['endedUs'] >= max(episode['startedUs'], trades[-1]['releaseUs'])
            assert abs(episode['pnl']-sum(t['pnl'] for t in trades)) < 1e-8
            assert episode['losses'] == sum(not t['won'] for t in trades)
            assert [t['episodeStep'] for t in trades] == list(range(1, len(trades)+1))
            if account.stake_sizing == 'martin11':
                assert len(trades) <= 11
                assert [t['budget'] for t in trades] == [float(2**i) for i in range(len(trades))]
            else:
                assert all(t['budget'] == 1 for t in trades)
            assert not any(t['won'] for t in trades[:-1])
            if episode['status'] == 'first_win':
                assert trades[-1]['won']
            elif episode['status'] == 'eleven_losses':
                assert len(trades) == 11 and not trades[-1]['won']
            checked += 1
    return checked


def render(results, manifest):
    def pick(source, sizing, capital, profile='main', split='all'):
        return next(r for r in results if (r['source'], r['sizing'], r['capital'], r['profile'], r['split'])
                    == (source, sizing, capital, profile, split))
    lines = ['# T080：首次换向只跟一次的有限倍投回测', '',
             f'生成时刻（UTC）：{manifest["createdAt"]}。客户端Asia/Jakarta，以下历史时刻均为北京时间。', '',
             f'[扫描前计划](../../../../docs/{PLAN.name})。本地历史为2026-08-21至10-03、20个有记录日期，'
             f'3752个官方结算市场、3510相邻目标、{manifest["continuousTargetSegments"]}个连续区间；没有11月远端新增行情。', '',
             '## 规则与执行', '',
             '- F1信号不变：上局与上上局方向不同，本局只跟上局一次；两局同向则无新信号。币安已收盘5分钟方向与实际收到的Poly官方方向分列；所有最终胜负均是Poly官方结果。',
             '- 倍投跨不同新机会：输后下一个合格新信号投2倍，可改变方向；赢后回1U。未成交不升档或重置，忙时信号丢弃不排队，中间没有新信号不追单。',
             '- 最多11档1、2…1024U；11次全亏记该链失败，回1U等新机会；余额不足下一档停止。UP/DOWN共享本金，不能把两方向独立盈利相加。',
             '- 各价位严格低于0.50，全时间每秒观察，盘口源/接收年龄均≤2秒；主组下单300ms、币安公布1秒后可用，另测1000ms下单和币安5秒可用。全额预算逐档重验深度，提交失败本局不重试。',
             '- 费用沿用冻结每份0.07*p*(1-p)，0.01份向下取整。不是当前实盘费率/最小订单承诺。持有到官方结算，最多一笔待结算，收到结果且市场结束至少60秒后资金可用。',
             '- 数据缺口中断资金链、保留已亏金额；末尾未完成链单列不删损失。逐机会账本和跨机会资金链分开，最长连续区间连亏在缺失目标市场处重置。分时间账户独立重置，旧分段不称新样本外。', '']
    for source, title in [('binance_closed', '币安方向'), ('official', '已收到的官方结果方向')]:
        lines += [f'## {title}主组', '',
                  '|金额方式/本金U|胜/笔|胜率|净收益U|最终余额U|连续记录最长连亏|最大预算U|最大回撤U|11档失败链|资金停止|缺口影响链|末尾未完成链|',
                  '|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|']
        for sizing, capital in ACCOUNTS:
            r = pick(source, sizing, capital)
            rate = '—' if r['winRate'] is None else f'{r["winRate"]:.1%}'
            lines.append(f'|{sizing}/{capital:.0f}|{r["wins"]}/{r["n"]}|{rate}|{r["netPnl"]:+.3f}|'
                         f'{r["endingCapital"]:.3f}|{r["maxConsecutiveLossesWithinSegment"]}|{r["maxBudget"]:.0f}|'
                         f'{r["maxDrawdown"]:.3f}|{r["elevenLossEpisodes"]}|{r["stopped"]}|'
                         f'{r["gapAbandonedEpisodes"]}|{r["unfinishedEpisodes"]}|')
        lines += ['', '### 分时间与执行压力', '',
                  '|金额方式/本金U|前段笔/收益U|验证段笔/收益U|后段笔/收益U|1秒下单笔/收益U/11档失败链|币安5秒可用笔/收益U|主组去最佳单U|',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for sizing, capital in ACCOUNTS:
            parts = [pick(source, sizing, capital, split=sp) for sp in ('train', 'validation', 'test')]
            slow, lag = [pick(source, sizing, capital, profile=pf) for pf in ('delay1000', 'candleLag5')]
            cells = '|'.join(f'{r["n"]}/{r["netPnl"]:+.3f}' for r in parts)
            lines.append(f'|{sizing}/{capital:.0f}|{cells}|{slow["n"]}/{slow["netPnl"]:+.3f}/{slow["elevenLossEpisodes"]}|'
                         f'{lag["n"]}/{lag["netPnl"]:+.3f}|{pick(source, sizing, capital)["netWithoutBestTrade"]:+.3f}|')
        lines += ['', '### 完成首胜的整链与方向归因', '',
                  '|金额方式/本金U|资金链开始|首胜结束链|首胜但整链亏|UP胜/笔/收益U|DOWN胜/笔/收益U|',
                  '|---|---:|---:|---:|---:|---:|']
        for sizing, capital in ACCOUNTS:
            r = pick(source, sizing, capital)
            cells = '|'.join(f'{r["bySide"][side]["wins"]}/{r["bySide"][side]["n"]}/{r["bySide"][side]["netPnl"]:+.3f}' for side in ('UP', 'DOWN'))
            lines.append(f'|{sizing}/{capital:.0f}|{r["episodesStarted"]}|{r["firstWinEpisodes"]}|'
                         f'{r["negativeWinningEpisodes"]}|{cells}|')
        lines.append('')
    lines += ['## 全段主组及1秒下单的失败/资金停止链', '',
              '|方向来源/场景/本金|链号/终止原因|已亏笔数|首笔执行|末笔执行|连续区间数|链损益U|最后余额U|继续同链下一档U|',
              '|---|---|---:|---|---|---:|---:|---:|---:|']
    for e in manifest['failureExamples']:
        lines.append(f'|{e["source"]}/{e["profile"]}/{e["capital"]:.0f}|{e["episodeId"]}/{e["status"]}|'
                     f'{e["losses"]}|{date(e["firstExecutionUs"])}|{date(e["lastExecutionUs"])}|'
                     f'{e["segments"]}|{e["pnl"]:+.3f}|{e["lastCash"]:.3f}|{e["nextBudget"]:.0f}|')
    lines += ['', '完整失败链含逐笔订单、金额和实际模拟成交价格，见failure_examples.json。连续区间数为1表示没有跨缺失目标市场，'
              '不表示每个市场都入场或每毫秒都有盘口。11档失败后原规则重置，表中下一档为假如延长同一链的需求。', '',
              '## 审计、局限与复现', '',
              f'- {manifest["checks"]["accountLedgersChecked"]}组账户、'
              f'{manifest["checks"]["fillsCheckedAcrossIndependentScenarios"]}条跨场景记录，时序/新鲜度/预算/机会方向/轮次违规0；'
              f'另审计{manifest["episodeChecks"]}条资金链，档位/实际损益/首胜及11档终止一致。',
              f'- 新引擎固定1U控制{manifest["legacyAccountChecks"]}组，与T078旧F1逐笔、逐机会和原汇总完整复现；'
              '新增episode字段仅作资金链归档，不改旧机会逻辑。',
              '- 相同历史重复场景不是独立样本，固定与倍投预算会影响成交机会；不得用固定1U的12连亏直接推定加倍账本也相同。',
              '- 数据缺口重置链不能代表实盘在缺口期间的表现；不能把缺口链当成已回本。补拉K线没有真实接收时刻，快照成交不含全部排队竞争、真实回执、链上赎回成本与网络故障。',
              '- 本轮不改变现有候选、不开启服务、不下真实订单；旧T078/T079代码与输出均保留。',
              '- 在arbitrage-research运行`.venv/bin/python scripts/analysis/analyze_f1_martingale.py`复现。每次新建时间戳目录，输入与源码指纹、逐笔/逐机会/逐资金链及压力结果均独立保存。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = ROOT/'outputs/research_tests/t080_f1_martingale_20261128'/created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    paths = [Path(__file__), PLAN, CASES, PREVIOUS/'manifest.json', PREVIOUS/'statistics.json',
             PREVIOUS/'ledgers.json.gz', PREVIOUS/'cycles.json.gz', FROZEN/'manifest.json',
             FROZEN/'binance_official_1m.json.gz', ROOT/'scripts/analysis/analyze_round_cycles.py',
             *[ROOT/'src/arb_research'/p for p in ('evaluation/opportunity_martingale.py', 'evaluation/round_cycles.py',
                'evaluation/cycle_extensions.py', 'execution/budget.py', 'data_access/alignment.py', 'features/candles.py')]]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    cases = load(CASES); segments = contiguous_segments(cases)
    bars, candle_audit = aggregate_bars(load(FROZEN/'binance_official_1m.json.gz')['bars'], 5)
    bar_map = {b['open_us']: b for b in bars}
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    sources = [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')]
    assert sources == load(FROZEN/'manifest.json')['sourceFiles'], 'historical sources changed'
    accounts = {(source, profile, 'F1', sizing, capital, split): OpportunityMartingaleAccount(sizing, capital, delay)
                for source in ('binance_closed', 'official') for profile, (delay, lag) in PROFILES.items()
                for sizing, capital in ACCOUNTS for split in ('all', 'train', 'validation', 'test')}
    previous_manifest = load(PREVIOUS/'manifest.json')
    book_hashes = {}
    for i, case in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (case['marketId'],))]
        h = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        assert h == previous_manifest['bookRowsSha256ByMarket'][case['marketId']], 'book tape changed'
        book_hashes[case['marketId']] = h
        tape = BookTape(rows)
        signals = {(source, lag): trigger(case, 'F1', source, bar_map, lag)
                   for source in ('binance_closed', 'official') for lag in (1, 5)}
        for (source, profile, rule, sizing, capital, split), account in accounts.items():
            if split == 'all' or split == case['split']:
                account.process(case, signals[source, PROFILES[profile][1]], tape)
        if (i+1)%500 == 0 or i+1 == len(cases):
            print(f'markets {i+1}/{len(cases)}; ledger rows {sum(len(a.ledger) for a in accounts.values())}', flush=True)
    con.close()
    old_stats = {tuple(r[k] for k in ('source','profile','rule','sizing','capital','split')): r for r in load(PREVIOUS/'statistics.json')}
    old_ledgers, old_cycles = load(PREVIOUS/'ledgers.json.gz'), load(PREVIOUS/'cycles.json.gz')
    results, ledgers, cycles, episodes, examples, legacy_accounts = [], {}, {}, {}, [], 0
    for key, account in accounts.items():
        source, profile, rule, sizing, capital, split = key
        r = account.finish()
        r.update(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital, split=split)
        encoded = '|'.join(map(str, key))
        if sizing == 'fixed':
            assert {k: r[k] for k in old_stats[key]} == old_stats[key], ('old summary mismatch', encoded)
            assert [{k: t[k] for k in old} for t, old in zip(account.ledger, old_ledgers[encoded])] == old_ledgers[encoded], ('old ledger mismatch', encoded)
            assert account.cycles == old_cycles[encoded], ('old opportunities mismatch', encoded)
            legacy_accounts += 1
        r.update(loss_continuity(account.ledger, segments))
        if sizing == 'martin11' and split == 'all' and profile in ('main', 'delay1000'):
            for e in account.episodes:
                if e['status'] not in ('eleven_losses', 'bankroll_stop'):
                    continue
                ts = [t for t in account.ledger if t['episodeId'] == e['episodeId']]
                segs = {segments[t['startUs']] for t in ts}
                assert len(segs) == 1, 'failure chain crossed gap'
                examples.append(dict(source=source, profile=profile, sizing=sizing, capital=capital,
                                     **e, firstExecutionUs=ts[0]['executionUs'], lastExecutionUs=ts[-1]['executionUs'],
                                     segments=len(segs), nextBudget=2**e['losses'], lastCash=ts[-1]['cashAfterSettlement'],
                                     tradesDetail=ts))
        results.append(r); ledgers[encoded] = account.ledger; cycles[encoded] = account.cycles
        episodes[encoded] = account.episodes
    checks = audit_accounts(accounts)
    episode_checks = audit_episodes(accounts)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed during scan: {p}'
    manifest = dict(id='T080', version='f1-finite-opportunity-stakes-v1', createdAt=created.isoformat(), inputs=hashes,
                    bookRowsSha256ByMarket=book_hashes, profiles=PROFILES, accounts=ACCOUNTS, checks=checks,
                    candleAudit=candle_audit, targetMarkets=len(cases), continuousTargetSegments=len(set(segments.values())),
                    legacyAccountChecks=legacy_accounts, episodeChecks=episode_checks,
                    failureExamples=[{k: v for k, v in e.items() if k != 'tradesDetail'} for e in examples],
                    liveStrategiesChanged=False, newOutOfSampleData=False,
                    reportTimeZone='Asia/Shanghai', clientTimeZone='Asia/Jakarta')
    dump(out/'manifest.json', manifest); dump(out/'statistics.json', results)
    dump(out/'ledgers.json.gz', ledgers); dump(out/'opportunities.json.gz', cycles)
    dump(out/'episodes.json.gz', episodes); dump(out/'failure_examples.json', examples)
    dump(out/'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py', '.md')})
    (out/'首次换向单次跟随有限倍投验证.md').write_text(render(results, manifest), encoding='utf-8')
    print(json.dumps({'out': str(out), 'checks': checks, 'legacyAccounts': legacy_accounts, 'episodesChecked': episode_checks}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
