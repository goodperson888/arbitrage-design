#!/usr/bin/env python3
"""T079: R4--R7 exact streak reversal and F1 continuity, read-only replay."""
from datetime import datetime, timezone, timedelta
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from arb_research.evaluation.round_cycles import BookTape, CycleAccount, trigger
from arb_research.evaluation.cycle_extensions import extended_trigger, contiguous_segments, loss_continuity
from arb_research.features.candles import aggregate_bars
from analyze_round_cycles import audit_accounts

PREVIOUS = ROOT/'outputs/research_tests/t078_round_cycles_20261126/20261126T145452306721Z'
CASES = ROOT/'outputs/research_tests/t077_previous_round_20261125/20261125T145249571983Z/cases.json.gz'
FROZEN = ROOT/'outputs/research_tests/t065_martingale_candidates_20261118'
PLAN = ROOT/'docs/连续4至7局反买与首次换向连续性验证计划_T079.md'
PROFILES = {'main': (300, 1), 'delay1000': (1000, 1), 'candleLag5': (300, 5)}
ACCOUNTS = [(f'R{k}', s, c) for k in range(2, 8) for s, c in
            (('fixed', 100.), ('martin11', 2047.), ('martin11', 100.))] + [('F1', 'fixed', 100.)]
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


def render(results, manifest):
    def pick(source, rule, sizing='fixed', capital=100., split='all', profile='main'):
        return next(r for r in results if (r['source'], r['rule'], r['sizing'], r['capital'], r['split'], r['profile'])
                    == (source, rule, sizing, capital, split, profile))
    lines = ['# T079：连续4至7局后反买与首次换向连续性', '',
             f'生成时间（UTC）：{manifest["createdAt"]}。扫描前规则见[冻结计划](../../../../docs/{PLAN.name})。', '',
             '本地历史为北京时间2026-08-21至10-03，共3752个官方结算市场、3510个相邻目标市场、20个有记录日期；'
             f'目标序列有{manifest["continuousTargetSegments"]}个连续区间，非整段无缺口，更没有11月远端新行情。所有历史时刻为北京时间。', '',
             '## 本轮口径', '',
             '- R2至R7：首次连续同向到对应局数后，在下一局开启固定反方向的一轮；首次Poly获胜停止。必须有相反边界，忙时新触发忽略。币安直接重建k+1根已收盘5分钟K线，不用旧5局封顶字段；官方标签版本另列、等所需标签都收到。',
             '- 低于0.50才买，逐档限价和深度；主组300ms下单、币安收盘1秒后可用；压力为1秒下单或K线5秒后可用。源和接收盘口年龄均≤2秒，每秒观察，首次提交失败本市场不重试。',
             '- 沿用冻结费用每份0.07*p*(1-p)、0.01份取整及全额预算。胜每份1、败0、持有至官方结算。费用不是当前实盘费率承诺。',
             '- 固定1U账户100U本金；反买另有1、2…1024U最多11档、2047U与100U本金。UP/DOWN共享本金，最多一笔待结算，官方结果收到且距结束至少60秒后释放资金。',
             '- F1首次换向仅下一局跟一次；本轮仍只测固定1U。不同机会会连续亏，但不把它擅自改成逐局追单或深度不同的倍投。',
             '- 缺口终止当前轮，已成交损失保留；资金不足下一档停止；数据截止未完成轮单列。连续区间最长连亏在每个缺口重置，原逐笔连亏仅作跨缺口对照。分段独立重置资金，不是新样本外。', '']
    for source, title in [('binance_closed', '币安方向主组'), ('official', '官方结果已收到后触发对照')]:
        lines += [f'## {title}', '',
                  '|规则/金额/本金|胜/成交|胜率|净收益U|连续区间最长连亏|跨缺口逐笔最长连亏|11档失败轮|末尾未完成轮|资金停止|最大预算U|最大回撤U|',
                  '|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|']
        for rule, sizing, capital in ACCOUNTS:
            r = pick(source, rule, sizing, capital)
            rate = '—' if r['winRate'] is None else f'{r["winRate"]:.1%}'
            lines.append(f'|{rule}/{sizing}/{capital:.0f}|{r["wins"]}/{r["n"]}|{rate}|{r["netPnl"]:+.3f}|'
                         f'{r["maxConsecutiveLossesWithinSegment"]}|{r["maxConsecutiveLosses"]}|{r["elevenLossCycles"]}|'
                         f'{r["unfinishedCycles"]}|{r["stopped"]}|{r["maxBudget"]:.0f}|{r["maxDrawdown"]:.3f}|')
        lines += ['', '### 新增规则时间分段及压力', '',
                  '|规则/金额/本金|前段笔/收益U|验证笔/收益U|后段笔/收益U|1秒下单笔/收益U/11档失败轮|K线5秒可用笔/收益U|去最佳单U|',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for rule, sizing, capital in ACCOUNTS:
            if rule not in ('R4', 'R5', 'R6', 'R7'):
                continue
            main = pick(source, rule, sizing, capital)
            parts = [pick(source, rule, sizing, capital, split=sp) for sp in ('train', 'validation', 'test')]
            slow = pick(source, rule, sizing, capital, profile='delay1000')
            lag = pick(source, rule, sizing, capital, profile='candleLag5')
            cells = '|'.join(f'{r["n"]}/{r["netPnl"]:+.3f}' for r in parts)
            lines.append(f'|{rule}/{sizing}/{capital:.0f}|{cells}|{slow["n"]}/{slow["netPnl"]:+.3f}/{slow["elevenLossCycles"]}|'
                         f'{lag["n"]}/{lag["netPnl"]:+.3f}|{main["netWithoutBestTrade"]:+.3f}|')
        lines.append('')
    lines += ['## F1首次换向只跟一次：连续亏损实证', '',
              '以下是主组不同入场机会的最长连亏，不是每个市场都开仓，更不是同一轮固定方向连续追。', '',
              '|方向来源|成交/胜|全段净收益U|连续记录最长连亏|首笔执行|末笔执行|期间相邻目标市场数|缺口数|',
              '|---|---:|---:|---:|---|---|---:|---:|']
    for source in ('binance_closed', 'official'):
        r = pick(source, 'F1'); run = r['longestContinuousLossRun']
        span = r['longestLossRunCoverage']
        lines.append(f'|{source}|{r["n"]}/{r["wins"]}|{r["netPnl"]:+.3f}|{len(run)}|'
                     f'{date(run[0]["executionUs"]) if run else "—"}|{date(run[-1]["executionUs"]) if run else "—"}|'
                     f'{span["targetMarkets"]}|{span["gaps"]}|')
    lines += ['', '### 币安F1最长连续区间亏损逐笔', '',
              '|账户第几笔|市场开场|执行时间|买入/官方结果|VWAP|本笔损益U|',
              '|---:|---|---|---|---:|---:|']
    for t in pick('binance_closed', 'F1')['longestContinuousLossRun']:
        lines.append(f'|{t["accountTradeIndex"]}|{date(t["startUs"])}|{date(t["executionUs"])}|'
                     f'{t["side"]}/{t["winner"]}|{t["vwap"]:.4f}|{t["pnl"]:+.4f}|')
    lines += ['', '## 完整11档失败与覆盖', '',
              '主组与1秒订单压力的11档失败轮逐轮列出；市场连续不代表每一毫秒都有盘口。', '',
              '|方向来源/场景/规则/本金|轮号|首笔执行|末笔执行|连续区间数|11笔轮损益U|',
              '|---|---:|---|---|---:|---:|']
    for e in manifest['elevenLossExamples']:
        lines.append(f'|{e["source"]}/{e["profile"]}/{e["rule"]}/{e["capital"]:.0f}|{e["cycleId"]}|'
                     f'{date(e["firstExecutionUs"])}|{date(e["lastExecutionUs"])}|{e["segments"]}|{e["pnl"]:+.3f}|')
    lines += ['', '## 限制、复现与审计', '',
              f'- {manifest["checks"]["accountLedgersChecked"]}组账户，'
              f'{manifest["checks"]["fillsCheckedAcrossIndependentScenarios"]}条跨场景交易；时序/新鲜度/预算/轮次违规0。'
              f'旧触发{manifest["legacyTriggerChecks"]}项及T078原{manifest["legacyAccountChecks"]}组账户逐笔/逐轮/原汇总复现一致。',
              '- 同一行情重复场景不是独立样本；必须看固定金额、分时间和延迟压力，不能只挑盈利倍投或只看已获胜轮。历史上没见11档失败不意味着未来不会发生。',
              '- 历史补拉币安K线无真实逐根接收时间；快照执行没有还原排队竞争、真实订单回执、链上赎回成本及全部网络故障。',
              '- 没有修改现有候选、启动服务或下真实订单。原T078源码、计划及输出未覆盖；新源代码、输入和盘口指纹及源码快照均保存在本目录。',
              '- 复现：在arbitrage-research执行`.venv/bin/python scripts/analysis/analyze_extended_round_cycles.py`。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = ROOT/'outputs/research_tests/t079_extended_round_cycles_20261128'/created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    paths = [Path(__file__), PLAN, CASES, PREVIOUS/'manifest.json', PREVIOUS/'statistics.json',
             PREVIOUS/'ledgers.json.gz', PREVIOUS/'cycles.json.gz',
             FROZEN/'manifest.json', FROZEN/'official_label_arrivals.json', FROZEN/'binance_official_1m.json.gz',
             ROOT/'scripts/analysis/analyze_round_cycles.py',
             *[ROOT/'src/arb_research'/p for p in ('evaluation/cycle_extensions.py', 'evaluation/round_cycles.py',
               'execution/budget.py', 'data_access/alignment.py', 'features/candles.py')]]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    cases = load(CASES); segments = contiguous_segments(cases)
    bars, candle_audit = aggregate_bars(load(FROZEN/'binance_official_1m.json.gz')['bars'], 5)
    bar_map = {b['open_us']: b for b in bars}
    arrivals = load(FROZEN/'official_label_arrivals.json')['markets']
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    sources = [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')]
    assert sources == load(FROZEN/'manifest.json')['sourceFiles'], 'historical sources changed'
    official = {}
    for m in con.execute("SELECT market_id,start_us,end_us,winner FROM markets WHERE winner IN ('UP','DOWN') ORDER BY start_us"):
        a = arrivals.get(m['market_id'])
        if a:
            assert a['winner'] == m['winner'] and a['availableUs'] >= m['end_us']
        official[m['start_us']] = {'winner': m['winner'], 'availableUs': a['availableUs'] if a else None}
    accounts = {(source, profile, rule, sizing, capital, split):
                CycleAccount('F1' if rule == 'F1' else 'R2', sizing, capital, delay)
                for source in ('binance_closed', 'official') for profile, (delay, lag) in PROFILES.items()
                for rule, sizing, capital in ACCOUNTS for split in ('all', 'train', 'validation', 'test')}
    previous_manifest = load(PREVIOUS/'manifest.json')
    book_hashes, trigger_checks = {}, 0
    for i, case in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (case['marketId'],))]
        h = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        assert h == previous_manifest['bookRowsSha256ByMarket'][case['marketId']], 'book tape changed'
        book_hashes[case['marketId']] = h
        tape = BookTape(rows)
        signals = {(source, lag, rule): extended_trigger(case, rule, source, bar_map, official, lag)
                   for source in ('binance_closed', 'official') for lag in (1, 5)
                   for rule in [*(f'R{k}' for k in range(2, 8)), 'F1']}
        for source in ('binance_closed', 'official'):
            for lag in (1, 5):
                for rule in ('R2', 'R3', 'F1'):
                    assert signals[source, lag, rule] == trigger(case, rule, source, bar_map, lag), (case['marketId'], source, rule)
                    trigger_checks += 1
        for (source, profile, rule, sizing, capital, split), account in accounts.items():
            if split == 'all' or split == case['split']:
                account.process(case, signals[source, PROFILES[profile][1], rule], tape)
        if (i+1)%250 == 0 or i+1 == len(cases):
            print(f'markets {i+1}/{len(cases)}; ledger rows {sum(len(a.ledger) for a in accounts.values())}', flush=True)
    con.close()
    old_stats = {tuple(r[k] for k in ('source','profile','rule','sizing','capital','split')): r for r in load(PREVIOUS/'statistics.json')}
    old_ledgers, old_cycles = load(PREVIOUS/'ledgers.json.gz'), load(PREVIOUS/'cycles.json.gz')
    results, ledgers, cycles, failures, legacy_accounts = [], {}, {}, [], 0
    for key, account in accounts.items():
        source, profile, rule, sizing, capital, split = key
        r = account.finish()
        r.update(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital, split=split)
        encoded = '|'.join(map(str, key))
        if key in old_stats:
            assert r == old_stats[key], ('old summary mismatch', encoded)
            assert account.ledger == old_ledgers[encoded], ('old ledger mismatch', encoded)
            assert account.cycles == old_cycles[encoded], ('old cycles mismatch', encoded)
            legacy_accounts += 1
        r.update(loss_continuity(account.ledger, segments))
        run = r['longestContinuousLossRun']
        coverage = [c for c in cases if run and run[0]['startUs'] <= c['startUs'] <= run[-1]['startUs']]
        gaps = sum(a['endUs'] != b['startUs'] for a, b in zip(coverage, coverage[1:]))
        assert gaps == 0
        r['longestLossRunCoverage'] = {'targetMarkets': len(coverage), 'gaps': gaps}
        if split == 'all' and profile in ('main', 'delay1000'):
            for c in account.cycles:
                if c['status'] != 'eleven_losses':
                    continue
                ts = [t for t in account.ledger if t['cycleId'] == c['cycleId']]
                assert len(ts) == 11 and not any(t['won'] for t in ts)
                segs = {segments[t['startUs']] for t in ts}
                assert len(segs) == 1, 'eleven-loss cycle crossed gap'
                failures.append(dict(source=source, profile=profile, rule=rule, capital=capital,
                                     cycleId=c['cycleId'], firstExecutionUs=ts[0]['executionUs'],
                                     lastExecutionUs=ts[-1]['executionUs'], segments=len(segs), pnl=c['pnl']))
        results.append(r); ledgers[encoded] = account.ledger; cycles[encoded] = account.cycles
    checks = audit_accounts(accounts)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed during scan: {p}'
    manifest = dict(id='T079', version='exact-long-streak-v1', createdAt=created.isoformat(), inputs=hashes,
                    bookRowsSha256ByMarket=book_hashes, profiles=PROFILES, accounts=ACCOUNTS, checks=checks,
                    candleAudit=candle_audit, targetMarkets=len(cases), continuousTargetSegments=len(set(segments.values())),
                    legacyTriggerChecks=trigger_checks, legacyAccountChecks=legacy_accounts,
                    elevenLossExamples=failures, liveStrategiesChanged=False, newOutOfSampleData=False,
                    reportTimeZone='Asia/Shanghai', clientTimeZone='Asia/Jakarta')
    dump(out/'manifest.json', manifest); dump(out/'statistics.json', results)
    dump(out/'ledgers.json.gz', ledgers); dump(out/'cycles.json.gz', cycles)
    dump(out/'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py', '.md')})
    (out/'连续4至7局反买与首次换向连续性验证.md').write_text(render(results, manifest), encoding='utf-8')
    print(json.dumps({'out': str(out), 'checks': checks, 'legacyAccounts': legacy_accounts}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
