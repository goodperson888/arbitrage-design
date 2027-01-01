"""Independent paper paths. Only the decision book can influence an order size."""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

from ...portable_strategy import t121
from ...portable_strategy.liquidity import SECOND, FEE, book_allowed, buy_budget, fresh, price_cap
from ...portable_strategy.signals import trigger
from ..candidates.inventory import InventoryEngine
from ..candidates.new_methods_features import fresh as method_fresh
from .methods import RESPONSES

STANDARD = [2**n for n in range(11)]
PLANS = {'标准翻倍': STANDARD, '重复1': [1]+STANDARD[:-1],
         '重复4': STANDARD[:3]+STANDARD[2:-1], '缓升': [1,2,4,4,8,8,16,16,32,32,64],
         '动态回本': None, '能回本才重复4': STANDARD,
         '后段减速': [1,2,4,8,16,32,64,96,144,216,324]}
BASE = next(iter(PLANS))
CENT = D('.01')
WINDOWS = (1, 3, 5)
STARTS = (1, 5, 8)
TRACE_LIMIT = 11


def trace_event(a, kind, details, baseline):
    """Keep only a bounded loss example. Attribute filters on settled base trades only."""
    trace = a['trace']
    if kind == 'FILLED':
        p = a['position']
        if 'deltas' in p:  # an old checkpoint may already have an order in flight
            trace['fill'] = dict(at=p['executionUs'], market=p['market']['marketId'],
                                 side=p['side'], price=p['vwap'], level=a['step']+1,
                                 deltas=p['deltas'], segment=trace['segment'])
        return
    entry = trace.pop('fill', None)
    if not entry:
        return
    trace['count'] += 1
    trace.setdefault('first', entry['at'])
    won = details['won']
    if baseline:
        for seconds, delta in zip(WINDOWS, entry['deltas']):
            for start in STARTS:
                if entry['level'] < start:
                    continue
                tally = trace['filters'][f'{seconds}:{start}']
                tally['checked'] += 1
                if delta is None:
                    tally['missing'] += 1
                elif delta < 100:
                    tally['wins' if won else 'losses'] += 1
    if won:
        trace['current'] = []
        return
    trace['current'] = (trace['current'] + [entry])[-TRACE_LIMIT:]
    if a['lossStreak'] == a['maxLossStreak']:
        trace['longest'] = trace['current']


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

    def __init__(self, spec, plan, seconds=0, start=1, response=None, saved=None, *, gap_mode=None):
        self.keep_level = gap_mode == 'keep'
        self.specs = {spec['id']: dict(spec, gapReset=False) if self.keep_level else spec}
        self.plan, self.seconds, self.start = plan, seconds, start
        self.response = response
        self.baseline = plan == BASE and not seconds and response is None and gap_mode is None
        self.method = spec.get('mode') == 'NEW'
        self.sequence = spec.get('family') == 'T092'
        self.candle = 'group' in spec and 'signal' in spec
        self.a = saved or self._new_account(spec, 'martin11', 0)
        if (self.baseline or seconds) and 'trace' not in self.a:
            self.a['trace'] = dict(current=[], longest=[], count=0, segment=0)
            if self.baseline:
                self.a['trace']['filters'] = {f'{s}:{n}':dict(checked=0,wins=0,losses=0,missing=0)
                                              for s in WINDOWS for n in STARTS}
        if not saved:
            self.a.update(filtered=0, missing=0, repeated=False, groups={}, capacity={}, tags=[],
                          intents=0, resizes=0, metered=0, differing=0)
        self.accounts = {'lab': self.a}
        self.coverage, self.reasons = {'gaps': 0}, {}

    def _finish_chain(self, a, kind):
        super()._finish_chain(a, kind)
        a['repeated'] = False

    def _event(self, kind, now, account=None, **details):
        if kind not in ('FILLED', 'SETTLED'):
            return
        if 'trace' in self.a:
            trace_event(self.a, kind, details, self.baseline)
        if not self.baseline:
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
            if self.method:
                a.pop('methodSignal', None)
            if self.keep_level:
                # Retain losses and step, never a pre-gap signal or pending order.
                # _gap still cancels pending intents and marks held positions for
                # segment reset after official settlement, without closing the round.
                a['window'] = None
            if 'trace' in a:
                a['trace']['segment'] += 1
            self._gap(t)
        if changed:
            a['attempted'] = []
            if self.method:
                a.pop('methodSignal', None)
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
                if self.method and (t >= a['pending']['market']['endUs']-60*SECOND or
                                    not method_fresh(frame['books'].get(a['pending']['side']), t)):
                    self._no_fill(a,t,'新方法执行盘口无效或已到末60秒')
                else:
                    if self.baseline:
                        self._capacity(frame, spec)
                    self._execute(a, m, frame['books'], {'timeSync':sync}, t)
                if a['position'] and self.plan == '能回本才重复4' and a['step'] == 3:
                    a['repeated'] = D(a['position']['budget']) == 4
        if not frame['grid'] or not m or not frame['synced']:
            return
        remaining = (m['endUs']-t)/SECOND
        if self.method:
            if remaining <= 60:
                return
            if signal:
                cp = frame['methodEvent']['at']
                # The actual account's current balance/position is not evidence
                # for eligibility on another path. Check each path at signal time.
                if (a['position'] or a['pending'] or a['availableUs'] > cp
                        or a.get('methodSignal') or not cp <= t < cp+SECOND):
                    return
                a['methodSignal'] = signal
            if not self.sequence and not signal:
                return
            if not a.get('methodSignal'):
                return
            side, raw_cap, reaction = a['methodSignal']
            cap = D(raw_cap)
            decision = frame if self.sequence else frame['methodEvent']
            t = t if self.sequence else decision['at']
            remaining = (m['endUs']-t)/SECOND
            if m['marketId'] in a['attempted']:
                return
            if not self.sequence:
                a['attempted'].append(m['marketId'])
            book = decision['books'].get(side)
            if not method_fresh(book,t):
                return
        elif self.candle:
            t121.expire_window(a, t)
            if not t121.entry_time(m, t):
                return
        elif not spec['minRemaining'] <= remaining <= spec['maxRemaining'] or remaining <= 0:
            return
        else:
            t121.expire_window(a, t)
        if not self.method and signal and a['seenTrigger'] != m['marketId']:
            a['seenTrigger'] = m['marketId']
            t121.open_window(a, signal, spec.get('horizon', 1), m['startUs'])
        if a['position'] or a['pending'] or t < a['availableUs']:
            return
        if not self.method:
            side = a['window']['side'] if a['window'] else probes
            if not side or side in a['attempted']:
                return
            decision = frame
            book = frame['books'].get(side)
            cap = t121.CAP if self.candle else price_cap(spec)
        if self.plan != '动态回本' and self.plan != '能回本才重复4' and D(a['cash']) < PLANS[self.plan][a['step']]:
            self._finish_chain(a, 'stop')
            a.update(stopped=True, stopReason='余额不足')
            return
        if not self.method:
            if side not in quotes:
                quotes[side] = book_allowed({'askMin':0, 'strictCap':True} if self.candle else spec, book, t)
            if not quotes[side]:
                return
        def quote(budget):
            key = (side, budget)
            if key not in quotes:
                quotes[key] = buy_budget(book['asks'], budget, cap)
            return quotes[key]
        if not self.candle and not self.method and not quote(D(1)):
            return
        amount = self._size(book['asks'], cap)
        fill = quote(amount) if amount else None
        if (self.candle or self.sequence) and not fill:
            return  # Both wait for current-size depth, not the initial 1U probe.
        if self.sequence:
            a['attempted'].append(m['marketId'])
        elif not self.method:
            a['attempted'].append(side)
        if self.response is not None and reaction != self.response:
            a['filtered'] += 1
            a['missing'] += int(reaction is None)
            return
        moves = decision.get('moves', {}).get(side, {})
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
            a['tags'] = list(group_keys(book, moves, side, remaining, a['step']+1)) if book.get('asks') else []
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
        if 'trace' in a:
            a['pending']['deltas'] = [moves.get(f'delta{s}') for s in WINDOWS]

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
        fields = ('wins losses fills noFills completedRounds completedPnl negativeWinCycles gapPnl gapRounds capLossCycles '
                  'failurePnl stopPnl cyclePnl pnl maxDrawdown maxLossStreak maxSegmentLossStreak '
                  'stopReason maxBudget filtered missing intents resizes byOutcome fees').split()
        label = f'{self.seconds}秒正向 · 第{self.start}档起' if self.start else f'{self.seconds}秒 · 仅剔除缺测'
        name = self.plan if not self.seconds else label
        if self.response is not None:
            name = '现货响应 · '+RESPONSES[self.response]
        trace = {k:v for k,v in a.get('trace',{}).items() if k not in ('current','fill','segment')}
        return dict(name=name, trace=trace, seconds=self.seconds, start=self.start,
                    open=bool(a['pending'] or a['position']), **{k:a.get(k) for k in fields})


class Replay:
    def __init__(self, spec, source, fingerprint, saved=None, *, forward=None, gap_only=False):
        self.spec, self.source, self.fingerprint = spec, source, fingerprint
        self.window = spec.get('mode') in ('window', 'engulfing')
        self.state = saved or dict(market=None, labels={}, first=None, last=None, gaps=0,
                                   grids=0, missed=0, activations=0, fired=False, accounts=[])
        # start=0 is the completeness control, never a positive-momentum filter.
        policies = [(plan,0,1) for plan in PLANS] + [(BASE,s,n) for s in WINDOWS for n in (0,*STARTS)]
        if source == 'methods' and spec['family'] == 'T094':
            policies += [(BASE,0,1,i) for i in range(len(RESPONSES))]
        self.forward = forward
        if gap_only:
            policies = [(BASE,0,1)]
        if forward:
            # Freeze one path against a fresh standard account; never inherit a ladder.
            policies = [policies[i] for i in dict.fromkeys((0, forward['policy']))]
        renew = forward and forward.get('renew')
        self.paths = [Path(spec,*p,saved=self.state['accounts'][i] if saved else None,
                           gap_mode='keep' if renew else None)
                      for i,p in enumerate(policies)]
        self.state['accounts'] = [p.a for p in self.paths]
        self.runners = self.paths
        self.pair = None
        if not forward and spec.get('gapReset') and (self.window or source in ('candle','methods')):
            # Keep the frozen policy indices and v1 checkpoints intact. A new
            # replay shares its baseline; old caches start two matched fresh paths.
            pair = self.state.setdefault('gapTest',dict(after=self.state['last'],first=None,gaps=0,accounts=[]))
            modes = ('keep',) if pair['after'] is None else ('reset','keep')
            extra = [Path(spec,BASE,gap_mode=mode,saved=pair['accounts'][i] if pair['accounts'] else None)
                     for i,mode in enumerate(modes)]
            pair['accounts'] = [p.a for p in extra]
            self.pair = [self.paths[0],*extra] if len(extra)==1 else extra
            self.runners = self.paths + extra
        self.method_active = self._method_active() if source == 'methods' else False

    def _method_active(self):
        # A fixed checkpoint cannot re-enter. Only outstanding fills and T092
        # waiting for enough depth need subsequent ticks between signal events.
        return any(a['pending'] or (self.spec['family']=='T092' and a.get('methodSignal')
                   and not a['attempted'] and not a['stopped']) for a in (p.a for p in self.runners))

    def block(self, rows):
        five = {}
        state = self.state
        for r in rows:
            if self.forward and self.forward.get('renew') and self.paths[0].a['stopped']:
                break
            five = r.get('five', five)
            if self.forward and state['first'] is None:
                # The first block can include buffered pre-freeze observations.
                if not r['m'] or r['m']['startUs'] <= self.forward['at'] or r['t'] < r['m']['startUs']:
                    continue
            if self.source == 'methods' and not r.get('methods'):
                # Do not lose official settlements during an interruption. Invalidate
                # open intents and never carry a frozen sequence across missing evidence.
                if state['last'] is None:
                    continue
                first_missing = not state.get('interrupted')
                state['interrupted'] = True
                state['missingMethods'] = True
                if first_missing:
                    for path in self.runners:
                        path.a.pop('methodSignal', None)
                r = dict(r, grid=False, gap=first_missing, synced=False)
            elif r.get(self.source) != self.fingerprint:
                raise ValueError('采样期间规则版本变化或未启用该批次，不能混用不同版本')
            elif self.source == 'methods':
                state['interrupted'] = False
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
            side = probe = None
            if r['grid'] and m and r['synced']:
                if self.source == 'methods':
                    side = r.get('methodEvent',{}).get('signals',{}).get(self.spec['id'])
                    if side:
                        state['activations'] += 1
                elif self.source == 'candle':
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
            if self.source == 'methods':
                if not (side or gap or changed or state['labels'] or self.method_active):
                    continue
            elif not (r['grid'] or gap or r['labels'] or any(p.a['pending'] for p in self.runners)):
                continue
            runners = self.runners
            if self.pair:
                pair = state['gapTest']
                if pair['first'] is None:
                    if pair['after'] is None or (m and pair['after'] < m['startUs'] <= t):
                        pair['first'] = state['first'] if pair['after'] is None else t
                    else:
                        runners = self.paths
                elif gap:
                    pair['gaps'] += 1
            quotes = {}
            for path in runners:
                path.apply(r, self.spec, side, probe, state['labels'], gap, changed, quotes)
            if self.source == 'methods':
                self.method_active = self._method_active()
            if r['labels'] or (self.source=='methods' and state['labels']):
                held = {p.a['position']['market']['marketId'] for p in runners if p.a['position']}
                state['labels'] = {k:v for k,v in state['labels'].items() if k in held}

    def result(self):
        a = self.paths[0].a
        comparison = None
        if self.pair:
            pair = self.state['gapTest']
            comparison = dict(first=pair['first'],gaps=pair['gaps'],after=pair['after'],paths=[])
            for path, name in zip(self.pair, ('断档重置 1U','断档保留档位')):
                item = path.summary()
                item.pop('trace')
                comparison['paths'].append(dict(item,name=name))
        return dict(**{k:v for k,v in self.state.items() if k not in ('accounts','labels','market','fired','gapTest')},
                    gapTest=comparison,
                    policies=[p.summary() for p in self.paths], groups=a['groups'], capacity=a['capacity'],
                    metered=a['metered'], differing=a['differing'])
