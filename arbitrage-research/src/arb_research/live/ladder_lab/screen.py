"""Read-only projection of independent 11-level accounts. Never read a trade log."""
import math

from .methods import baseline

DEFAULTS = dict(minTrades=100, maxStreak=10, minDays=0, maxDrawdown=None,
                minPnl=None, positiveRounds=True, maxLevel=11, automatic=True, slots=6)
LIMITS = dict(minTrades=(1, 10000000), maxStreak=(0, 10), minDays=(0, 36500),
              maxLevel=(1, 11), slots=(1, 12), maxDrawdown=(0, 1e10), minPnl=(-1e10, 1e10))


def settings(values):
    if not isinstance(values, dict) or set(values) != set(DEFAULTS):
        raise ValueError('漏斗规则不完整')
    for key, value in values.items():
        if key in ('positiveRounds', 'automatic'):
            if type(value) is not bool:
                raise ValueError('开关值无效')
            continue
        if DEFAULTS[key] is None and value is None:
            continue
        lo, hi = LIMITS[key]
        if (type(value) not in (int, float) or not lo <= value <= hi or
                (DEFAULTS[key] is not None and type(value) is not int)):
            raise ValueError(f'规则超出范围：{key} 应在 {lo} 至 {hi} 之间')
    return dict(values)


def project(a, source, name, group, start, now, error=None, *, method=False):
    n = a['wins'] + a['losses']
    drawdown, pnl = float(a['maxDrawdown']), float(a['pnl'])
    peak = float(a['maxBudget'])
    days = max(0, now-start)/86400000000
    rule = a['rule']
    return dict(key=f'{source}:{rule}', source=source, rule=rule, name=name, group=group,
                started=start, days=round(days, 2), fullDays=int(days), trades=n, wins=a['wins'],
                pnl=pnl, completed=float(a['completedPnl']), rounds=a['completedRounds'],
                negative=a['negativeWinCycles'], gaps=a['gapRounds'], drawdown=drawdown,
                priorGaps=a.get('gapPair',{}).get('prior',a['gapRounds']),
                gapState=a.get('gapPair',{}).get('state'),
                streak=a['maxLossStreak'], segment=a['maxSegmentLossStreak'],
                broken=a['capLossCycles'], stopped=a['stopped'], error=error,
                failedAt=a.get('failureStoppedAtUs'),
                level=1+int(math.log2(max(1, peak))) if peak else 0, high=a.get('highFills'),
                noFills=a['noFills'], fills=a['fills'], per100=100*pnl/n if n else None,
                daily=pnl/days if days >= 1 else None, score=pnl/(1+drawdown),
                supported=method or source in ('inventory','t121-v1'))


def classify(r, rules):
    pair = r.get('gapState')
    if pair and r['error']:
        return 'error', '数据异常，待核对'
    if pair=='keep_only':
        return 'single', '原账已停 · 连续组仍在观察'
    if pair=='reset_only':
        return 'single', '连续组已停 · 仅重置组运行'
    if pair=='both_stop':
        return 'archived', '两组均已停单，保留原始记录'
    if pair=='pending' and r['stopped']:
        return 'pending', '原账已停，缺少独立保档结果'
    if r['broken']:
        return 'failed', '实际打穿11档'
    if r['error']:
        return 'error', '数据异常，待核对'
    if r['stopped']:
        return 'stopped', '资金不足或账户暂停'
    if r['streak'] > rules['maxStreak']:
        return 'risk', f"累计连亏 {r['streak']} 次超限，未打穿"
    if r['trades'] < rules['minTrades']:
        return 'growing', f"还差 {rules['minTrades']-r['trades']} 笔结算"
    if r['fullDays'] < rules['minDays']:
        return 'growing', f"还差 {rules['minDays']-r['fullDays']} 个完整观察日"
    reasons = []
    if rules['positiveRounds'] and r['completed'] <= 0:
        reasons.append('重置净额未转正')
    if rules['maxDrawdown'] is not None and r['drawdown'] > rules['maxDrawdown']:
        reasons.append('回撤超限')
    if rules['minPnl'] is not None and r['pnl'] < rules['minPnl']:
        reasons.append('截至净额不足')
    if r['level'] > rules['maxLevel']:
        reasons.append('成交档位超限')
    if reasons:
        return 'quality', '、'.join(reasons)
    return ('ready', '初筛通过') if r['supported'] else ('basic', '仅初筛 · 未接入动量回放')


class Accounts:
    def __init__(self, inventory, manager):
        self.inventory, self.manager = inventory, manager
        self.previous = {}

    def read(self):
        manager = self.manager
        engines = [('inventory', self.inventory)]
        errors = getattr(manager, 'errors', {})
        methods = baseline(manager)
        if methods:
            engines.append((methods.batch_id, methods))
        for source, engine in engines:
            if not engine:
                continue
            state = engine.public_state
            error = state.get('failure') or state.get('runtimeError') or errors.get(source)
            if engine is methods:
                error = error or errors.get('new-method-features')
            for a in state['accounts']:
                if a['sizing'] == 'martin11':
                    yield project(a, source, a['name'], f"{source}:{a['rule']}", a['startedUs'],
                                  state['observedAtUs'], error, method=engine is methods)
        candle = getattr(manager, 'candle', None)
        if not candle:
            return
        # Committed T121 snapshots replace only dirty rows. Cache their numeric projections.
        now = candle.last_tick
        error = candle.failure or errors.get('t121-v1')
        for rule, a in candle.summary.items():
            old, row = self.previous.get(rule, (None, None))
            if old is not a or row['error'] != error:
                spec = candle.specs[rule]
                group = spec['group']
                h = str(spec['horizon'])+'局' if spec['horizon'] else '至赢'
                name = f"{spec['signal']} · {spec['action']}向{h} · {candle.groups[group]['name']}"
                row = project(dict(a,rule=rule), 't121-v1', name, 't121:'+group, candle.started, now, error)
                self.previous[rule] = a, row
            days = max(0, now-candle.started)/86400000000
            yield dict(row, days=round(days,2), fullDays=int(days), daily=row['pnl']/days if days>=1 else None)
