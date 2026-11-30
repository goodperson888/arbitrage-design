#!/usr/bin/env python3
"""T085: reconcile frozen summaries/chains; never rerun or alter strategies."""
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import json
from math import isclose
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.round_accounting import chain_rounds, eligible, old_rounds

BASE = ROOT / 'outputs/research_tests'
OUT = BASE / 't085_martingale_round_audit_20261130'
REPORT = '轮次核对与少于11连亏候选.md'
OLD = {'T070': 't070_supertrend_direction_20261120',
       'T071': 't071_supertrend_robustness_20261120',
       'T072': 't072_supertrend_timeframes_20261120',
       'T073': 't073_ema_filters_20261120',
       'T074': 't074_entry_scope_20261121'}
RECENT = {'T079': 't079_extended_round_cycles_20261128/20261128T082237586770Z',
          'T082': 't082_long_streak_follow_martingale_20261130/20261130T072809854101Z',
          'T083': 't083_follow_entry_deadline_20261130/20261130T075307742253Z',
          'T084': 't084_candle_pattern_cycles_20261130/20261130T081739192948Z'}
HASHES = {}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path):
    HASHES[str(path.relative_to(ROOT))] = digest(path)
    with gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz' else path.open(encoding='utf-8') as f:
        return json.load(f)


def label(study, rule, variant='', cutoff=None):
    names = {'D1': '仅距离＋剩余时间', 'S0': '1分钟持续方向', 'S1': '1分钟翻转',
             'S1_n10': '1分钟ATR10×3翻转', 'S3': '趋势＋距离时间',
             'S13': '翻转＋距离交集', 'A5': 'ATR距离≥1.0', 'A6': 'ATR距离≥1.5',
             'A7': 'ATR一分钟突破延续', 'EG': '首次换向实体吞没跟随',
             'D10': '10%十字星反买至首胜', 'D20': '20%十字星反买至首胜',
             'DS10': '前根同向＋10%十字星', 'DS20': '前根同向＋20%十字星'}
    if rule.startswith(('P_', 'F_', 'C_')):
        mode, tf, factor = rule.split('_')
        meaning = {'P': '持续方向', 'F': '翻转', 'C': '方向＋1分钟翻转'}[mode]
        name = f'{tf} ATR14×{factor[1:].replace("p", ".")} {meaning}'
    elif study in RECENT and rule[0] in 'RF' and rule[1:].isdigit():
        n = int(rule[1:])
        name = f'连续{n}局反买至首胜' if rule[0] == 'R' else ('首次换向只跟一次' if n == 1 else f'首次连续{n}局只跟一次')
    else:
        name = names.get(rule, rule)
    v = {'NONE': '', '15m-E': '＋15分钟EMA', '60m-E': '＋1小时EMA',
         'baseline': '原入场范围', 'price_only': '仅取消0.30下限',
         'time_only': '仅放开时间', 'price_time': '取消下限并放开时间'}.get(variant, variant)
    return f'{study}/{rule} {name}' + (f' {v}' if v else '') + (f' 禁末{cutoff}秒' if cutoff is not None else '')


def make_record(study, row, accounting, path, variant='', cutoff=None):
    rule = row.get('rule', row.get('strategy'))
    profile = ('main' if row['delayMs'] == 300 else 'delay1000') if study in OLD else row['profile']
    source = row.get('source', 'binance_closed')
    record = dict(study=study, rule=rule, variant=variant, cutoffSeconds=cutoff,
                  source=source, profile=profile, split=row['split'],
                  label=label(study, rule, variant, cutoff), sourceFile=str(path.relative_to(ROOT)),
                  n=row['n'], wins=row['wins'], winRate=row['winRate'], netPnl=row['netPnl'],
                  maxLosses=row['maxConsecutiveLosses'],
                  maxLossesWithinSegment=row.get('maxConsecutiveLossesWithinSegment'),
                  maxBudget=row['maxBudget'], maxDrawdown=row['maxDrawdown'],
                  publicationLagMs=row.get('publicationLagMs'), **accounting)
    record['eligible'] = eligible(row, accounting)
    record['nextBudget'] = None if accounting['stopped'] else 2 ** accounting['unfinishedLosses']
    if accounting['partitionComplete']:
        total = sum(accounting.get(k) or 0. for k in
                    ('completedPnl', 'failurePnl', 'stopPnl', 'gapPnl', 'unfinishedPnl'))
        if not isclose(total, row['netPnl'], abs_tol=1e-7):
            raise ValueError(f'partition mismatch: {record["label"]}')
    return record


def old_records():
    result = []
    for study, folder in OLD.items():
        path = BASE / folder / 'results.json'
        for r in load(path):
            if not (r['side'] == 'BOTH' and r['sizing'] == 'martin11_2047'
                    and r['odds'] == 'gross_le_050' and r['delayMs'] in (300, 1000)):
                continue
            if study in ('T071', 'T072', 'T074') and r['publicationLagMs'] != 1000:
                continue
            if study == 'T073' and r['variant'] not in ('NONE', '15m-E', '60m-E'):
                continue
            variant = r.get('variant', r.get('profile', ''))
            result.append(make_record(study, r, old_rounds(r), path, variant))
    return result


def recent_records():
    result = []
    for study, folder in RECENT.items():
        path = BASE / folder / 'statistics.json'
        data = load(path)
        kinds = ('cycles', 'episodes') if study == 'T084' else (('cycles',) if study == 'T079' else ('episodes',))
        chains = {k: load(path.with_name(k + '.json.gz')) for k in kinds}
        for r in data:
            if r['sizing'] != 'martin11' or r['capital'] != 2047.:
                continue
            if study == 'T082' and r['rule'] in ('F5', 'F6'):
                continue  # The complete window comparison is taken from T083.
            if study == 'T084' and r['rule'] in ('F1', 'F5', 'F6'):
                continue  # Frozen controls duplicate earlier studies.
            cutoff = r.get('cutoffSeconds')
            key = [r['profile'], r['rule'], 'martin11'] if study == 'T084' else [r['source'], r['profile'], r['rule'], 'martin11', '2047.0']
            if cutoff is not None:
                key.append(str(cutoff))
            key.append(r['split'])
            kind = 'episodes' if study != 'T079' and (study != 'T084' or r['rule'] == 'EG') else 'cycles'
            a = chain_rounds(r, chains[kind]['|'.join(key)])
            result.append(make_record(study, r, a, path, cutoff=cutoff))
    return result


def signature(r):
    return tuple(r[k] for k in ('study', 'rule', 'variant', 'cutoffSeconds', 'source', 'split'))


def money(value):
    return '未分拆' if value is None else f'{value:+.2f}'


def table(lines, rows, risk=False):
    if risk:
        lines += ['| 策略 | 最大单注U | 最大回撤U | 赢后归1U仍亏的轮数 | 1秒下单：总收益U／最长连亏／停止情况 |',
                  '|---|---:|---:|---:|---|']
        for r in rows:
            p = r.get('pressure')
            flags = [] if not p else (['11单失败'] if p['failures'] else []) + (['资金停单'] if p['stopped'] else [])
            pressure = '无同口径数据' if not p else f'{money(p["netPnl"])}／{p["maxLosses"]}／' + ('、'.join(flags) or '未停')
            lines.append(f'| {r["label"]} | {r["maxBudget"]:.0f} | {r["maxDrawdown"]:.2f} | {r["negativeWinningRounds"]} | {pressure} |')
    else:
        lines += ['| 策略 | 笔数／已完成轮 | 最长连亏 | 完成轮收益U | 缺口中断U | 结尾未完成U（连亏） | 账户总收益U |',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for r in rows:
            gap = '旧版未截断' if r['gapPnl'] is None else money(r['gapPnl'])
            lines.append(f'| {r["label"]} | {r["n"]}／{r["completedRounds"]} | {r["maxLosses"]} | {money(r["completedPnl"])} | {gap} | {money(r["unfinishedPnl"])}（{r["unfinishedLosses"]}） | {money(r["netPnl"])} |')
    lines.append('')


def main(*, refresh_draft=False):
    if OUT.exists() and not refresh_draft:
        raise SystemExit('Refusing to overwrite an existing T085 audit')
    if OUT.exists() and json.loads((OUT / 'manifest.json').read_text())['id'] != 'T085':
        raise ValueError('Refusing to replace unrelated artifacts')
    for p in [Path(__file__).resolve(), ROOT / 'src/arb_research/evaluation/round_accounting.py',
              ROOT / 'src/arb_research/sizing/martingale.py',
              ROOT / 'src/arb_research/evaluation/round_cycles.py',
              ROOT / 'src/arb_research/evaluation/opportunity_martingale.py',
              ROOT / 'docs/倍投轮次核对与少于11连亏候选_T085.md']:
        HASHES[str(p.relative_to(ROOT))] = digest(p)
    records = old_records() + recent_records()
    pressure = {signature(r): r for r in records if r['profile'] == 'delay1000'}
    primary = [r.copy() for r in records if r['profile'] == 'main' and r['split'] == 'all' and r['source'] == 'binance_closed']
    for r in primary:
        r['pressure'] = pressure.get(signature(r))
    selected = [r for r in primary if r['eligible']]
    excluded = [r for r in primary if not r['eligible']]
    official = [r for r in records if r['profile'] == 'main' and r['split'] == 'all' and r['source'] == 'official' and r['eligible']]
    counts = dict(Counter(r['study'] for r in selected))
    lines = ['# T085：轮次核对与少于11连亏候选', '',
             '本次为已归档结果的资金轮次复核，没有新回测、调参或新增行情。范围为双向共享2047U账户，1U起步、输后翻倍、赢后归1U，最多11单（1至1024U）。', '',
             '样本为2026-08-21至2026-10-03的本地历史数据，有缺口；近期重放3510个相邻目标、57个连续区间。日期按北京时间，非11月Windows新采集。', '',
             f'主组共核对{len(primary)}个参数账户，{len(selected)}个满足严格少于11连亏、没有11单失败和资金停单。包含旧对照及重复窗口，不是{len(selected)}套独立有效策略。', '',
             '## 统计口径', '',
             '正常完成轮必须赢后归1U。未完成轮的损失已逐单结算，保留在总收益；不能当作浮亏，也不能假设必然追回。完成轮收益不代表账户最终收益。', '',
             '近期账户：总收益＝正常完成轮＋11单失败＋资金停单＋数据缺口中断＋结尾未完成。first_win且带缺口标记的轮只按first_win计一次。旧版没有按缺口截断资金链，表中写“旧版未截断”，不把未知缺口损失填成0。', '',
             '旧摘要的closedCycles包含失败轮；发生11单失败时不能据此分拆成功轮收益，附录保留总收益及失败状态。赢后归1U仍可能整轮亏损，见压力表该列；归1U不是保证回本。', '',
             '所有行沿用原报告手续费及历史盘口模拟成交约束，不是实盘成交收益。300ms为主组；旧T070未额外模拟K线公布延迟，T071/T072/T074选择公布晚到1秒；T073沿用各原信号时序。近期主组K线公布晚到1秒，主入场限制按原规则、F5/F6及吞没等窗口分别列出。', '',
             'T065–T068原研究仅UP/DOWN独立账户，不在这里相加冒充共享账户；其中A5/A6/A7双向版本来自T073。未更改原策略代码。', '',
             '## 重新找回的结尾未完成候选', '']
    restored = [r for r in selected if r['netPnl'] < 0 and r['unfinishedPnl'] < 0]
    table(lines, restored)
    lines += ['### 1秒下单压力中尚未完成、但未失败的账户', '',
              '以下是独立压力回放，不能混成主组收益。历史结尾仍在加仓，保留实际已结算亏损。', '']
    pressure_tails = [r for r in records if r['profile'] == 'delay1000' and r['split'] == 'all'
                      and r['source'] == 'binance_closed' and r['eligible']
                      and r['netPnl'] < 0 and r['unfinishedPnl'] < 0]
    table(lines, pressure_tails)
    lines += ['## 全部符合筛选的币安主组', '']
    for study in sorted(counts):
        lines += [f'### {study}：{counts[study]}个参数账户', '']
        table(lines, [r for r in selected if r['study'] == study])
    lines += ['## 最大注额、回撤及1秒下单压力', '', '压力组独立回放，不把主组注额直接乘到另一组。总收益为全账户含未完成轮与缺口损失。', '']
    table(lines, selected, risk=True)
    lines += ['## 主组未达到筛选的账户', '', '| 策略 | 笔数 | 最长连亏 | 11单失败次数 | 资金停单 | 账户总收益U |', '|---|---:|---:|---:|---|---:|']
    for r in excluded:
        lines.append(f'| {r["label"]} | {r["n"]} | {r["maxLosses"]} | {r["failures"]} | {"是" if r["stopped"] else "否"} | {money(r["netPnl"])} |')
    lines += ['', '## 官方历史触发对照：单列', '', '以下沿用官方结果实际可获得时刻，不能替代币安信号的机会数或收益。', '']
    table(lines, official)
    lines += ['## 核对与复现', '',
              f'核对归档参数账户{len(records)}个，包含全段、独立起步的前/中/后段、1秒订单压力及近期5秒K线公布压力。全部参数记录及输入SHA256见results.json及manifest.json。反复查看同一留后段不构成新的样本外验证。', '',
              '复现命令：在研究目录执行 `.venv/bin/python scripts/analysis/audit_martingale_rounds.py`；脚本拒绝覆盖既有T085输出。', '',
              '历史最多10连亏只是候选筛选条件，不能证明未来不会出现11连亏。高频高利润组若已动用512/1024U，须与低注额组分开看。', '']
    for name, expected in HASHES.items():
        if digest(ROOT / name) != expected:
            raise RuntimeError(f'input changed during audit: {name}')
    OUT.mkdir(exist_ok=refresh_draft)
    (OUT / REPORT).write_text('\n'.join(lines), encoding='utf-8')
    for name, obj in [('results.json', dict(id='T085', primary=primary, eligible=selected,
                                          excluded=excluded, official=official, accounts=records)),
                      ('manifest.json', dict(id='T085', createdAt=datetime.now(timezone.utc).isoformat(),
                                             primaryCount=len(primary), eligibleCount=len(selected),
                                             eligibleByStudy=counts, inputHashes=HASHES,
                                             inputsUnchanged=True, accountCount=len(records)))]:
        (OUT / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print(json.dumps(dict(report=str(OUT / REPORT), selected=counts, primary=len(primary),
                          eligible=len(selected), official=len(official), checked=len(records)), ensure_ascii=False))


if __name__ == '__main__':
    main()
