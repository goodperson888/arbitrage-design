"""Read a single T121 account from its compact paper ledger, never the trading engine's live state."""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from decimal import Decimal, localcontext
from functools import lru_cache
import json
import sqlite3
import time

from ...portable_strategy import t121_bundle
from ..candidates.candle_signals import BATCH, RULES, ROUND, SECOND
from ..candidates.candle_view import live_compatible
from .follow import valid
from .matcher import number
from .order_evidence import MOVES


@lru_cache(maxsize=937)
def _identity(uid):
    # contentHash includes createdAt. Check the stable definition and runtime instead.
    b = t121_bundle.build_bundle(uid)
    return b['provenance'], b['definitionHash'], b['runtime']['sourceHash']


def check_bundle(bundle):
    if bundle['sizing']['mode'] != 'martin11':
        return 'T121 仅支持 11 级倍投，此金额模式不配对'
    try:
        origin, definition, runtime = _identity(bundle['strategy']['id'])
    except ValueError:
        return 'T121 策略 ID 不在本机冻结清单中，仅展示客户记录'
    if any(bundle['provenance'].get(k) != v for k, v in origin.items()):
        return 'T121 纸上账户或批次指纹无法核对，仅展示客户记录'
    if bundle.get('definitionHash') != definition or bundle['runtime'].get('sourceHash') != runtime:
        return 'T121 策略定义或核心指纹不符或缺失，仅展示客户记录'
    return ''


def _market(slug, at):
    if type(at) is not int or not 0 < at < 2**53:
        raise ValueError()
    start = at//ROUND * ROUND
    if slug != f'btc-updown-5m-{start//SECOND}':
        raise ValueError()
    return dict(marketId=slug, slug=slug, startUs=start, endUs=start+ROUND)


def _settled(body):
    # CandleEngine persists executionUs as `at` and actualDelayMs, NOT the
    # decision time. SQLite events.at_us is the later settlement time.
    execution = body['at']
    market = _market(body['marketId'], execution)
    delay = number(body.get('delay'))
    if delay is None or not 0 <= delay < ROUND//1000 or delay*1000 != int(delay*1000):
        raise ValueError()
    decision = execution - int(delay*1000)
    if decision < market['startUs']:
        raise ValueError()
    p = dict(market=market, side=body['side'], decisionUs=decision, executionUs=execution,
             budget=body['budget'], vwap=body['vwap'], cost=body['cost'], fee=body['fee'])
    # Compact settlements don't store quantity. Only accept the unique 0.01
    # share grid point reproducing principal at Decimal rounding precision.
    cost, fee, vwap = (number(p[k]) for k in ('cost','fee','vwap'))
    if None not in (cost,fee,vwap) and 0 <= fee < cost and 0 < vwap <= 1:
        with localcontext() as ctx:
            ctx.prec = 48
            qty = ((cost-fee)/vwap).quantize(Decimal(RULES['quantityStep']))
            if qty > 0 and abs(qty*vwap-(cost-fee)) < min(Decimal('1e-20'), vwap/1000):
                p['quantity'] = str(qty)
    return p


_ISSUES = ('NO_FILL','BANKROLL_STOP','FAILURE_STOP','DATA_GAP')
_REASONS = ('已到末60秒','执行调度超过1秒','余额不足','执行时已超过入场截止','执行时校时不可用','执行时盘口缺失或超过2秒',
            '执行时限价内深度不足完整预算','数据中断，取消待执行单','数据中断','市场切换')


class CandleRead:
    """One read transaction and one rule. No path or query supplied by an import."""
    def __init__(self, spans, lower, upper):
        self.spans = spans
        self.starts = [s['fromUs'] for s in spans]
        self.lower, self.upper = lower or self.starts[0], upper or spans[-1]['toUs']
        self.events = []
        self.issues = defaultdict(list)
        self.coverage = dict(available=False, skipped=0, unattributedIssues=0, limited=False)

    def _segment(self, at):
        if at is None or not self.lower <= at < self.upper:
            return None
        i = bisect_right(self.starts,at)-1
        return i if i >= 0 and at < self.spans[i]['toUs'] else None

    def _add(self, account, p, level, settlement=None):
        at = p['decisionUs']
        m = p['market']
        market = _market(m['marketId'], at)
        if (p['side'] not in ('UP','DOWN') or type(level) is not int or not 1 <= level <= 11 or
                m['startUs'] != market['startUs'] or m['endUs'] != market['endUs'] or
                number(p['budget']) != 1 << (level-1)):
            raise ValueError()
        if self._segment(at) is None:
            return
        if not self.coverage['startedUs'] <= at <= self.coverage['lastTickUs']:
            raise ValueError()
        filled = p.get('executionUs') is not None
        position = {k:p[k] for k in ('side','decisionUs','budget','executionUs','quantity','vwap','fee','cost') if k in p}
        position['market'] = market
        acct = dict(rule=account['rule'], sizing=account['sizing'], step=level-1)
        acct['position' if filled else 'pending'] = position
        base = dict(accountId=account['id'],fingerprint=t121_bundle.FINGERPRINT,account=acct,
                    _initialCapital=RULES['capital'],marketId=market['slug'],side=p['side'])
        # Pending snapshots may still have the actual window. Old compact
        # settlements do not; do not infer it from level, losses or H suffix.
        features = p.get('features')
        window = features.get('window') if isinstance(features,dict) else None
        if isinstance(window,dict) and window.get('side') == p['side']:
            first, end, start = window.get('targetStartUs'), window.get('expiresUs'), market['startUs']
            if valid(first) and first <= start and (start-first)%ROUND == 0:
                info = dict(version=1,windowStartUs=first,roundIndex=1+(start-first)//ROUND)
                if end == 2**63-1:
                    info['horizon'] = 0
                elif valid(end) and end > start and (end-first)%ROUND == 0:
                    info.update(windowEndUs=end,horizon=(end-first)//ROUND)
                if 'horizon' in info:
                    base['comparisonContext'] = dict(follow=info)
        self.events.append(dict(base,type='FILLED' if filled else 'ATTEMPT'))
        if settlement:
            moves = settlement.get('moves') or {}
            selected = {k:moves[k] for k in ('move1','move3','move5') if isinstance(moves,dict) and moves.get(k) in MOVES}
            self.events.append(dict(base,type='SETTLED',pnl=settlement.get('pnl'),**selected))

    def _read_db(self, db, uid):
        db.execute('BEGIN')
        state = json.loads(db.execute('SELECT body FROM checkpoint WHERE id=1').fetchone()[0])
        account = json.loads(db.execute('SELECT body FROM balances WHERE rule=?',(uid,)).fetchone()[0])
        if (state['digest'] != t121_bundle.FINGERPRINT or account['id'] != _identity(uid)[0]['accountId'] or
                account['rule'] != uid or account['sizing'] != 'martin11' or
                not all(type(state[k]) is int and 0 < state[k] < 2**53 for k in ('start','tick'))):
            raise ValueError()
        self.coverage.update(available=True, startedUs=state['start'], lastTickUs=state['tick'])
        self.coverage['overlap'] = any(max(self.lower,s['fromUs'],state['start']) < min(self.upper,s['toUs'],state['tick']+1)
                                       for s in self.spans)
        if not self.coverage['overlap']:
            return
        # `by_rule(rule,kind,seq)` keeps the other 936 accounts off this path.
        # A first read is bounded even when the ledger spans years.
        deadline, remaining = time.monotonic()+3, 16*1024**2
        for kind in ('SETTLED','ISSUE'):
            # A settlement may arrive well past the end of the selected date;
            # the lower bound is safe, but an upper SQL cutoff would lose it.
            cursor = db.execute('''SELECT body FROM events WHERE rule=? AND kind=? AND at_us>=?
                                   ORDER BY seq DESC LIMIT 20001''', (uid,kind,max(self.lower,self.starts[0])))
            for i,(text,) in enumerate(cursor):
                remaining -= len(text)
                if i >= 20000 or remaining < 0 or time.monotonic() > deadline:
                    self.coverage['limited'] = True
                    break
                try:
                    body = json.loads(text)
                    if kind == 'SETTLED':
                        self._add(account, _settled(body), body['level'], body)
                    elif body['kind'] in _ISSUES and self._segment(body['at']) is not None:
                        slug = _market(body['market'], body['at'])['slug']
                        if len(self.issues[slug]) < 8:
                            reason = body.get('reason')
                            self.issues[slug].append(dict(atUs=body['at'],kind=body['kind'],
                                reason=reason if reason in _REASONS else None))
                except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
                    # A reconnect or failure stop can legitimately record the
                    # *previous* market ID. Never move it to the new market.
                    self.coverage['skipped' if kind == 'SETTLED' else 'unattributedIssues'] += 1
        current = account.get('position') or account.get('pending')
        if current:
            self._add(account,current,account['step']+1)

    def read(self, manager, uid, warnings):
        engine = getattr(manager,'candle',None)
        if not engine:
            warnings.append('本机未加载 T121 纸上账本。请在运行同期 T121 的纸上电脑查看或导入；仍可导出客户记录。')
            return
        try:
            if (not live_compatible(engine,uid) or engine.path.is_symlink() or engine.path.parent.is_symlink()):
                raise ValueError()
            with closing(sqlite3.connect(engine.path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
                self._read_db(db,uid)
        except (sqlite3.Error,OSError,KeyError,TypeError,AttributeError,ValueError,ArithmeticError,IndexError):
            self.events.clear()
            self.issues.clear()
            self.coverage = dict(available=False)
            warnings.append('本机 T121 账本暂不可读或账户、批次指纹不一致。未自动配对，仍可导出客户记录。')
            return
        if self.coverage['limited']:
            warnings.append('本次 T121 读取达到限额，未核实部分不推断为漏单。')
        if self.coverage['skipped']:
            warnings.append(f"本次读取的 T121 结算中有 {self.coverage['skipped']} 条缺少可靠时间、场次或档位，未用于配对。")
        if not self.coverage['overlap']:
            warnings.append('当前客户时段与本机 T121 账本起止时间没有交集，仅展示客户记录。')
        elif not self.events:
            warnings.append('本机 T121 在所选客户覆盖时段未找到可核对的纸上订单；不能据此判定没有信号。')

    def annotate(self, rows):
        # Issues have no direction in historical T121 ledgers. Display only as
        # same-market context; never pair these as a rejection or an order.
        by_market = defaultdict(list)
        for row in rows:
            p = row.get('paper') or {}
            if p.get('status') == 'settled':
                p.update(decisionDerived=True, quantityDerived=p.get('quantity') is not None)
            if p.get('executionUs') and p.get('decisionUs'):
                p['actualDelayMs'] = (p['executionUs']-p['decisionUs'])/1000
            when = (row.get('live') or p).get('decisionUs')
            segment = self._segment(when)
            if row['status'] == 'ambiguous' or segment is None:
                continue
            by_market[row['slug'],segment].append(row)
            row['paperIssues'] = [v for v in self.issues.get(row['slug'],()) if self._segment(v['atUs']) == segment]
        for group in by_market.values():
            if (len(group) == 2 and group[0]['side'] != group[1]['side'] and
                    sum(bool(r['paper']) for r in group) == sum(bool(r['live']) for r in group) == 1):
                for row in group:
                    row['oppositeOrder'] = True
                    row['notes'].append('同场两侧订单方向相反，分两行展示，不合并计算收益差。')
