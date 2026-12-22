"""Bounded, offline matched-opportunity sensitivity study. No live imports or writes by default."""
import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from arb_research.execution.budget import buy_budget

INPUT = ROOT / 'outputs/T099/20261203T134942691922Z-aa1f93eb/trades.parquet'
LADDERS = {'标准': [2**i for i in range(11)],
           '重复1': [1] + [2**i for i in range(10)],
           '重复4': [1,2,4] + [2**i for i in range(2,10)],
           '缓升': [1,2,4,4,8,8,16,16,32,32,64], '动态': None}
RESETS = ('赢即重置','回本重置','最多补一次')
EXTENDED = {'重复1·12笔': LADDERS['重复1']+[1023], '重复4·12笔': LADDERS['重复4']+[1020]}
EPS = 1e-8


def quote(levels, budget, rate):
    # Respect the old execution engine's epsilon without treating 0.50 as eligible.
    return buy_budget([(p,q) for p,q in levels if 0 < p < .5 and q > 0], budget, rate/.07)


def recovery(levels, loss, rate):
    """Decision book only. Round up to cents and verify through the actual matcher."""
    cost = 0.
    left = loss
    for p,q in sorted(levels):
        if not (0 < p < .5 and q > 0):
            continue
        unit = p + rate*p*(1-p)
        qty = min(math.floor(q*100+EPS), math.ceil(left/(1-unit)*100-EPS))/100
        cost += unit*qty
        left -= (1-unit)*qty
        if left <= EPS:
            start = max(100, math.ceil(cost*100-EPS))
            for cents in range(start,start+3):
                fill = quote(levels,cents/100,rate)
                if fill and fill['quantity']-fill['cost'] >= loss-EPS:
                    return cents/100
            break
    return None


def replay(rows, ladder, reset, rate):
    plan = EXTENDED[ladder] if ladder in EXTENDED else LADDERS[ladder]
    limit = len(plan) if plan else 11
    total = peak = dd = cycle = max_bet = fees = 0.
    fills = step = negative = capped = missed = wins = streak = longest = 0
    bonus = False
    stop = ''
    twelfth = 0
    ends = defaultdict(float)
    last_release = 0
    for r in rows:
        if r['decisionUs'] < last_release:
            raise ValueError('发现未释放头寸，不允许读取未来结算')
        budget = (plan[step] if plan else
                  recovery(r['decisionLevels'], -cycle, rate) if step else 1.)
        if budget and (budget > 1024 or budget > 2047+total+EPS):
            stop = '限额' if budget > 1024 else '余额'
            ends['stop'] += cycle
            cycle = 0.
            break
        planned = budget and quote(r['decisionLevels'],budget,rate)
        fill = planned and quote(r['levels'],budget,rate)
        gap = r['cycleGapAbandoned']
        if not fill:
            missed += 1
            if gap:
                ends['gap'] += cycle
                step, cycle, bonus, streak = 0, 0., False, 0
            continue
        last_release = r['releaseUs']
        max_bet = max(max_bet,budget)
        fills += 1
        step += 1
        twelfth += int(step==12)
        fees += fill['fee']
        won = r['officialWon']
        wins += int(won)
        streak = 0 if won else streak+1
        longest = max(longest,streak)
        pnl = (fill['quantity'] if won else 0)-fill['cost']
        total += pnl
        cycle += pnl
        peak = max(peak,total)
        dd = max(dd,peak-total)
        if gap:
            end = 'gap'
        elif cycle >= -EPS or (won and reset == '赢即重置') or bonus:
            end = 'reset'
            negative += int(won and cycle < -EPS)
        elif step == limit:
            capped += 1
            end = 'cap'
        else:
            bonus = won and reset == '最多补一次'
            continue
        ends[end] += cycle
        step, cycle, bonus = 0, 0., False
        if end == 'cap':
            stop = f'{limit}次未回本'
            break
        if gap:
            streak = 0
    assert abs(total-sum(ends.values())-cycle) < EPS
    extra = {'第12笔成交':twelfth} if limit==12 else {}
    return dict(方案=ladder,重置=reset,参数=rate,成交=fills,胜=wins,未成交=missed,
                最大连亏=longest,最大投入=max_bet,手续费=fees,赢单仍亏轮=negative,
                重置净额=ends['reset'],断档净额=ends['gap'],未完成=cycle,
                触顶净额=ends['cap'],停止净额=ends['stop'],触顶轮=capped,停止=stop,
                截止净额=total,最大回撤=dd,**extra)


def study(extended=False):
    import pyarrow.parquet as pq
    cases = defaultdict(list)
    cols = ('caseId decisionUs releaseUs decisionLevels levels cost quantity officialWon '
            'cycleGapAbandoned marketId split fee').split()
    for r in pq.read_table(INPUT,columns=cols).to_pylist():
        name = r['caseId']
        if '_fixed_' not in name or 'tp20' in name:
            continue
        control = quote(r['levels'],1,.07)
        if not control or not quote(r['decisionLevels'],1,.07) or any(
                abs(control[k]-r[k]) > EPS for k in ('quantity','cost','fee')):
            raise ValueError(f'旧模型无法复现 {name} {r["marketId"]}')
        cases[name].append(r)
    if len(cases)!=6 or sum(map(len,cases.values()))!=1477:
        raise ValueError('T099 源档不匹配')
    for name,rows in sorted(cases.items()):
        rows.sort(key=lambda r:r['decisionUs'])
        for split in ('全部','test'):
            sample = [r for r in rows if split=='全部' or r['split']==split]
            for rate in (.07,.05):
                for ladder in (EXTENDED if extended else LADDERS):
                    for reset in RESETS:
                        yield dict(来源=name,样本=split,机会=len(sample),**replay(sample,ladder,reset,rate))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--extended', action='store_true',help='同一轮全输不超过2047U，单独观察第12笔')
    parser.add_argument('--csv', type=Path, help='新建 CSV，拒绝覆盖')
    args = parser.parse_args()
    results = list(study(args.extended))
    if args.csv:
        with args.csv.open('x',encoding='utf-8-sig',newline='') as f:
            writer = csv.DictWriter(f, fieldnames=results[0].keys())
            writer.writeheader()
            writer.writerows({k:round(v,6) if isinstance(v,float) else v for k,v in row.items()} for row in results)
    for r in results:
        if r['样本']=='全部' and r['参数']==.07 and r['重置']==RESETS[0]:
            print(r['来源'],r['方案'],r['成交'],round(r['截止净额'],2),round(r['最大回撤'],2),r['最大投入'],r['赢单仍亏轮'],r['停止'])
