#!/usr/bin/env python3
"""T086: exact same-direction threshold, fixed-side follow for 1..5 markets."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import sys
import json

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.bounded_follow import BoundedFollowAccount
from arb_research.evaluation.entry_deadline import EntryDeadlineBookTape
from arb_research.evaluation.exact_streak_follow import exact_streak_follow_trigger
from arb_research.evaluation.cycle_extensions import contiguous_segments, loss_continuity
from arb_research.evaluation.round_accounting import chain_rounds
from arb_research.features.candles import aggregate_bars
from analyze_round_cycles import audit_accounts
from analyze_f1_martingale import audit_episodes, load, dump, digest, date
from analyze_long_streak_follow_martingale import BOOK_CONTROL, CASES, FROZEN, PROFILES

PLAN = ROOT / 'docs/同向阈值后固定方向最多跟随一至五局验证计划_T086.md'
BASE = ROOT / 'outputs/research_tests'
OLD = BASE / 't082_long_streak_follow_martingale_20261130/20261130T072809854101Z'
DEADLINE = BASE / 't083_follow_entry_deadline_20261130/20261130T075307742253Z'
PATTERNS = BASE / 't084_candle_pattern_cycles_20261130/20261130T081739192948Z'
CAPITAL = 2047.


def gap_explanation(cases):
    chains = load(PATTERNS / 'episodes.json.gz')['main|EG|martin11|60|all']
    gaps = [(a, b) for a, b in zip(cases, cases[1:]) if a['endUs'] != b['startUs']]
    interrupted = []
    for e in chains:
        if e['status'] != 'data_gap':
            continue
        boundaries = [dict(missingFromUs=a['endUs'], recordsResumeUs=b['startUs'],
                           seconds=(b['startUs'] - a['endUs']) / 1e6)
                      for a, b in gaps if e['startedUs'] <= a['endUs'] < b['startUs'] <= e['endedUs']]
        interrupted.append({**e, 'observedGaps': boundaries})
    interrupted.sort(key=lambda e: e['pnl'])
    completed = sum(e['pnl'] for e in chains if e['status'] == 'first_win')
    loss = sum(e['pnl'] for e in interrupted)
    assert len(interrupted) == 21 and abs(loss + 1090.9248455) < 1e-7
    return dict(source='T084/EG/martin11/cutoff60/main/all', completedPnl=completed,
                gapPnl=loss, netPnl=sum(e['pnl'] for e in chains), interrupted=interrupted)


def audit_windows(accounts, segments):
    checked = 0
    for a in accounts.values():
        by_window = defaultdict(list)
        for t in a.ledger:
            by_window[t['windowId']].append(t)
            assert 0 <= t['windowMarketOffset'] < a.horizon
            assert t['windowTargetStartUs'] <= t['decisionUs'] < t['executionUs'] < t['windowExpiresUs']
        for w in a.windows:
            ts = by_window[w['windowId']]
            assert len(ts) == w['trades'] <= a.horizon
            assert len({t['marketId'] for t in ts}) == len(ts)
            assert all(t['side'] == w['side'] for t in ts)
            assert abs(sum(t['pnl'] for t in ts) - w['pnl']) < 1e-7
            assert not any(t['won'] for t in ts[:-1])
            if ts:
                assert len({segments[t['startUs']] for t in ts}) == 1
            if w['status'] == 'first_win':
                assert ts[-1]['won']
            checked += 1
        for e in a.episodes:
            ts = [t for t in a.ledger if t['episodeId'] == e['episodeId']]
            assert len({segments[t['startUs']] for t in ts}) == 1
    return checked


def render(results, manifest, gap):
    def pick(n, h, sizing='martin11', profile='main', split='all', cutoff=60):
        return next(r for r in results if (r['threshold'], r['horizon'], r['sizing'], r['profile'], r['split'], r['cutoffSeconds'])
                    == (n, h, sizing, profile, split, cutoff))
    lines = ['# T086：连续同向触发后，固定方向最多跟随一至五局', '',
             f'生成UTC：{manifest["createdAt"]}。历史时间均为北京时间。', '',
             f'[扫描前计划](../../../../docs/{PLAN.name})。本地仍为2026-08-21至10-03、3752个官方结算市场、'
             f'{manifest["targetMarkets"]}个相邻目标、{manifest["continuousTargetSegments"]}个连续区间；有缺口，非新样本外。', '',
             '## 吞没策略的缺口损益是什么意思', '',
             '缺口没有额外扣钱或强平。旧版回测在缺少目标局记录时终止尚未赢的资金链，保留此前已经发生的损益；下一段从1U开始。'
             '缺口终止是回测规则，不等于11档失败，也不证明若继续加仓最终会赢或会输。', '',
             f'T084吞没禁末60秒版：136条赢后归1U的完成链净{gap["completedPnl"]:+.2f}U，'
             f'21条缺口中断链净{gap["gapPnl"]:+.2f}U，账户合计{gap["netPnl"]:+.2f}U。没有结尾未完成链。', '',
             '| 原资金链 | 缺口前连亏 | 已结算损益U | 缺失起点 | 记录恢复 |', '|---|---:|---:|---|---|']
    for e in gap['interrupted'][:5]:
        g = e['observedGaps'][-1]
        lines.append(f'| {e["episodeId"]} | {e["losses"]} | {e["pnl"]:+.2f} | {date(g["missingFromUs"])} | {date(g["recordsResumeUs"])} |')
    lines += ['', '最大一条已经连续失败10次，名义下注1、2、4至512U，实际含费支出累计约1022.98U。'
              '随后07:30至07:45的15分钟目标记录缺失，旧引擎将它归为data_gap，未继续验证第11单。'
              '不能把这1022.98U删掉，也不能将未继续的资金链宣称已完成或已打穿。', '',
              '## 新规则', '',
              'N=1至6首次连续同向后，固定跟触发方向，最多跟H=1至5个紧接着的市场；赢一次即停，等新信号。N=1是首次换向。'
              '未成交/等待结算也消耗窗口时间；不是任意挑H次成交。窗口忙时的新信号丢弃，不排队、不切方向。', '',
              '窗口到期仍未赢：停止追这一方向，但资金链保留档位，下一次新机会继续加倍；只有赢后才回1U。'
              '固定1U和11档倍投各自为独立双向共享2047U账户，收益不能相加。11档全亏记失败并回1U，余额不足下一档停单。', '',
              '主组禁最后60秒，价格严格小于0.50、盘口年龄不超2秒、逐档足额深度、预算含冻结手续费，持有到Poly官方结算；'
              '主组订单300ms、币安5分钟收盘方向晚到1秒；另有1秒订单及K线5秒可用压力。后续窗口方向已知，无需等待新K线。'
              '最多一单待结算，官方标签可用且市场结束至少60秒才释放资金。没有修改实盘。', '',
              '## 主组：固定1U与11档倍投', '',
              '| 连续N局 | 最多跟H局 | 固定笔数 | 固定胜率 | 固定净收益U | 倍投笔数 | 倍投胜率 | 倍投净收益U |',
              '|---:|---:|---:|---:|---:|---:|---:|---:|']
    for n in range(1, 7):
        for h in range(1, 6):
            f, m = pick(n, h, 'fixed'), pick(n, h)
            lines.append(f'| {n} | {h} | {f["n"]} | {f["winRate"]:.2%} | {f["netPnl"]:+.2f} | '
                         f'{m["n"]} | {m["winRate"]:.2%} | {m["netPnl"]:+.2f} |')
    lines += ['', '## 倍投风险与完成轮核对', '',
              '| N/H | 连续片段最长连亏 | 最大单注U | 最大回撤U | 11档失败 | 资金停单 | 完成轮U | 缺口中断U | 结尾未完U |',
              '|---|---:|---:|---:|---:|---|---:|---:|---:|']
    for n in range(1, 7):
        for h in range(1, 6):
            r = pick(n, h)
            lines.append(f'| {n}/{h} | {r["maxConsecutiveLossesWithinSegment"]} | {r["maxBudget"]:.0f} | '
                         f'{r["maxDrawdown"]:.2f} | {r["failures"]} | {r["stopped"]} | '
                         f'{r["completedPnl"]:+.2f} | {r["gapPnl"]:+.2f} | {r["unfinishedPnl"]:+.2f} |')
    lines += ['', '缺口损失和尾部损失均保留在总收益；若存在11档失败/资金停单，其损益另见statistics.json。'
              '赢后归1U但整轮仍负的次数为negativeWinningRounds，不将归1U等同保证回本。', '',
              '## 延迟压力与独立起步时间分段', '',
              '| N/H | 1秒订单：净U/连亏/失败 | K线晚5秒：净U/连亏/失败 | 前段笔/净U | 中段笔/净U | 后段笔/净U | 去最大盈利单U |',
              '|---|---|---|---|---|---|---:|']
    for n in range(1, 7):
        for h in range(1, 6):
            parts = [pick(n, h, profile=p) for p in ('delay1000', 'candleLag5')]
            pressure = ' | '.join(f'{r["netPnl"]:+.2f}/{r["maxConsecutiveLossesWithinSegment"]}/{r["failures"]}' for r in parts)
            splits = ' | '.join(f'{r["n"]}/{r["netPnl"]:+.2f}' for r in [pick(n, h, split=s) for s in ('train', 'validation', 'test')])
            lines.append(f'| {n}/{h} | {pressure} | {splits} | {pick(n, h)["netWithoutBestTrade"]:+.2f} |')
    lines += ['', '去最佳单只表示利润集中度，不是删单后重跑资金链。已经反复查看的旧时间分段不构成新的样本外。', '',
              '## 核对', '',
              f'{manifest["checks"]["accountLedgersChecked"]}个参数账户、'
              f'{manifest["checks"]["fillsCheckedAcrossIndependentScenarios"]}条跨场景成交审计通过；'
              f'{manifest["episodeChecks"]}条资金链、{manifest["windowChecks"]}个跟随窗口核对通过。', '',
              f'H=1全时窗控制{manifest["legacyChecks"]}组完整复现T082归档摘要、逐笔、逐机会和资金链；'
              f'H=1禁末60秒另有{manifest["deadlineChecks"]}组摘要复现T083/T084。输入/源代码指纹前后保持一致。', '',
              '每市场盘口SHA对照T078，源文件清单对照T065，数据库只读。所有矩阵共用同一历史，并非独立试验样本。'
              '历史盘口模拟不能覆盖真实排队竞争、全部网络故障、实际赎回与实盘费用。', '',
              '运行：研究目录执行 `.venv/bin/python scripts/analysis/analyze_bounded_follow.py`。生成新时间戳目录，保留原报告。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = BASE / 't086_bounded_follow_20261130' / created.strftime('%Y%m%dT%H%M%S%fZ')
    paths = [Path(__file__).resolve(), PLAN, CASES, BOOK_CONTROL, FROZEN / 'manifest.json',
             FROZEN / 'binance_official_1m.json.gz',
             *[OLD / p for p in ('statistics.json', 'ledgers.json.gz', 'opportunities.json.gz', 'episodes.json.gz')],
             DEADLINE / 'statistics.json', PATTERNS / 'statistics.json', PATTERNS / 'episodes.json.gz',
             ROOT / 'tests/test_bounded_follow.py',
             *[ROOT / 'src/arb_research' / p for p in ('evaluation/bounded_follow.py', 'evaluation/round_cycles.py',
                 'evaluation/opportunity_martingale.py', 'evaluation/entry_deadline.py', 'evaluation/exact_streak_follow.py',
                 'evaluation/cycle_extensions.py', 'evaluation/round_accounting.py', 'execution/budget.py',
                 'data_access/alignment.py', 'features/candles.py')],
             *[ROOT / 'scripts/analysis' / p for p in ('analyze_round_cycles.py', 'analyze_f1_martingale.py',
                 'analyze_long_streak_follow_martingale.py')]]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    cases = load(CASES)
    case_map = {c['marketId']: c for c in cases}
    segments = contiguous_segments(cases)
    gap = gap_explanation(cases)
    bars, candle_audit = aggregate_bars(load(FROZEN / 'binance_official_1m.json.gz')['bars'], 5)
    bar_map = {b['open_us']: b for b in bars}
    con = sqlite3.connect((ROOT / 'data/derived/live_strategy_cache.sqlite3').as_uri() + '?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    assert [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')] == load(FROZEN / 'manifest.json')['sourceFiles']
    specs = [(n, h, cutoff) for n in range(1, 7) for h in range(1, 6) for cutoff in (60,)]
    specs += [(n, 1, 0) for n in range(1, 7)]
    accounts = {(n, h, cutoff, sizing, profile, split): BoundedFollowAccount(h, sizing, CAPITAL, delay)
                for n, h, cutoff in specs for sizing in ('fixed', 'martin11')
                for profile, (delay, lag) in PROFILES.items() for split in ('all', 'train', 'validation', 'test')}
    prior_books = load(BOOK_CONTROL)['bookRowsSha256ByMarket']
    book_hashes, signals_all = {}, {}
    for i, case in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (case['marketId'],))]
        book_hash = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        assert book_hash == prior_books[case['marketId']], 'frozen book changed'
        book_hashes[case['marketId']] = book_hash
        tapes = {c: EntryDeadlineBookTape(rows, c) for c in (0, 60)}
        signals = {(n, lag): exact_streak_follow_trigger(case, f'F{n}', 'binance_closed', bar_map, {}, lag)
                   for n in range(1, 7) for lag in (1, 5)}
        for (n, lag), s in signals.items():
            if s:
                signals_all[n, lag, case['marketId']] = s
        for (n, h, cutoff, sizing, profile, split), account in accounts.items():
            if split == 'all' or split == case['split']:
                account.process(case, signals[n, PROFILES[profile][1]], tapes[cutoff])
        if (i + 1) % 250 == 0 or i + 1 == len(cases):
            print(f'markets {i + 1}/{len(cases)}; ledger rows {sum(len(a.ledger) for a in accounts.values())}', flush=True)
    con.close()
    legacy_stats = {(r['rule'], r['sizing'], r['profile'], r['split']): r for r in load(OLD / 'statistics.json')
                    if r['source'] == 'binance_closed' and r['capital'] == (100. if r['sizing'] == 'fixed' else CAPITAL)}
    legacy = {name: load(OLD / f'{name}.json.gz') for name in ('ledgers', 'opportunities', 'episodes')}
    deadline_stats = [*load(DEADLINE / 'statistics.json'), *load(PATTERNS / 'statistics.json')]
    results, ledgers, opportunities, episodes, windows = [], {}, {}, {}, {}
    legacy_checks = deadline_checks = 0
    for key, a in accounts.items():
        n, h, cutoff, sizing, profile, split = key
        r = a.finish()
        r.update(loss_continuity(a.ledger, segments))
        if h == 1 and cutoff == 0:
            old = legacy_stats[f'F{n}', sizing, profile, split]
            assert not old['stopped'] or sizing == 'martin11', 'fixed legacy capital incomparable'
            normalized = dict(r, source='binance_closed', rule=f'F{n}', sizing=sizing, capital=old['capital'],
                              profile=profile, split=split, startingCapital=old['capital'], endingCapital=old['capital'] + r['netPnl'])
            assert {k: normalized[k] for k in old} == old, ('H1 summary regression', key)
            encoded_old = '|'.join(map(str, ('binance_closed', profile, f'F{n}', sizing, old['capital'], split)))
            ts = legacy['ledgers'][encoded_old]
            assert len(a.ledger) == len(ts)
            for t, old_t in zip(a.ledger, ts):
                assert {k: t[k] for k in old_t if k != 'cashAfterSettlement'} == {k: v for k, v in old_t.items() if k != 'cashAfterSettlement'}
                assert abs(t['cashAfterSettlement'] - old_t['cashAfterSettlement'] - (CAPITAL - old['capital'])) < 1e-7
            assert a.cycles == legacy['opportunities'][encoded_old]
            assert a.episodes == legacy['episodes'][encoded_old]
            legacy_checks += 1
        if h == 1 and cutoff == 60 and n in (1, 5, 6):
            old = next(r for r in deadline_stats if r['source'] == 'binance_closed' and r['rule'] == f'F{n}'
                       and r['profile'] == profile and r['sizing'] == sizing and r['split'] == split and r['cutoffSeconds'] == 60)
            for name, value in old.items():
                if name in r:
                    assert r[name] == value, ('deadline regression', key, name)
            deadline_checks += 1
        r.update(threshold=n, horizon=h, cutoffSeconds=cutoff, sizing=sizing, profile=profile,
                 split=split, source='binance_closed', capital=CAPITAL)
        r.update(chain_rounds(r, a.episodes))
        for t in a.ledger:
            c = case_map[t['marketId']]
            assert t['executionUs'] < c['endUs'] - cutoff * 1_000_000
            sig = signals_all[n, PROFILES[profile][1], t['windowTriggerMarketId']]
            assert t['side'] == sig['side'] and t['cycleSignalReadyUs'] == sig['readyUs']
        encoded = '|'.join(map(str, key))
        results.append(r)
        ledgers[encoded], opportunities[encoded], episodes[encoded], windows[encoded] = a.ledger, a.cycles, a.episodes, a.windows
    del legacy
    checks = audit_accounts(accounts)
    episode_checks = audit_episodes(accounts)
    window_checks = audit_windows(accounts, segments)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed: {p}'
    manifest = dict(id='T086', createdAt=created.isoformat(), inputs=hashes, capital=CAPITAL,
                    profiles=PROFILES, thresholds=list(range(1, 7)), horizons=list(range(1, 6)),
                    mainCutoffSeconds=60, additionalH1ControlCutoffSeconds=0,
                    checks=checks, episodeChecks=episode_checks, windowChecks=window_checks,
                    legacyChecks=legacy_checks, deadlineChecks=deadline_checks, candleAudit=candle_audit,
                    targetMarkets=len(cases), continuousTargetSegments=len(set(segments.values())),
                    bookRowsSha256ByMarket=book_hashes, reportTimeZone='Asia/Shanghai',
                    liveStrategiesChanged=False, newOutOfSampleData=False)
    text = render(results, manifest, gap)
    out.mkdir(parents=True, exist_ok=False)
    for name, value in [('manifest.json', manifest), ('statistics.json', results),
                        ('gap_explanation.json', gap), ('ledgers.json.gz', ledgers),
                        ('opportunities.json.gz', opportunities), ('episodes.json.gz', episodes), ('windows.json.gz', windows)]:
        dump(out / name, value)
    dump(out / 'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8')
                                          for p in paths if p.suffix in ('.py', '.md')})
    (out / '固定方向跟随一至五局验证.md').write_text(text, encoding='utf-8')
    print(json.dumps(dict(out=str(out), **checks, legacyChecks=legacy_checks,
                          deadlineChecks=deadline_checks, episodeChecks=episode_checks, windowChecks=window_checks), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
