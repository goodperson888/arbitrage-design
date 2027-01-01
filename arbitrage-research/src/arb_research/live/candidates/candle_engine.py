"""One T121 feed, one signal pass per market, independent paper balances."""
import json
import sqlite3
import threading
from uuid import uuid4
from decimal import Decimal as D

from ...platform_io import exclusive_lock
from ...portable_strategy import t121
from ...portable_strategy.liquidity import buy_budget
from .inventory import InventoryEngine
from . import gap_paths
from ..entry_motion import AskTrail
from .candle_signals import BATCH, SECOND, CandleBuffer, catalogue, match

CAP = t121.CAP


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',',':'), allow_nan=False)


class CandleEngine(InventoryEngine):
    """Use InventoryEngine's account, execution, settlement and 11-loss policy.

    Storage is independent: update changed accounts and append compact outcomes
    in one transaction. Public readers only see committed summaries.
    """
    def __init__(self, directory, started_us):
        self.groups, self.specs, self.fingerprint = catalogue()
        self.account_namespace = 'paper-batch-v1:'+BATCH
        self.stop_after_failure = True
        self.lock = threading.RLock()
        self.closed = False
        self.failure = None
        self.candles = CandleBuffer()
        self.reasons, self.labels, self.quotes = {}, {}, {}
        self.dirty, self.events = set(), []
        self.revision = 0
        self.session = uuid4().hex
        self.ask_trail, self.moves, self.intent_moves = AskTrail(), {}, {}
        self.last_grid = None
        self.ready_bars = 0
        self.processed = self.market_id = None
        self.started = self.last_tick = started_us
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory/'paper.sqlite3'
        if directory.is_symlink() or self.path.is_symlink():
            raise ValueError('T121 账本路径不可使用链接')
        self.writer_lock = exclusive_lock(directory/'writer.lock')
        self.db = None
        try:
            self.db = sqlite3.connect(self.path,check_same_thread=False)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS balances(rule TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS gap_keep(rule TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, rule TEXT, kind TEXT, at_us INTEGER, body TEXT);
                CREATE INDEX IF NOT EXISTS by_rule ON events(rule,kind,seq);
            ''')
            saved = self.db.execute('SELECT body FROM checkpoint WHERE id=1').fetchone()
            self.accounts = {}
            if saved:
                state = json.loads(saved[0])
                if state['digest'] != self.fingerprint:
                    raise ValueError('T121 规则指纹不匹配，保留原账户')
                self.started, self.last_tick = state['start'], state['tick']
                self.market_id, self.processed = state['market'], state['processed']
                self.last_end, self.labels = state['end'], state['labels']
                self.accounts = {k:json.loads(v) for k,v in self.db.execute('SELECT rule,body FROM balances')}
                if self.accounts.keys()!=self.specs.keys() or any(a['rule']!=k for k,a in self.accounts.items()):
                    raise ValueError('T121 账户不完整，已暂停')
            else:
                if any(self.db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in ('balances','events')):
                    raise ValueError('T121 缺少检查点')
                self.last_end = None
                for k,spec in self.specs.items():
                    a = self._new_account(spec,'martin11',started_us)
                    a.update(registered=True, levels=[0]*11, bestRound='0', lastAttempt=None)
                    self.accounts[k] = a
                self.dirty.update(self.accounts)
            self.paths = dict(self.accounts)
            for key, body in self.db.execute('SELECT rule,body FROM gap_keep'):
                b = json.loads(body)
                if key != b['rule']+'|keep' or b['rule'] not in self.accounts or 'forkUs' not in b:
                    raise ValueError('T121 断档对照不完整')
                self.paths[key] = b
            self.summary = {}
            self._commit()
            self.summary = {k:self._summary(a) for k,a in self.accounts.items()}
            self.active = {k for k,a in self.paths.items() if a['window'] or a['position'] or a['pending']}
            self.pending = {k for k,a in self.paths.items() if a['pending']}
            self.held = {k for k,a in self.paths.items() if a['position']}
        except BaseException:
            if self.db is not None:
                self.db.close()
            self.writer_lock.close()
            raise

    def _summary(self,a):
        row = {k:a[k] for k in ('wins','losses','pnl','maxDrawdown','maxLossStreak','maxSegmentLossStreak',
                              'step','noFills','stopped','fills','capLossCycles')}
        row['detailRevision'] = self.revision
        row['failureStoppedAtUs'] = a.get('failureStoppedAtUs')
        row['gapPair'] = gap_paths.projection(a,self.paths.get(a['rule']+'|keep'))
        n = a['wins']+a['losses']
        row.update(pnl=float(a['pnl']),maxDrawdown=float(a['maxDrawdown']),settledTrades=n,
                   completedPnl=a['completedPnl'], completedRounds=a['completedRounds'],
                   maxBudget=a['maxBudget'], highFills=sum(a['levels'][7:]),
                   negativeWinCycles=a['negativeWinCycles'], gapRounds=a['gapRounds'],
                   roiPct=float(a['pnl'])/20.47, maxDrawdownPct=float(a['maxDrawdown'])/20.47,
                   failures=a['capLossCycles'], balanceStatus='failure_stopped' if a.get('failureStopped') else
                   'insufficient_balance' if a['stopped'] else 'active',
                   status=a.get('stopReason') or ('等待结算' if a['position'] else '待执行' if a['pending'] else
                   '跟随'+a['window']['side'] if a['window'] else '等待信号'))
        return row

    def _commit(self):
        checkpoint = dict(start=self.started,tick=self.last_tick,market=self.market_id,end=self.last_end,
                          processed=self.processed,labels=self.labels,digest=self.fingerprint)
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO balances VALUES (?,?)',
                                ((k,encode(self.accounts[k])) for k in self.dirty if k in self.accounts))
            self.db.executemany('INSERT OR REPLACE INTO gap_keep VALUES (?,?)',
                                ((k,encode(self.paths[k])) for k in self.dirty if k not in self.accounts))
            self.db.executemany('INSERT INTO events(rule,kind,at_us,body) VALUES (?,?,?,?)',self.events)
            self.db.execute('INSERT OR REPLACE INTO checkpoint VALUES (1,?)',(encode(checkpoint),))
        if self.dirty:
            self.revision += 1
            changed = {self.paths[k]['rule'] for k in self.dirty}
            self.summary = {**self.summary, **{k:self._summary(self.accounts[k]) for k in changed}}
        self.dirty.clear()
        self.events.clear()

    def _event(self,kind,now,account,**details):
        k = account['rule']
        if 'forkUs' in account:
            self.dirty.add(k+'|keep')
            if kind=='FILLED':
                account['levels'][account['step']] += 1
            return
        self.dirty.add(k)
        if kind == 'FILLED':
            account['levels'][account['step']] += 1
            p = account['position']
            account['entry'] = dict(level=account['step']+1,budget=p['budget'],vwap=p['vwap'],cost=p['cost'],
                                    at=p['executionUs'],delay=p['actualDelayMs'],fee=p['fee'],
                                    moves=self.intent_moves.pop(k, None), before=account['cyclePnl'])
        elif kind == 'SETTLED':
            entry = account.pop('entry')
            self.events.append((k,kind,now,encode(dict(**entry,**details,total=account['pnl'],
                                                       drawdown=str(D(account['peakPnl'])-D(account['pnl'])),
                                                       streak=account['segmentLossStreak']))))
            if not details['won']:
                self.events.append((k,'LOSS',now,encode(dict(at=entry['at'],marketId=details['marketId'],
                    streak=entry['level'],side=details['side'],pnl=details['pnl']))))
        elif kind in ('NO_FILL','BANKROLL_STOP','FAILURE_STOP','DATA_GAP'):
            self.intent_moves.pop(k, None)
            self.events.append((k,'ISSUE',now,encode(dict(kind=kind,at=now,market=self.market_id,
                reason=details.get('reason') or account.get('stopReason') or '数据中断'))))

    def _finish_chain(self,a,kind):
        if kind=='win':
            a['bestRound'] = str(max(D(a['bestRound']),D(a['cyclePnl'])))
        super()._finish_chain(a,kind)

    def _execution_quote(self,book,budget,cap):
        key = (id(book),budget)
        if key not in self.quotes:
            self.quotes[key] = buy_budget(book['asks'],D(budget),CAP)
        return self.quotes[key]

    def _advance_round(self, a, won):
        outcome = t121.round_result(a['step'], won, a['gapPending'])
        if outcome['kind']:
            self._finish_chain(a, outcome['kind'])
        a['step'] = outcome['step']
        if outcome['clearWindow']:
            a['window'] = None
        # InventoryEngine publishes SETTLED before applying the 11-loss stop.

    def _interrupt(self,now):
        for key,a in self.accounts.items():
            uid = key+'|keep'
            b = self.paths.get(uid)
            if not b:
                b = gap_paths.fork(a,now)
                if b:
                    self.paths[uid] = b
                    if b['position']:
                        self.held.add(uid)
            if b and not b['stopped']:
                b['window'] = None
                if b['pending']:
                    self._no_fill(b,now,'数据中断，取消待执行单')
                if b['position']:
                    b['segmentResetPending'] = True
                else:
                    b['segmentLossStreak'] = 0
                self.dirty.add(uid)
            if t121.reset_gap(a, cancel_pending=lambda a=a: self._no_fill(a,now,'数据中断，取消待执行单'),
                              finish_chain=lambda kind, a=a: self._finish_chain(a,kind)):
                self._event('DATA_GAP',now,a)
        self.pending.clear()
        self.active = self.held.copy()

    def _activate(self,market,now):
        start = market['startUs']
        bars, ready, self.ready_bars = self.candles.history(start)
        if not bars or now < ready:
            return
        self.processed = self.market_id
        hits = match(bars,self.groups)
        # Account-independent, including groups blocked by existing positions.
        self.research_hits = (now, hits)
        for group,sign in hits.items():
            for k in self.groups[group]['versions']:
                a, spec = self.accounts[k], self.specs[k]
                side = t121.signal_side(sign, spec['action'])
                if t121.open_window(a, side, spec['horizon'], start):
                    self.active.add(k)
                    self.dirty.add(k)
                uid = k+'|keep'
                if uid in getattr(self,'paths',{}) and t121.open_window(self.paths[uid],side,spec['horizon'],start):
                    self.active.add(uid)
                    self.dirty.add(uid)

    def _decide(self,market,books,now):
        for k in self.active.copy():
            a = getattr(self,'paths',self.accounts)[k]
            kind, _ = t121.try_entry(a, market, books, now, cached_book_quote=self._execution_quote)
            if kind == 'BANKROLL_STOP':
                self._finish_chain(a, 'stop')
                self._event(kind, now, a)
                self.active.discard(k)
            elif kind == 'ATTEMPT':
                if getattr(self, 'moves', None) and k in self.accounts:
                    self.intent_moves[k] = self.moves.get(a['pending']['side'])
                self.pending.add(k)
                self.dirty.add(k)

    def tick(self,market,books,feed,labels,now):
        with self.lock:
            if self.closed or self.failure:
                return
            try:
                self._advance(market,books,feed,labels,now)
            except Exception as exc:
                self.failure = f'{type(exc).__name__}: {exc}'
                raise

    def _advance(self,market,books,feed,labels,now):
        changed = bool(market and market['marketId']!=self.market_id)
        gap = t121.is_gap(self.last_tick, now, changed, self.last_end, market['startUs'] if market else None)
        if gap:
            self._interrupt(now)
        periodic = now//(5*SECOND) != self.last_tick//(5*SECOND)
        self.last_tick = now
        if changed:
            self.market_id, self.last_end = market['marketId'],market['endUs']
            self.ready_bars = 0
        self.quotes.clear()
        if labels:
            held_ids = {self.paths[k]['position']['market']['marketId'] for k in self.held}
            self.labels.update({s:v for s,v in labels.items() if s in held_ids})
        if self.labels:
            for k in self.held.copy():
                a = self.paths[k]
                self._settle(a,now)
                if not a['position']:
                    self.held.remove(k)
                    if not a['window']:
                        self.active.discard(k)
            held_ids = {self.paths[k]['position']['market']['marketId'] for k in self.held}
            self.labels = {s:v for s,v in self.labels.items() if s in held_ids}
        for k in self.pending.copy():
            a = self.paths[k]
            if market and now >= market['endUs']-60*SECOND:
                self._no_fill(a,now,'已到末60秒')
            else:
                self._execute(a,market,books,feed,now)
            if not a['pending']:
                self.pending.remove(k)
                if a['position']:
                    self.held.add(k)
        grid = now//SECOND
        activated = False
        if market and (changed or grid!=self.last_grid):
            self.last_grid = grid
            try:
                self.moves = self.ask_trail.update(market, books, feed, now)
            except (ValueError, KeyError, TypeError, ArithmeticError, IndexError):
                self.moves = {}
            for k in self.active.copy():
                a = self.paths[k]
                if t121.expire_window(a, now):
                    self.active.remove(k)
                    self.dirty.add(k)
            if t121.entry_time(market, now) and feed.get('timeSync',{}).get('status')=='synced':
                if self.processed!=self.market_id:
                    self._activate(market,now)
                    activated = self.processed==self.market_id
                self._decide(market,books,now)
        if changed or gap or activated or self.dirty or labels or periodic:
            self._commit()

    def open_markets(self):
        return [self.paths[k][field]['market'] for keys,field in ((self.pending,'pending'),(self.held,'position')) for k in keys]

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            try:
                if not self.failure:
                    self._commit()
            finally:
                self.db.close()
                self.writer_lock.close()
