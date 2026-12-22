"""Independent paper paths. Only the decision book can influence an order size."""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

from ...portable_strategy import t121
from ...portable_strategy.liquidity import SECOND, FEE, book_allowed, buy_budget, fresh, price_cap
from ...portable_strategy.signals import trigger
from ..candidates.inventory import InventoryEngine

STANDARD = [2**n for n in range(11)]
PLANS = {'标准翻倍': STANDARD, '重复1': [1]+STANDARD[:-1],
         '重复4': STANDARD[:3]+STANDARD[2:-1], '缓升': [1,2,4,4,8,8,16,16,32,32,64],
         '动态回本': None, '能回本才重复4': STANDARD,
         '后段减速': [1,2,4,8,16,32,64,96,144,216,324]}
BASE = next(iter(PLANS))
CENT = D('.01')


def budget_for_loss(levels, loss, cap):
    cost = D(0)
    left = loss
    for raw, size in levels:
        p = D(raw)
        if not 0 < p <= cap or D(size) <= 0:
            continue
        unit = p + FEE*p*(1-p)
        q = min(D(size).quantize(CENT, ROUND_FLOOR), (left/(1-unit)).quantize(CENT, ROUND_CEILING))
        cost += unit*q
        left -= (1-unit)*q
        if left <= 0:
            amount = max(D(1), cost.quantize(CENT, ROUND_CEILING))
            for _ in range(3):
                fill = buy_budget(levels, amount, cap)
                if fill and D(fill['quantity'])-D(fill['cost']) >= loss:
                    return amount
                amount += CENT
            break
    return None


def group_keys(book, moves, side, remaining, level):
    p = D(book['asks'][0][0])
    price = '<0.30' if p < D('.30') else '0.30–<0.40' if p < D('.40') else '0.40–0.50'
    time = '≤60秒' if remaining <= 60 else '>60–120秒' if remaining <= 120 else '>120秒'
    for seconds in (1,3,5):
        move = moves.get(f'move{seconds}', '缺测')
        for field in ('全部', side, price, time, f'第{level}档', f'{price} · {time}'):
            yield f'{seconds}|{field}|{move}'


class Path(InventoryEngine):
    """Use the frozen execution, settlement, gap and reset methods without a journal."""
    account_namespace = 'lab'
    stop_after_failure = True

    def __init__(self, spec, plan, seconds=0, start=1, saved=None):
        self.specs = {spec['id']: spec}
        self.plan, self.seconds, self.start = plan, seconds, start
        self.baseline = plan == BASE and not seconds
        self.candle = 'group' in spec and 'signal' in spec
        self.a = saved or self._new_account(spec, 'martin11', 0)
        if not saved:
            self.a.update(filtered=0, missing=0, repeated=False, groups={}, capacity={}, tags=[],
                          intents=0, resizes=0, metered=0, differing=0)
        self.accounts = {'lab': self.a}
        self.coverage, self.reasons = {'gaps': 0}, {}

    def _finish_chain(self, a, kind):
        super()._finish_chain(a, kind)
        a['repeated'] = False

    def _event(self, kind, now, account=None, **details):
        if not self.baseline or kind not in ('FILLED', 'SETTLED'):
            return
        for key in self.a['tags']:
            item = self.a['groups'][key]
            if kind == 'FILLED':
                item[1] += 1
            else:
                item[2] += 1
                item[3] += int(details['won'])
                item[4] = str(D(item[4]) + D(details['pnl']))

    def _size(self, levels, cap):
        a = self.a
        step = a['step']
        if not step:
            return D(1)
        if self.plan == '动态回本':
            return budget_for_loss(levels, -D(a['cyclePnl']), cap)
        if self.plan == '能回本才重复4':
            if step == 3:
                fill = buy_budget(levels, D(4), cap)
                if fill and D(fill['quantity'])-D(fill['cost']) >= -D(a['cyclePnl']):
                    return D(4)
            if a['repeated']:
                return D(STANDARD[step-1])
        return D(PLANS[self.plan][step])

    def apply(self, frame, spec, signal, probes, labels, gap, changed, quotes):
        a, t, m = self.a, frame['t'], frame['m']
        if a['stopped']:
            return
        if gap:
            self._gap(t)
        if changed:
            a['attempted'] = []
        if a['position']:
            self.labels = labels
            self._settle(a, t)
            if a['stopped']:
                return
        if a['pending']:
            if self.candle and m and t >= m['endUs']-60*SECOND:
                self._no_fill(a, t, '末60秒')
            elif t >= a['pending']['dueUs']:
                sync = {'status':'synced' if frame['synced'] else 'unknown'}
                if self.baseline:
                    self._capacity(frame, spec)
                self._execute(a, m, frame['books'], {'timeSync':sync}, t)
                if a['position'] and self.plan == '能回本才重复4' and a['step'] == 3:
                    a['repeated'] = D(a['position']['budget']) == 4
        if not frame['grid'] or not m or not frame['synced']:
            return
        remaining = (m['endUs']-t)/SECOND
        if self.candle:
            t121.expire_window(a, t)
            if not t121.entry_time(m, t):
                return
        elif not spec['minRemaining'] <= remaining <= spec['maxRemaining'] or remaining <= 0:
            return
        else:
            t121.expire_window(a, t)
        if signal and a['seenTrigger'] != m['marketId']:
            a['seenTrigger'] = m['marketId']
            t121.open_window(a, signal, spec.get('horizon', 1), m['startUs'])
        if a['position'] or a['pending'] or t < a['availableUs']:
            return
        side = a['window']['side'] if a['window'] else probes
        if not side or side in a['attempted']:
            return
        if self.plan != '动态回本' and self.plan != '能回本才重复4' and D(a['cash']) < PLANS[self.plan][a['step']]:
            self._finish_chain(a, 'stop')
            a.update(stopped=True, stopReason='余额不足')
            return
        book = frame['books'].get(side)
        cap = t121.CAP if self.candle else price_cap(spec)
        if side not in quotes:
            quotes[side] = book_allowed({'askMin':0, 'strictCap':True} if self.candle else spec, book, t)
        if not quotes[side]:
            return
        def quote(budget):
            key = (side, budget)
            if key not in quotes:
                quotes[key] = buy_budget(book['asks'], budget, cap)
            return quotes[key]
        if not self.candle and not quote(D(1)):
            return
        amount = self._size(book['asks'], cap)
        fill = quote(amount) if amount else None
        if self.candle and not fill:
            return  # T121 waits for current-size depth, not the initial 1U probe.
        a['attempted'].append(side)
        moves = frame.get('moves', {}).get(side, {})
        if self.seconds and a['step']+1 >= self.start:
            delta = moves.get(f'delta{self.seconds}')
            if delta is None or (self.start and delta < 100):
                a['filtered'] += 1
                a['missing'] += int(delta is None)
                return  # Reject the first qualifying opportunity; never cherry-pick a later tick.
        if amount and (amount > D(a['cash']) or amount > 1024):
            self._finish_chain(a, 'stop')
            a.update(stopped=True, stopReason='单笔超限' if amount > 1024 else '余额不足')
            return
        if self.baseline:
            a['tags'] = list(group_keys(book, moves, side, remaining, a['step']+1))
            for key in a['tags']:
                a['groups'].setdefault(key, [0,0,0,0,'0'])[0] += 1
            meta = frame.get('terms') or {}
            if meta.get('status') == 'ready' and meta.get('marketId') == m['marketId']:
                a['metered'] += 1
                a['differing'] += int(D(meta['rate']) != FEE or D(meta['exponent']) != 1)
        if not fill:
            a['resizes'] += 1
            a['noFills'] += 1
            return
        a['intents'] += 1
        a['pending'] = dict(market=m, side=side, budget=str(amount), cap=str(cap), decisionUs=t,
                            decisionVwap=fill['vwap'], dueUs=t+300_000)

    def _capacity(self, frame, spec):
        p = self.a['pending']
        m, t = frame['m'], frame['t']
        book = frame['books'].get(p['side'])
        if not (m and m['marketId'] == p['market']['marketId'] and frame['synced'] and fresh(book,t)
                and t-p['dueUs'] <= SECOND and t < m['endUs'] and m['endUs']-t >= spec['minRemaining']*SECOND):
            return
        for budget in STANDARD:
            counts = self.a['capacity'].setdefault(str(budget), [0,0])
            counts[0] += 1
            counts[1] += int(bool(buy_budget(book['asks'], D(budget), D(p['cap']))))

    def summary(self):
        a = self.a
        fields = ('wins losses fills noFills completedRounds completedPnl negativeWinCycles gapPnl '
                  'failurePnl stopPnl cyclePnl pnl maxDrawdown maxLossStreak maxSegmentLossStreak '
                  'stopReason maxBudget filtered missing intents resizes byOutcome fees').split()
        label = f'{self.seconds}秒正向 · 第{self.start}档起' if self.start else f'{self.seconds}秒 · 仅剔除缺测'
        return dict(name=self.plan if not self.seconds else label,
                    open=bool(a['pending'] or a['position']), **{k:a.get(k) for k in fields})


class Replay:
    def __init__(self, spec, source, fingerprint, saved=None):
        self.spec, self.source, self.fingerprint = spec, source, fingerprint
        self.window = spec.get('mode') in ('window', 'engulfing')
        self.state = saved or dict(market=None, labels={}, first=None, last=None, gaps=0,
                                   grids=0, missed=0, activations=0, fired=False, accounts=[])
        # start=0 is the completeness control, never a positive-momentum filter.
        policies = [(plan,0,1) for plan in PLANS] + [(BASE,s,n) for s in (1,3,5) for n in (0,1,5,8)]
        self.paths = [Path(spec,*p,saved=self.state['accounts'][i] if saved else None)
                      for i,p in enumerate(policies)]
        self.state['accounts'] = [p.a for p in self.paths]

    def block(self, rows):
        five = {}
        state = self.state
        for r in rows:
            if r[self.source] != self.fingerprint:
                raise ValueError('采样期间规则版本变化或未启用该批次，不能混用不同版本')
            m, t = r['m'], r['t']
            prev = state['market']
            changed = m and (not prev or prev['marketId'] != m['marketId'])
            gap = r['gap'] or (changed and prev and prev['endUs'] != m['startUs'])
            if gap and state['last'] is not None:
                state['gaps'] += 1
            if changed:
                state.update(market=m, fired=False)
            state['first'] = state['first'] or t
            state['last'] = t
            state['grids'] += int(r['grid'])
            state['missed'] = max(state['missed'], r['missed'])
            if r['labels']:
                state['labels'].update(r['labels'])
            five = r.get('five', five)
            side = probe = None
            if r['grid'] and m and r['synced']:
                if self.source == 'candle':
                    if r.get('hits') is not None:
                        state['activations'] += 1
                        sign = r['hits'].get(self.spec['group'])
                        if sign:
                            side = t121.signal_side(sign, self.spec['action'])
                elif self.window:
                    if not state['fired'] and self.spec['minRemaining'] <= (m['endUs']-t)/SECOND <= self.spec['maxRemaining']:
                        event = trigger(self.spec, m, {'five':five}, t)
                        if event:
                            side = event['side']
                            state['fired'] = True
                else:
                    probe = next((s for key,s,ok in r.get('probes',[]) if key == self.spec['id'] and ok),None)
            quotes = {}
            if r['grid'] or gap or r['labels'] or any(p.a['pending'] for p in self.paths):
                for path in self.paths:
                    path.apply(r, self.spec, side, probe, state['labels'], gap, changed, quotes)
            if r['labels']:
                held = {p.a['position']['market']['marketId'] for p in self.paths if p.a['position']}
                state['labels'] = {k:v for k,v in state['labels'].items() if k in held}

    def result(self):
        a = self.paths[0].a
        return dict(**{k:v for k,v in self.state.items() if k not in ('accounts','labels','market','fired')},
                    policies=[p.summary() for p in self.paths], groups=a['groups'], capacity=a['capacity'],
                    metered=a['metered'], differing=a['differing'])
