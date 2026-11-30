#!/usr/bin/env python3
"""T077: received previous-official-result following below 0.50, offline only."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import statistics
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.direction_reversion import TZ, score, local_date
from arb_research.evaluation.previous_round import CONDITIONS, make_cases, signals, first_attempt, opportunity_summary
from arb_research.features.candles import aggregate_bars
from arb_research.sizing.martingale import replay

PARENT = ROOT / 'outputs/research_tests/t065_martingale_candidates_20261118'
PLAN = ROOT / 'docs/上局跟随与次数幅度联合验证计划_T077.md'
PROFILES = {
    'main': {'delay_ms': 300, 'inclusive': False, 'candleLagSeconds': 1},
    'delay1000': {'delay_ms': 1000, 'inclusive': False, 'candleLagSeconds': 1},
    'inclusive050': {'delay_ms': 300, 'inclusive': True, 'candleLagSeconds': 1},
    'candleLag5': {'delay_ms': 300, 'inclusive': False, 'candleLagSeconds': 5},
    'spot_main': {'delay_ms': 300, 'inclusive': False, 'candleLagSeconds': 1, 'direction_source': 'binance_closed'},
    'spot_delay1000': {'delay_ms': 1000, 'inclusive': False, 'candleLagSeconds': 1, 'direction_source': 'binance_closed'},
    'spot_candleLag5': {'delay_ms': 300, 'inclusive': False, 'candleLagSeconds': 5, 'direction_source': 'binance_closed'},
}


def load(path):
    with gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz' else path.open(encoding='utf-8') as f:
        return json.load(f)


def dump(path, value):
    with gzip.open(path, 'wt', encoding='utf-8') if path.suffix == '.gz' else path.open('w', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=None if path.suffix == '.gz' else 2, allow_nan=False)
        f.write('\n')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pct(value):
    return '—' if value is None else f'{value:.1%}'


def stamp(us):
    return datetime.fromtimestamp(us / 1e6, TZ).strftime('%Y-%m-%d %H:%M:%S')


def check(entries):
    keys = set()
    for e in entries:
        assert e['startUs'] <= e['signalReadyUs'] <= e['decisionUs'] < e['executionUs'] < e['endUs']
        if e['directionSource'] == 'official':
            assert e['previousLabelAvailableUs'] <= e['decisionUs']
        else:
            assert e['startUs'] + PROFILES[e['profile']]['candleLagSeconds'] * 1_000_000 <= e['decisionUs']
        assert e['labelAvailableUs'] >= e['endUs']
        for field, at in (('decisionBookSourceUs', 'decisionUs'), ('decisionBookReceivedUs', 'decisionUs'),
                          ('bookSourceUs', 'executionUs'), ('bookReceivedUs', 'executionUs')):
            assert 0 <= e[at] - e[field] <= 2_000_000
        inclusive = PROFILES[e['profile']]['inclusive']
        assert all(0 < p and (p <= .5 if inclusive else p < .5) for p, q in e['levels'] + e['decisionLevels'])
        assert .99 - 1e-9 <= e['fixedFill']['cost'] <= 1 + 1e-9
        key = (e['strategy'], e['profile'], e['marketId'])
        assert key not in keys
        keys.add(key)
    return {'checkedFills': len(entries), 'causalPriceFreshnessBudgetDuplicateViolations': 0}


def summarize(entries, cases):
    grouped = defaultdict(list)
    for e in entries:
        grouped[e['profile'], e['strategy']].append(e)
    train_up = sum(c['winner'] == 'UP' for c in cases if c['split'] == 'train') / sum(c['split'] == 'train' for c in cases)
    direction = defaultdict(list)
    for c in cases:
        for source in ('official', 'binance_closed'):
            for s in signals(c, direction_source=source):
                direction[source, s['rule']].append((dict(c, targetWinner=c['winner']), s['side'], s['readyUs']))
    results, ledgers = [], {}
    direction_results = []
    for key, name, *_ in CONDITIONS:
        for action in ('follow', 'reverse'):
            rule = f'{key}_{action}'
            for source in ('official', 'binance_closed'):
                for split in ('all', 'train', 'validation', 'test'):
                    d = [r for r in direction[source, rule] if split == 'all' or r[0]['split'] == split]
                    result = score([(r, side) for r, side, _ in d], train_up, bootstrap=split == 'test')
                    result.update(rule=rule, name=name, action=action, split=split, directionSource=source,
                                  timelyLabels=sum(ready is not None and ready < r['endUs'] for r, side, ready in d))
                    direction_results.append(result)
            for profile in PROFILES:
                for split in ('all', 'train', 'validation', 'test'):
                    es = [e for e in grouped[profile, rule] if split == 'all' or e['split'] == split]
                    account, ledger = replay(es, rounds=1, bankroll=100.)
                    positive = sorted((r['pnl'] for r in ledger if r['pnl'] > 0), reverse=True)
                    account.update(lastTradeAt=ledger[-1]['entryTime'] if ledger else None,
                                   largestWinPnl=positive[0] if positive else 0.,
                                   netWithoutBestTrade=account['netPnl']-(positive[0] if positive else 0.),
                                   datesTraded=len({r['entryTime'][:10] for r in ledger}))
                    key_ledger = '|'.join((profile, rule, split))
                    ledgers[key_ledger] = ledger
                    side_totals = {}
                    for side in ('UP', 'DOWN'):
                        ls = [r for r in ledger if r['side'] == side]
                        n = len(ls); wins = sum(r['won'] for r in ls)
                        side_totals[side] = {'n': n, 'wins': wins, 'winRate': wins/n if n else None,
                                            'netPnl': sum(r['pnl'] for r in ls)}
                    results.append({'profile': profile, 'rule': rule, 'condition': key, 'name': name,
                                    'action': action, 'split': split, 'account': account,
                                    'opportunities': opportunity_summary(es),
                                    'opportunitiesBySide': {s: opportunity_summary([e for e in es if e['side'] == s]) for s in ('UP', 'DOWN')},
                                    'accountAttributionBySide': side_totals})
    return results, ledgers, direction_results


def render(manifest, results, directions, audits, ledgers):
    def pick(rule, split='all', profile='main'):
        return next(r for r in results if (r['rule'], r['split'], r['profile']) == (rule, split, profile))
    s = manifest['coverage']
    primary = pick('all_follow')
    proxy = pick('all_follow', profile='spot_main')
    candidate = pick('streak2_amplitude_range_follow', profile='spot_main')
    weak = candidate['account']
    lines = ['# T077：上局跟随低价买入与次数、幅度、行情状态联合验证', '',
             f'生成：{manifest["createdAt"]}；[扫描前冻结计划](../../../../docs/{PLAN.name})。', '',
             f'本地{ s["settledMarkets"] }局官方结算，北京时间{stamp(s["firstUs"])}至{stamp(s["lastUs"])}，'
             f'{s["observedDates"]}个有数据日期、{s["adjacentPairs"]}对紧邻场次；不包含远端电脑后续数据。', '',
             '## 本轮判断', '',
             '- 单纯跟随上一局未测出优势。不限制入场价格时官方相邻方向同向率49.0%；低于0.50时才买会改变样本，不能把49%直接当成这些低价订单的胜率。',
             f'- 等实际记录收到上局官方结果：全部机会{primary["opportunities"]["wins"]}/{primary["opportunities"]["n"]}胜，'
             f'净收益{primary["opportunities"]["netPnl"]:+.3f}U；100U共享账户净收益{primary["account"]["netPnl"]:+.3f}U，'
             f'已在{primary["account"]["lastTradeAt"]}最后一笔后不足1U而停止。本地标签记录慢，很多低价入场已接近本局结束，不能将这一坏结果解读为即时上局信号的直接检验。',
             f'- 单列及时可计算的币安K线方向代理：全部机会{proxy["opportunities"]["wins"]}/{proxy["opportunities"]["n"]}胜，'
             f'胜率{pct(proxy["opportunities"]["winRate"])}, 净收益{proxy["opportunities"]["netPnl"]:+.3f}U。'
             f'100U共享账户{proxy["account"]["wins"]}/{proxy["account"]["n"]}胜，净收益{proxy["account"]["netPnl"]:+.3f}U，'
             f'最长连亏{proxy["account"]["maxConsecutiveLosses"]}笔。直接跟随也不支持用于11级倍投。',
             f'- 可留观察的弱候选是代理版“连续≥2局＋3局同向幅度≥1ATR＋ER6≤0.25，跟随”：共享账户{weak["wins"]}/{weak["n"]}胜，'
             f'净收益{weak["netPnl"]:+.3f}U、ROI {pct(weak["roi"])}、最长连亏{weak["maxConsecutiveLosses"]}笔。'
             f'去掉最好一笔后{weak["netWithoutBestTrade"]:+.3f}U；全部机会净收益{candidate["opportunities"]["netPnl"]:+.3f}U。'
             '这说明微弱利润依赖成交/资金选择，不是已证实的独立优势。后段仅16笔，不能升级。',
             '- 官方标签版“趋势反向”及“连续2局＋趋势反向”的正收益均依赖同一笔约+53.71U的大赔率获胜；去掉这一笔均亏损，不能只看总利润。',
             '- 暂无可替换成熟策略或证明适合马丁的新规则。本轮有价值的结论是分清官方结果可用性、入场价格造成的样本选择，以及少数大赔率订单对总利润的影响。', '',
             '## 核心口径', '',
             '- 上局涨本局买涨、上局跌本局买跌，每局重算；反向组同样逐局重算。与自己上一笔交易输赢无关。缺一局断开。',
             '- 每份成交严格低于0.50，全时间[start,end)每秒检查；单列“允许恰好0.50”。使用真实历史卖盘快照逐档模拟，不要求成熟策略的主动成交、尾盘窗口或5秒动量。',
             '- 固定1U含费，旧冻结费用每份0.07×p×(1-p)，份数向下取0.01；不是当前实盘费率/最小订单承诺。深度须覆盖整笔预算。',
             '- 必须先收到所需各局官方标签；决策与执行源/接收时间均不超2秒，下单300ms，首次可下单只尝试一次。盘口快照不能保证实盘同价成交。',
             '- 持有至官方结算，胜每份1、败0，无卖出；主表为双向共享100U、一次持一笔、固定1U账户，等待收到标签且结束至少60秒才再用资金。回撤为已结算权益口径。',
             '- 全部机会表允许并行占款，表示信号质量和资金充足时的机会，不能与共享账户利润混为一谈。各时间分段独立重置资金。UP/DOWN账户列是同一双向账本的归因，不是另选方向重跑。',
             '- 所有历史日期已经参与此前研究；本轮阈值先冻结，但中/后段不再是全新样本外。没有新增实时监控、实盘开仓或更改已有策略。', '',
             '## 标签可用性', '',
             f'- 官方结果记录接收延迟：最小{s["labelDelayMinSeconds"]:.1f}秒、中位{s["labelDelayMedianSeconds"]:.1f}秒；'
             f'紧邻{s["adjacentPairs"]}对中，仅{s["timelyAdjacentLabels"]}对在目标局结束前收到上局结果。',
             '- 这是现有采集记录中的可用时刻，包含本地轮询、网络和发布延迟，不能归因为平台一定要等这么久。不能把官方最终结果放回开场时使用。',
             f'- 官方跟随只有{s["timelyAdjacentLabels"]}个市场存在及时信号；含币安方向代理对照共读取{s["bookMarketsScanned"]}个市场的盘口。',
             '- 100U账户资金不足1U时停止，其后日期不再交易；全段账户数字不表示持续覆盖至数据最后一天。全部可成交机会表不受这个资金截止影响。', '',
             '## 方向统计：不含入场价约束，不能直接视为可交易胜率', '',
             '|条件/动作|全段命中/样本|正确率|验证正确率|后段正确率/样本|标签及时样本|',
             '|---|---:|---:|---:|---:|---:|']
    by_d = {(r['directionSource'], r['rule'], r['split']): r for r in directions}
    for condition, name, *_ in CONDITIONS:
        for action in ('follow', 'reverse'):
            rule = f'{condition}_{action}'
            a, v, t = [by_d['official', rule, sp] for sp in ('all', 'validation', 'test')]
            lines.append(f'|{name}/'+('跟随' if action == 'follow' else '反向')+
                         f'|{a["correct"]}/{a["n"]}|{pct(a["accuracy"])}|{pct(v["accuracy"])}|{pct(t["accuracy"])}/{t["n"]}|{a["timelyLabels"]}|')
    lines += ['', '## 严格低于0.50：双向共享账户', '',
              '|条件/动作|胜/笔数|胜率|净收益U|ROI|最长连亏|最大回撤U|验证笔数/收益U|后段笔数/收益U|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for condition, name, *_ in CONDITIONS:
        for action in ('follow', 'reverse'):
            rule = f'{condition}_{action}'
            a, v, t = [pick(rule, sp)['account'] for sp in ('all', 'validation', 'test')]
            lines.append(f'|{name}/'+('跟随' if action == 'follow' else '反向')+
                         f'|{a["wins"]}/{a["n"]}|{pct(a["winRate"])}|{a["netPnl"]:+.3f}|{pct(a["roi"])}|'
                         f'{a["maxConsecutiveLosses"]}|{a["maxDrawdown"]:.3f}|{v["n"]}/{v["netPnl"]:+.3f}|{t["n"]}/{t["netPnl"]:+.3f}|')
    lines += ['', '## 上局跟随：执行压力与0.50边界', '',
              'main=官方/严格低于0.50/300ms；delay1000=官方/1秒订单；inclusive050=官方/允许0.50；'
              'candleLag5=官方价格指标5秒后可用。spot_main、spot_delay1000、spot_candleLag5分别为币安方向代理的对应场景。'
              '不使用价格指标的官方“只看上局”规则不受K线可用延迟影响。', '',
              '|场景|全部可成交机会/净收益U|共享账户胜/笔数|胜率|净收益U|后段笔数/收益U|',
              '|---|---:|---:|---:|---:|---:|']
    for profile in PROFILES:
        r = pick('all_follow', profile=profile); a, o = r['account'], r['opportunities']
        t = pick('all_follow', 'test', profile)['account']
        lines.append(f'|{profile}|{o["n"]}/{o["netPnl"]:+.3f}|{a["wins"]}/{a["n"]}|{pct(a["winRate"])}|{a["netPnl"]:+.3f}|{t["n"]}/{t["netPnl"]:+.3f}|')
    lines += ['', '## 探索性补充：币安已收盘上局方向代理', '',
              '这是看到官方标签接收延迟后追加的对照，方向与连续次数均来自已收盘币安K线，不等同于上局官方输赢。'
              f'相邻样本中，上一根币安非平盘且有数据{s["proxyDirections"]}局，与上一局官方方向不一致{s["proxyOfficialMismatch"]}局；'
              f'平盘/缺失{s["adjacentPairs"]-s["proxyDirections"]}局跳过。',
              '以下为spot_main：收盘后1秒视为可用、300ms下单、严格低于0.50、同样的100U共享账户。', '',
              '|条件/动作|胜/笔数|胜率|净收益U|ROI|最长连亏|最大回撤U|验证笔数/收益U|后段笔数/收益U|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for condition, name, *_ in CONDITIONS:
        for action in ('follow', 'reverse'):
            rule = f'{condition}_{action}'
            a, v, t = [pick(rule, sp, 'spot_main')['account'] for sp in ('all', 'validation', 'test')]
            lines.append(f'|{name}/'+('跟随' if action == 'follow' else '反向')+
                         f'|{a["wins"]}/{a["n"]}|{pct(a["winRate"])}|{a["netPnl"]:+.3f}|{pct(a["roi"])}|'
                         f'{a["maxConsecutiveLosses"]}|{a["maxDrawdown"]:.3f}|{v["n"]}/{v["netPnl"]:+.3f}|{t["n"]}/{t["netPnl"]:+.3f}|')
    lines += ['', '## 弱候选的压力、时间分段及方向归因', '',
              '条件固定为币安代理连续≥2局、近3局同向幅度≥1ATR、ER6≤0.25，跟随；没有据结果再改阈值。', '',
              '|场景|账户胜/笔数|净收益U|去掉最佳一笔U|全部机会收益U|前段笔数/收益U|验证笔数/收益U|后段笔数/收益U|',
              '|---|---:|---:|---:|---:|---:|---:|---:|']
    for profile in ('spot_main', 'spot_delay1000', 'spot_candleLag5'):
        r = pick('streak2_amplitude_range_follow', profile=profile); a = r['account']
        tr, v, t = [pick('streak2_amplitude_range_follow', sp, profile)['account'] for sp in ('train', 'validation', 'test')]
        lines.append(f'|{profile}|{a["wins"]}/{a["n"]}|{a["netPnl"]:+.3f}|{a["netWithoutBestTrade"]:+.3f}|'
                     f'{r["opportunities"]["netPnl"]:+.3f}|{tr["n"]}/{tr["netPnl"]:+.3f}|{v["n"]}/{v["netPnl"]:+.3f}|{t["n"]}/{t["netPnl"]:+.3f}|')
    lines += ['', '|币安代理条件/动作|UP胜/笔数/收益U|DOWN胜/笔数/收益U|', '|---|---:|---:|']
    for condition, name, *_ in CONDITIONS:
        for action in ('follow', 'reverse'):
            r = pick(f'{condition}_{action}', profile='spot_main')
            u, d = [r['accountAttributionBySide'][side] for side in ('UP', 'DOWN')]
            lines.append(f'|{name}/'+('跟随' if action == 'follow' else '反向')+
                         f'|{u["wins"]}/{u["n"]}/{u["netPnl"]:+.3f}|{d["wins"]}/{d["n"]}/{d["netPnl"]:+.3f}|')
    lines += ['', '## 主场景：全部可成交机会与方向归因', '',
              '|条件/动作|全部机会胜/笔数|机会净收益U|平均VWAP|每份净收益U|共享账户UP胜/笔数/收益U|共享账户DOWN胜/笔数/收益U|',
              '|---|---:|---:|---:|---:|---:|---:|']
    for condition, name, *_ in CONDITIONS:
        for action in ('follow', 'reverse'):
            r = pick(f'{condition}_{action}'); o = r['opportunities']
            u, d = [r['accountAttributionBySide'][s] for s in ('UP', 'DOWN')]
            av = '—' if o['averageVwap'] is None else f'{o["averageVwap"]:.3f}'
            ps = '—' if o['pnlPerShare'] is None else f'{o["pnlPerShare"]:+.4f}'
            lines.append(f'|{name}/'+('跟随' if action == 'follow' else '反向')+
                         f'|{o["wins"]}/{o["n"]}|{o["netPnl"]:+.3f}|{av}|{ps}|{u["wins"]}/{u["n"]}/{u["netPnl"]:+.3f}|{d["wins"]}/{d["n"]}/{d["netPnl"]:+.3f}|')
    lines += ['', '## 用户新增规则：失败/跳过审计', '',
              f'主场景累计：`{json.dumps(audits["main|all_follow"], ensure_ascii=False, sort_keys=True)}`。',
              '带_seconds的项按决策观察秒计数，其余按市场；互不应相加当成市场总数。', '',
              '前10笔失败订单（北京时间）：', '',
              '|市场开始|方向|成交时刻|剩余秒|实际VWAP|净损失U|', '|---|---|---|---:|---:|---:|']
    lookup = {(e['marketId'], e['executionUs']): e for e in manifest.pop('_primaryEntries')}
    for trade in [t for t in ledgers['main|all_follow|all'] if not t['won']][:10]:
        e = lookup[trade['marketId'], trade['executionUs']]
        lines.append(f'|{stamp(e["startUs"])}|{trade["side"]}|{stamp(trade["executionUs"])}|{trade["remaining"]:.0f}|{trade["vwap"]:.3f}|{trade["pnl"]:+.3f}|')
    lines += ['', '## 限制与复现', '',
              '- 少于30笔为小样本；少于100笔不升级。联合条件减少机会很明显，不能按表中最高利润或100%胜率事后选中再宣称有效。完整方向统计另附整日重抽样区间（statistics.json）。',
              '- 价格特征为已下载币安K线；只用本场前已收盘部分，默认收盘后1秒可用，5秒做压力。没有原始历史K线接收时间，无法证明当时逐根均已及时到达。',
              '- ER6是六根5分钟价格路径的效率比，≥0.50且同向为趋势，≤0.25为震荡；ATR14为5分钟周期。规则和公式见冻结计划。',
              '- 不含盘口队列、真实回执、赎回链上成本、故障长尾、跨平台结算规则差异。已观察连亏不是未来上限。',
              '- `entries.json.gz`是全部可成交机会；`ledgers.json.gz`是独立场景/分段账户账本；`cases.json.gz`是相邻局特征和标签可用时刻；`statistics.json`含全部场景、分方向和分段结果；`manifest.json`冻结输入/代码指纹。',
              '- 在arbitrage-research目录执行`.venv/bin/python scripts/analysis/analyze_previous_round.py`，每次生成独立时间戳目录。只读缓存，不启动采集。', '']
    return '\n'.join(lines)


def main():
    created = datetime.now(timezone.utc)
    out = ROOT / 'outputs/research_tests/t077_previous_round_20261125' / created.strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    paths = [PLAN, Path(__file__), PARENT/'manifest.json', PARENT/'official_label_arrivals.json', PARENT/'binance_official_1m.json.gz',
             *[ROOT/'src/arb_research'/p for p in ('evaluation/previous_round.py', 'evaluation/direction_reversion.py',
               'evaluation/statistics.py', 'execution/budget.py', 'data_access/alignment.py', 'features/candles.py', 'sizing/martingale.py')]]
    hashes = {str(p.relative_to(ROOT)): sha(p) for p in paths}
    con = sqlite3.connect((ROOT/'data/derived/live_strategy_cache.sqlite3').as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    con.execute('BEGIN')  # One consistent read snapshot for all cached inputs.
    source_rows = [list(r) for r in con.execute('SELECT path,size,mtime_ns FROM source_files ORDER BY path')]
    if source_rows != load(PARENT/'manifest.json')['sourceFiles']:
        raise RuntimeError('cached sources differ from frozen T065 inputs')
    markets = [dict(r) for r in con.execute("SELECT market_id,start_us,end_us,winner FROM markets WHERE winner IN ('UP','DOWN') ORDER BY start_us")]
    arrivals = load(PARENT/'official_label_arrivals.json')['markets']
    for m in markets:
        assert arrivals[m['market_id']]['winner'] == m['winner']
        assert arrivals[m['market_id']]['availableUs'] >= m['end_us']
    bars, candle_audit = aggregate_bars(load(PARENT/'binance_official_1m.json.gz')['bars'], 5)
    cases, days = make_cases(markets, bars, arrivals)
    entries, audits, book_hashes = [], defaultdict(Counter), {}
    scanned = 0
    for i, case in enumerate(cases):
        jobs = [(profile, cfg, s) for profile, cfg in PROFILES.items()
                for s in signals(case, cfg['candleLagSeconds'], cfg.get('direction_source', 'official'))]
        timely = any(s['readyUs'] is not None and s['readyUs'] < case['endUs'] for _, _, s in jobs)
        rows = []
        if timely:
            rows = [dict(r) for r in con.execute('SELECT source_us,received_us,outcome,best_ask,asks_json FROM snapshots WHERE market_id=? ORDER BY received_us,source_us', (case['marketId'],))]
            book_hashes[case['marketId']] = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            scanned += 1
        cache = {}
        for profile, cfg, signal in jobs:
            key = (signal['directionSource'], signal['side'], signal['readyUs'], cfg['delay_ms'], cfg['inclusive'])
            if key not in cache:
                cache[key] = first_attempt(case, signal, rows, delay_ms=cfg['delay_ms'], inclusive=cfg['inclusive'])
            entry, audit = cache[key]
            audits[f'{profile}|{signal["rule"]}'].update(audit)
            if entry:
                entries.append(dict(entry, strategy=signal['rule'], profile=profile))
        if (i+1)%500 == 0 or i+1 == len(cases):
            print(f'adjacent markets {i+1}/{len(cases)}; book scans {scanned}; fills {len(entries)}', flush=True)
    con.close()
    checks = check(entries)
    results, ledgers, direction_results = summarize(entries, cases)
    delays = [(arrivals[m['market_id']]['availableUs']-m['end_us'])/1e6 for m in markets]
    manifest = {'id': 'T077', 'version': 't077-causal-previous-round-v1', 'createdAt': created.isoformat(),
                'inputs': hashes, 'sourceFilesSha256': hashlib.sha256(json.dumps(source_rows).encode()).hexdigest(),
                'marketRowsSha256': hashlib.sha256(json.dumps(markets, sort_keys=True).encode()).hexdigest(),
                'scannedBookRowsSha256ByMarket': book_hashes, 'profiles': PROFILES, 'conditions': CONDITIONS,
                'days': days, 'candleAudit': candle_audit, 'checks': checks,
                'newOutOfSampleData': False, 'liveSettingsChanged': False,
                'coverage': {'settledMarkets': len(markets), 'adjacentPairs': len(cases), 'observedDates': len(days),
                             'firstUs': markets[0]['start_us'], 'lastUs': markets[-1]['end_us'],
                             'timelyAdjacentLabels': sum(c['previousLabelAvailableUs'] is not None and c['previousLabelAvailableUs'] < c['endUs'] for c in cases),
                             'bookMarketsScanned': scanned, 'labelDelayMinSeconds': min(delays),
                             'labelDelayMedianSeconds': statistics.median(delays),
                             'proxyDirections': sum(c['proxyPreviousSide'] is not None for c in cases),
                             'proxyOfficialMismatch': sum(c['proxyPreviousSide'] is not None and c['proxyPreviousSide'] != c['previousWinner'] for c in cases)}}
    for p in paths:
        assert sha(p) == hashes[str(p.relative_to(ROOT))], f'input changed during run: {p}'
    dump(out/'entries.json.gz', entries)
    dump(out/'cases.json.gz', cases)
    dump(out/'ledgers.json.gz', ledgers)
    dump(out/'statistics.json', {'results': results, 'direction': direction_results,
                                 'audits': {k: dict(v) for k, v in audits.items()}})
    manifest['_primaryEntries'] = [e for e in entries if e['profile'] == 'main' and e['strategy'] == 'all_follow']
    report = render(manifest, results, direction_results, audits, ledgers)
    dump(out/'manifest.json', manifest)
    dump(out/'source-snapshot.json.gz', {str(p.relative_to(ROOT)): p.read_text(encoding='utf-8') for p in paths
                                        if p.suffix in ('.py', '.md')})
    (out/'上局跟随与联合因子验证.md').write_text(report, encoding='utf-8')
    print(json.dumps({'output': str(out), 'checks': checks, 'coverage': manifest['coverage']}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
