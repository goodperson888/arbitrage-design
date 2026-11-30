#!/usr/bin/env python3
"""T076: official 5m sequences and Binance amplitudes; offline descriptive study."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.evaluation.direction_reversion import analyze, TZ  # noqa: E402
from arb_research.features.candles import aggregate_bars  # noqa: E402


def stamp(us):
    return datetime.fromtimestamp(us / 1e6, TZ).strftime('%Y-%m-%d %H:%M:%S')


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def percent(x):
    return '—' if x is None else f'{x:.1%}'


def interval(x):
    return '—' if x is None else '～'.join(percent(v) for v in x)


def render_report(result, manifest):
    s, p = result['summary'], result['permutation']
    lines = ['# T076：连续涨跌、幅度与下一局反转统计', '',
             f'生成时间：{manifest["createdAt"]}。这是历史描述与探索性预测检验，未执行交易回测。', '',
             f'本地官方结算{ s["settledMarkets"] }局，覆盖北京时间{stamp(s["firstUs"])}至{stamp(s["lastUs"])}；'
             f'{len(result["days"])}个有记录日期、{s["segments"]}段相邻场次、{s["adjacentPairs"]}对相邻已结算市场。'
             '缺一场即断开，不能把这个范围视为连续完整覆盖，更不代表2026年11月当前行情。', '',
             '## 统计口径', '',
             '- 涨跌方向以Polymarket最终官方结算为目标；币安5分钟OHLC仅用于幅度与波动尺度。币安方向不替代官方结果。',
             '- 连续次数是“当前已经连续同方向几局”；按精确次数统计，9+为尾部合并。不是事后挑选最终长度为k的整段走势。',
             '- “涨跌几次”是频率；实际波动使用log(收/开)×10000，单位bps，100bps约为1%。另列每日均方根涨跌幅，不做年化。',
             '- 近3局净位移为已收盘币安3根5分钟K线的末收盘减首开盘，除以当时已收盘ATR14（5分钟周期）。仅用过去数据。',
             '- 近6/12局计数要求完整相邻官方场次。近3局币安幅度要求完整3根K线，ATR缺口后重新预热。',
             '- 以目标局的北京时间日期按60%/20%/20%拆分；参考概率只取前段UP占比。跨段保留此前已发生的历史特征。',
             '- 单点误差线为名义95% Wilson区间；重叠窗口/同日相关会削弱其解释。另按整日重抽样1500次估计相对前段基准的正确率差区间。',
             '- 预设18个规则，没有依据后段挑选阈值；多规则探索没有做多重比较校正。后段只有4个观测日期，不能据此认定稳健。',
             '- 官方标签可能在下一局开场后才发布，本轮没有模拟标签发布等待、入场价、盘口、手续费或卖出。命中率不是净收益率，不可据此加倍投。', '',
             '## 覆盖与方向', '',
             f'- 官方UP {s["up"]}局，DOWN {s["down"]}局；最大已观察UP连续{s["maxUpRun"]}局、DOWN连续{s["maxDownRun"]}局。',
             f'- 完整币安K线且非平盘{s["binanceMatchedMarkets"]}局，其中与官方方向不一致{s["binanceDirectionMismatch"]}局；'
             f'缺完整币安K线{s["binanceMissing"]}局、币安平盘{s["binanceTies"]}局。',
             f'- 前段UP比例：{percent(s["trainingUpRate"])}。', '',
             '|分段|观测日期|目标相邻局数|', '|---|---|---|']
    for split in ('train', 'validation', 'test'):
        ds = [d for d, sp in result['days'].items() if sp == split]
        n = sum(r['split'] == split for r in result['transitions'])
        lines.append(f'|{split}|{ds[0]}～{ds[-1]}，{len(ds)}天|{n}|')
    by_id = {r['id']: r['splits'] for r in result['ruleComparisons']}
    weak, long = by_id['streak2_reverse'], by_id['streak5_reverse']
    lines += ['', '## 本轮判断', '',
              f'- 连续至少2局后反向：全段{weak["all"]["correct"]}/{weak["all"]["n"]}='
              f'{percent(weak["all"]["accuracy"])}，后段{weak["test"]["correct"]}/{weak["test"]["n"]}='
              f'{percent(weak["test"]["accuracy"])}。后段相对基准差的整日重抽样区间为'
              f'{interval(weak["test"]["dayBootstrapLift95"])}，包含0，优势证据不足。',
              f'- 连续至少5局后反向：全段{percent(long["all"]["accuracy"])}，后段'
              f'{percent(long["test"]["accuracy"])}，没有呈现“连续次数越多越该反买”的单调关系。',
              '- 近6/12局数量失衡反买未跨段一致；3局幅度/ATR阈值的表现也随时段变化，不能从某一后段较高命中率推导稳定规律。',
              '- 本轮没有足以升级的独立回归策略。若继续，先用后续新增日期验证，再叠加入场价与手续费约束；不凭长连涨/连跌直接倍投。',
              '- 已观察最长UP/DOWN段仅是本地已记录连续区间的下限，不是未来连涨/连跌的上限，也不是任何策略的最长连亏。',
              '- 币安K线方向与官方标签存在差异；本轮不判断差异的根因，幅度辅助必须继续以官方结果验证，不能直接用币安阴阳线充当结算标签。']
    lines += ['', '## 连续几局后下一局反向', '',
              '|此前方向|已连续局数|下一局反向/样本|反向比例|名义95%区间|后段反向/样本|后段比例|',
              '|---|---|---|---|---|---|---|']
    test_by_key = {(r['side'], r['streak']): r for r in result['streakTables']['test']}
    for r in result['streakTables']['all']:
        t = test_by_key[(r['side'], r['streak'])]
        lines.append(f'|{r["side"]}|{r["label"]}|{r["correct"]}/{r["n"]}|{percent(r["accuracy"])}|'
                     f'{interval(r["wilson95"])}|{t["correct"]}/{t["n"]}|{percent(t["accuracy"])}|')
    lines += ['', '## 保留每日涨跌数量的随机重排对照', '',
              f'在每个“日期×相邻数据段”内随机重排1500次，保留当地涨跌总数，不跨缺口或午夜补造相邻对。'
              f'共{p["transitions"]}对；实际反向比例{percent(p["observedRate"])}，重排均值{percent(p["shuffleMeanRate"])}，'
              f'重排95%范围{interval(p["shuffle95"])}，双侧经验p={p["pTwoSided"]:.4f}。',
              '这是全局相邻方向关系的一个对照，不等价于某个阈值策略有效，也不等价于盈利。', '',
              '## 预设规则：整日重抽样与时间后段对照', '',
              '|规则|全段命中/笔数|全段正确率|验证段命中/笔数|验证段正确率|后段命中/笔数|后段正确率|后段较前段基准差|后段整日重抽样95%差区间|',
              '|---|---|---|---|---|---|---|---|---|']
    for rule in result['ruleComparisons']:
        a, v, t = (rule['splits'][sp] for sp in ('all', 'validation', 'test'))
        lines.append(f'|{rule["name"]}|{a["correct"]}/{a["n"]}|{percent(a["accuracy"])}|'
                     f'{v["correct"]}/{v["n"]}|{percent(v["accuracy"])}|{t["correct"]}/{t["n"]}|'
                     f'{percent(t["accuracy"])}|{percent(t["lift"])}|{interval(t["dayBootstrapLift95"])}|')
    lines += ['', '## 按日期看频率与幅度', '',
              '|北京时间日期|分段|已记录局数/288|UP|DOWN|平均绝对涨跌bps|均方根涨跌bps|',
              '|---|---|---|---|---|---|---|']
    for d in result['daily']:
        lines.append(f'|{d["date"]}|{d["split"]}|{d["markets"]}/288|{d["up"]}|{d["markets"]-d["up"]}|'
                     f'{d["meanAbsoluteReturnBps"]:.2f}|{d["rmsReturnBps"]:.2f}|')
    lines += ['', '## 图表与复现', '',
              '- `round-reversion.html`：最近历史局涨跌幅、每日涨跌次数、精确连涨/连跌后的反向率，可切换时间分段。',
              '- `statistics.json`：全量统计；`observations.json.gz`：每局特征及下局结果；`manifest.json`：输入指纹、规则与限制。',
              '- 复现：在arbitrage-research目录运行`.venv/bin/python scripts/analysis/analyze_round_reversion.py`。',
              '- 本轮不修改交易规则、不启动采集服务、不删除原始数据。', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, default=ROOT / 'data/derived/live_strategy_cache.sqlite3')
    parser.add_argument('--candles', type=Path, default=ROOT / 'outputs/research_tests/t065_martingale_candidates_20261118/binance_official_1m.json.gz')
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs/research_tests/t076_round_reversion_20261125')
    args = parser.parse_args()
    # Existing cache is queried read-only; no multi-gigabyte index rebuild.
    with sqlite3.connect(args.cache.resolve().as_uri() + '?mode=ro', uri=True) as con:
        con.row_factory = sqlite3.Row
        markets = [dict(r) for r in con.execute('SELECT market_id,start_us,end_us,winner FROM markets '
                                               'ORDER BY start_us')]
    unknown = sum(m['winner'] not in ('UP', 'DOWN') for m in markets)
    selected = [m for m in markets if m['winner'] in ('UP', 'DOWN')]
    with gzip.open(args.candles, 'rt', encoding='utf-8') as stream:
        bars = json.load(stream)['bars']
    fives, candle_audit = aggregate_bars(bars, 5)
    result = analyze(selected, fives)
    manifest = {'id': 'T076', 'createdAt': datetime.now(timezone.utc).isoformat(),
                'cache': str(args.cache.resolve()), 'cacheSize': args.cache.stat().st_size,
                'unknownWinnerExcluded': unknown, 'marketRowsSha256': hashlib.sha256(
                    json.dumps(markets, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
                'candles': str(args.candles.resolve()), 'candlesSha256': hashlib.sha256(args.candles.read_bytes()).hexdigest(),
                'candleAudit': candle_audit, 'seedPermutation': 7602, 'seedBootstrap': 7601,
                'nominalConfidence': .95, 'rules': [r['id'] for r in result['ruleComparisons']],
                'noExecutionOrFeeModel': True, 'officialLabelArrivalNotModeled': True,
                'allIndicatorsClosedBeforeTarget': True, 'missingMarketResetsSequence': True}
    manifest['analysisCodeSha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                                    for p in (Path(__file__), ROOT / 'src/arb_research/evaluation/direction_reversion.py',
                                              ROOT / 'src/arb_research/evaluation/statistics.py',
                                              ROOT / 'src/arb_research/features/candles.py',
                                              Path(__file__).with_name('round_reversion_chart.html'))}
    if args.output.exists() and any(args.output.iterdir()):
        args.output = args.output / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    args.output.mkdir(parents=True, exist_ok=True)
    dump(args.output / 'manifest.json', manifest)
    dump(args.output / 'statistics.json', {k: v for k, v in result.items() if k not in ('markets', 'transitions')})
    with gzip.open(args.output / 'observations.json.gz', 'wt', encoding='utf-8') as stream:
        json.dump({'markets': result['markets'], 'transitions': result['transitions']}, stream, ensure_ascii=False, allow_nan=False)
    (args.output / '连续涨跌与幅度回归统计.md').write_text(render_report(result, manifest), encoding='utf-8')
    chart = {'summary': result['summary'], 'daily': result['daily'], 'streakTables': result['streakTables'],
             'recent': result['markets'][-120:], 'days': result['days']}
    template = (Path(__file__).with_name('round_reversion_chart.html')).read_text(encoding='utf-8')
    fragment = template.replace('__ROUND_DATA__', json.dumps(chart, ensure_ascii=False, separators=(',', ':'), allow_nan=False))
    (args.output / 'round-reversion.html').write_text(fragment, encoding='utf-8')
    print(json.dumps({'output': str(args.output.resolve()), 'summary': result['summary'],
                      'permutation': result['permutation']}, ensure_ascii=False))
    for r in result['ruleComparisons']:
        print(json.dumps({'id': r['id'], **{sp: {k: r['splits'][sp][k] for k in ('n', 'accuracy', 'lift')}
                                           for sp in ('all', 'validation', 'test')}}, ensure_ascii=False))


if __name__ == '__main__':
    main()
