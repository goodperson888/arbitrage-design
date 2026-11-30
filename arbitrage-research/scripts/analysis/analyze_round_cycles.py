#!/usr/bin/env python3
"""T078: real quote replay of reversal-to-first-win and one-shot flip following."""
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'src'))
from arb_research.evaluation.round_cycles import BookTape, CycleAccount, trigger
from arb_research.features.candles import aggregate_bars

PARENT = ROOT/'outputs/research_tests/t077_previous_round_20261125/20261125T145249571983Z'
FROZEN = ROOT/'outputs/research_tests/t065_martingale_candidates_20261118'
PLAN = ROOT/'docs/反买至首胜与首次换向单次跟随计划_T078.md'
PROFILES = {'main': (300, 1), 'delay1000': (1000, 1), 'candleLag5': (300, 5)}
ACCOUNTS = [(r, s, c) for r in ('R2', 'R3') for s, c in
            (('fixed', 100.), ('martin11', 2047.), ('martin11', 100.))] + [('F1', 'fixed', 100.)]


def load(path):
    with gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz' else path.open(encoding='utf-8') as f:
        return json.load(f)


def dump(path, value):
    with gzip.open(path, 'wt', encoding='utf-8') if path.suffix == '.gz' else path.open('w', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=None if path.suffix == '.gz' else 2, allow_nan=False)
        f.write('\n')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pct(x):
    return '—' if x is None else f'{x:.1%}'


def audit_accounts(accounts):
    checked = 0
    for account in accounts.values():
        previous_release = 0
        sides, last_round = {}, {}
        for t in account.ledger:
            assert t['executionUs'] >= previous_release
            previous_release = t['releaseUs']
            assert t['cycleSignalReadyUs'] <= t['decisionUs'] < t['executionUs'] < t['endUs']
            assert t['releaseUs'] >= t['labelAvailableUs'] >= t['endUs']
            assert t['releaseUs'] >= t['endUs']+60_000_000
            assert all(0 < p < .5 and q > 0 for p, q in t['levels']+t['decisionLevels'])
            for k, at in (('decisionBookSourceUs', 'decisionUs'), ('decisionBookReceivedUs', 'decisionUs'),
                          ('bookSourceUs', 'executionUs'), ('bookReceivedUs', 'executionUs')):
                assert 0 <= t[at]-t[k] <= 2_000_000
            assert t['budget']-.01-1e-8 <= t['cost'] <= t['budget']+1e-8
            assert t['cashAfterSettlement'] >= -1e-8
            assert t['side'] == sides.setdefault(t['cycleId'], t['side'])
            assert t['round'] == last_round.get(t['cycleId'], 0)+1
            last_round[t['cycleId']] = t['round']
            checked += 1
        for cycle in account.cycles:
            assert cycle['endedUs'] >= cycle['startedUs']
            ts = [t for t in account.ledger if t['cycleId'] == cycle['cycleId']]
            assert abs(sum(t['pnl'] for t in ts)-cycle['pnl']) < 1e-8
            if cycle['status'] == 'first_win':
                assert ts[-1]['won'] and not any(t['won'] for t in ts[:-1])
    return {'accountLedgersChecked': len(accounts), 'fillsCheckedAcrossIndependentScenarios': checked,
            'causalFreshnessBudgetSideCycleViolations': 0}


def render(results, checks, manifest):
    def pick(source, rule, sizing='fixed', capital=100., split='all', profile='main'):
        return next(r for r in results if (r['source'], r['rule'], r['sizing'], r['capital'], r['split'], r['profile'])
                    == (source, rule, sizing, capital, split, profile))
    lines = ['# T078：反买至首次获胜与首次换向单次跟随', '',
             f'生成时间：{manifest["createdAt"]}。这是对用户两种新规则的首次有状态回测；T077逐局重算方向，不能替代本轮。', '',
             '[扫描前冻结计划](../../../../docs/'+PLAN.name+')。本地历史为北京时间2026-08-21 19:00至2026-10-03 01:50，'
             '3752个官方结算市场、20个观测日期、3510个相邻目标局；没有新增11月远端数据。', '',
             '## 规则与执行口径', '',
             '- R2/R3：从相反方向开始的完整段，首次连续同向达到2/3局后，下一局开始固定反买；之后方向不变，直到一笔Poly官方获胜结束。中途触发忽略，不排队重用；停止后等新触发。',
             '- F1：上局方向与上上局相反时，下一局只跟上局一次；本局没成交就放弃，亏后不继续追。平盘/缺数据不冒充反向。',
             '- 主组方向来自币安已收盘5分钟K线，默认结束1秒后可用；单列Poly官方标签版本，必须等全部所需标签收到。所有交易输赢、档位和资金释放都以Poly官方结算为准。',
             '- 全时间每秒观察，每档成交价严格低于0.50；决策/执行源和接收年龄均≤2秒，下单300ms，首次提交失败本局不补单。每笔预算重新验全额深度，不线性放大1U结果。',
             '- 旧冻结手续费每份0.07×p×(1-p)，份数向下取0.01，最多余0.01U预算；不声明为当前费率或实盘最小订单。胜每份1、败0，持有到官方结算，不卖出。',
             '- 各账户UP/DOWN共享资金，最多一笔待结算，等收到标签且结束至少60秒才释放。固定每笔1U/100U；反买另做11档2047U和100U压力，11次失败结束本轮，资金不够则账户停。',
             '- 数据缺口终止进行中的轮，已成交仍按实际标签清算；数据末尾未完成轮不算成功。各时间分段独立重置资金；旧分段已反复查看，不称新样本外。', '',
             '## 币安方向：主场景共享账户', '',
             '|规则/资金|胜/笔数|胜率|净收益U|ROI|最长连亏|最大回撤U|最大预算U|11次失败轮|首胜但整轮亏|未完成轮|',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    def row(r):
        return (f'|{r["rule"]}/{r["sizing"]}/{r["capital"]:.0f}U|{r["wins"]}/{r["n"]}|{pct(r["winRate"])}|'
                f'{r["netPnl"]:+.3f}|{pct(r["roi"])}|{r["maxConsecutiveLosses"]}|{r["maxDrawdown"]:.3f}|'
                f'{r["maxBudget"]:.0f}|{r["elevenLossCycles"]}|{r["negativeWinningCycles"]}|{r["unfinishedCycles"]}|')
    for rule, sizing, capital in ACCOUNTS:
        lines.append(row(pick('binance_closed', rule, sizing, capital)))
    lines += ['', '## Poly上局官方方向：收到标签才触发', '',
              '官方标签在现有记录中接收较慢，部分触发已过目标局；此表不代表开场瞬间已知官方结果的假设。', '',
              '|规则/资金|胜/笔数|胜率|净收益U|ROI|最长连亏|最大回撤U|最大预算U|11次失败轮|首胜但整轮亏|未完成轮|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for rule, sizing, capital in ACCOUNTS:
        lines.append(row(pick('official', rule, sizing, capital)))
    lines += ['', '## 时间分段和执行压力：币安方向', '',
              '|规则/资金|前段笔数/净收益U|验证笔数/净收益U|后段笔数/净收益U|1秒订单笔数/净收益U/失败轮|K线5秒可用笔数/净收益U/失败轮|',
              '|---|---:|---:|---:|---:|---:|']
    for rule, sizing, capital in ACCOUNTS:
        tr, v, t = [pick('binance_closed', rule, sizing, capital, split=sp) for sp in ('train', 'validation', 'test')]
        slow = pick('binance_closed', rule, sizing, capital, profile='delay1000')
        lag = pick('binance_closed', rule, sizing, capital, profile='candleLag5')
        lines.append(f'|{rule}/{sizing}/{capital:.0f}U|{tr["n"]}/{tr["netPnl"]:+.3f}|{v["n"]}/{v["netPnl"]:+.3f}|'
                     f'{t["n"]}/{t["netPnl"]:+.3f}|{slow["n"]}/{slow["netPnl"]:+.3f}/{slow["elevenLossCycles"]}|'
                     f'{lag["n"]}/{lag["netPnl"]:+.3f}/{lag["elevenLossCycles"]}|')
    lines += ['', '## 逐轮与方向归因：币安主场景', '',
              'UP/DOWN是同一双向账户的归因，不是各自独立账户。跨缺口轮可能已经实际亏损；不能把首胜轮占比称为整策略成功率。', '',
              '|规则/资金|触发轮|首次赢轮|跨缺口轮|资金停止|去最佳单收益U|UP胜/笔数/收益U|DOWN胜/笔数/收益U|',
              '|---|---:|---:|---:|---:|---:|---:|---:|']
    for rule, sizing, capital in ACCOUNTS:
        r = pick('binance_closed', rule, sizing, capital)
        u, d = r['bySide']['UP'], r['bySide']['DOWN']
        lines.append(f'|{rule}/{sizing}/{capital:.0f}U|{r["cyclesStarted"]}|{r["firstWinCycles"]}|{r["gapAbandonedCycles"]}|'
                     f'{r["stopped"]}|{r["netWithoutBestTrade"]:+.3f}|{u["wins"]}/{u["n"]}/{u["netPnl"]:+.3f}|'
                     f'{d["wins"]}/{d["n"]}/{d["netPnl"]:+.3f}|')
    lines += ['', '## 限制与审计', '',
              f'- {checks["accountLedgersChecked"]}组独立账户，检查{checks["fillsCheckedAcrossIndependentScenarios"]}条逐笔记录，'
              '时序、盘口年龄、价格、预算、方向固定、轮次与资金违规0。重复场景交易不是新增独立样本。',
              '- 深度不足、延迟后无法完整成交、等结算、忙时新触发、资金停止等原因见statistics.json的audit字段；逐轮终止原因见cycles.json.gz。',
              '- 不能把历史最大连亏当未来上限；低于0.50仍不保证11档前获胜，也不保证首笔获胜即整轮回本。',
              '- 历史补拉K线没有逐根实际接收时刻；快照成交不含排队竞争、真实回执、赎回链上成本和全部网络故障。',
              '- 这是有限历史探索，未做多重比较校正；没有更新现有六候选或实盘逻辑。本次Windows发布仅校时连接恢复修复。', '',
              '复现：在arbitrage-research目录运行`.venv/bin/python scripts/analysis/analyze_round_cycles.py`。',
              '逐笔、逐轮、统计、输入指纹和源码快照均在同一目录；原始数据与T077未覆盖。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = ROOT/'outputs/research_tests/t078_round_cycles_20261126'/created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    paths = [Path(__file__), PLAN, ROOT/'src/arb_research/evaluation/round_cycles.py',
             ROOT/'src/arb_research/data_access/alignment.py', ROOT/'src/arb_research/execution/budget.py',
             ROOT/'src/arb_research/features/candles.py', PARENT/'manifest.json', PARENT/'cases.json.gz',
             FROZEN/'manifest.json', FROZEN/'binance_official_1m.json.gz']
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in paths}
    cases = load(PARENT/'cases.json.gz')
    bars, candle_audit = aggregate_bars(load(FROZEN/'binance_official_1m.json.gz')['bars'], 5)
    bar_map = {b['open_us']: b for b in bars}
    accounts = {}
    for source in ('binance_closed', 'official'):
        for profile, (delay, lag) in PROFILES.items():
            for rule, sizing, capital in ACCOUNTS:
                for split in ('all', 'train', 'validation', 'test'):
                    accounts[source, profile, rule, sizing, capital, split] = CycleAccount(rule, sizing, capital, delay)
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')
    sources = [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')]
    if sources != load(FROZEN/'manifest.json')['sourceFiles']:
        raise RuntimeError('historical source cache changed')
    book_hashes = {}
    for i, c in enumerate(cases):
        rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (c['marketId'],))]
        book_hashes[c['marketId']] = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        tape = BookTape(rows)
        triggers = {(source, lag, rule): trigger(c, rule, source, bar_map, lag)
                    for source in ('binance_closed', 'official') for lag in (1, 5) for rule in ('R2', 'R3', 'F1')}
        for (source, profile, rule, sizing, capital, split), account in accounts.items():
            if split == 'all' or split == c['split']:
                account.process(c, triggers[source, PROFILES[profile][1], rule], tape)
        if (i+1)%500 == 0 or i+1 == len(cases):
            print(f'markets {i+1}/{len(cases)}; settled ledger rows {sum(len(a.ledger) for a in accounts.values())}', flush=True)
    con.close()
    results = []
    ledgers, cycles = {}, {}
    for key, account in accounts.items():
        source, profile, rule, sizing, capital, split = key
        result = account.finish()
        result.update(source=source, profile=profile, rule=rule, sizing=sizing, capital=capital, split=split)
        results.append(result)
        encoded = '|'.join(map(str, key))
        ledgers[encoded], cycles[encoded] = account.ledger, account.cycles
    checks = audit_accounts(accounts)
    for p in paths:
        assert digest(p) == hashes[str(p.relative_to(ROOT))], f'input changed during scan: {p}'
    manifest = {'id': 'T078', 'version': 't078-round-state-machine-v1', 'createdAt': created.isoformat(),
                'inputs': hashes, 'bookRowsSha256ByMarket': book_hashes, 'profiles': PROFILES,
                'accounts': ACCOUNTS, 'checks': checks, 'candleAudit': candle_audit,
                'targetMarkets': len(cases), 'newOutOfSampleData': False, 'liveStrategiesChanged': False,
                'reportTimeZone': 'Asia/Shanghai', 'clientTimeZone': 'Asia/Jakarta'}
    dump(out/'manifest.json', manifest)
    dump(out/'statistics.json', results)
    dump(out/'ledgers.json.gz', ledgers)
    dump(out/'cycles.json.gz', cycles)
    dump(out/'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths if p.suffix in ('.py', '.md')})
    (out/'反买至首胜与首次换向单次跟随验证.md').write_text(render(results, checks, manifest), encoding='utf-8')
    print(json.dumps({'out': str(out), 'checks': checks}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
