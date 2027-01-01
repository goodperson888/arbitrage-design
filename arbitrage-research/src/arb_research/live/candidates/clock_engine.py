"""T123: one shared quote per eligible cohort, packed independent accounts.

A slot is (interval, offset). A plan stores just one quote index per account;
settled plans double as the history index. No per-account tick/JSON journal.
Only the worker touches mutable plans. Readers get committed immutable blocks.
"""
from array import array
from decimal import Decimal
import json
from queue import Queue, Full
import sqlite3
from struct import Struct
import threading
import zlib

from ...platform_io import exclusive_lock
from ...portable_strategy.liquidity import buy_budget, fresh
from ...portable_strategy.t121 import CAP, SECOND, MINUTE, ROUND, CandleBuffer, is_gap
from .clock_rules import catalogue, DIGEST

# settled, wins, net, peak, max DD, segment streak, max across, across, generation, stopped
ACCOUNT = Struct('<IIdddIIIII')
ZERO = (0, 0, 0., 0., 0., 0, 0, 0, 0, 0)
SIDES = ('DOWN', 'UP')


def account(block, i):
    return ACCOUNT.unpack_from(block, i * ACCOUNT.size) if block else ZERO


def encode(body):
    return json.dumps(body, separators=(',', ':'), allow_nan=False)


def settle(block, plan, quotes, winner, generation):
    out = bytearray(block or bytes(len(plan)*ACCOUNT.size))
    for i, code in enumerate(plan):
        if not code:
            continue
        q = quotes[code]
        if code != 1 and 'fill' not in q:
            continue
        n, wins, net, peak, dd, step, longest, across, old, stop = account(block, i)
        if code == 1:
            stop = 2
        else:
            f = q['fill']
            won = q['side'] == winner
            net = round(net + (float(f['quantity']) if won else 0) - float(f['cost']), 10)
            peak = max(peak, net)
            dd = max(dd, peak-net)
            across = 0 if won else across+1
            longest = max(longest, across)
            step = 0 if won else (step if old == generation else 0)+1
            stop = int(i % 4 < 2 and step >= 11)
            n += 1
            wins += won
        ACCOUNT.pack_into(out, i*ACCOUNT.size, n, wins, net, peak, dd, step, longest, across, generation, stop)
    return bytes(out)


class ClockEngine:
    def __init__(self, directory, started_us):
        self.path = directory.absolute()/'paper.sqlite3'
        if directory.is_symlink() or self.path.is_symlink():
            raise ValueError('T123 账本路径不能是链接')
        directory.mkdir(parents=True, exist_ok=True)
        self.groups = catalogue()
        self.intervals = sorted({m for m, _ in self.groups})
        self.candles = CandleBuffer()
        self.lockfile = exclusive_lock(directory/'writer.lock')
        self.failure = None
        self.queue = Queue(maxsize=128)
        self.db = None
        try:
            self.db = sqlite3.connect(self.path, check_same_thread=False)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY, body TEXT);
                CREATE TABLE IF NOT EXISTS markets(start INTEGER PRIMARY KEY, body TEXT);
                CREATE TABLE IF NOT EXISTS plans(m INTEGER, off INTEGER, start INTEGER, codes BLOB,
                    PRIMARY KEY(m,off,start)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS balances(m INTEGER, off INTEGER, data BLOB, PRIMARY KEY(m,off));
            ''')
            saved = self.db.execute('SELECT body FROM meta WHERE id=1').fetchone()
            self.blocks, self.rounds, self.plans = {}, {}, {}
            if saved:
                self.state = json.loads(saved[0])
                if self.state['digest'] != DIGEST:
                    raise ValueError('T123 清单版本不符，保留原账本')
                for m, offset, raw in self.db.execute('SELECT * FROM balances'):
                    block = zlib.decompress(raw)
                    if len(block) != len(self.groups[m, offset])*4*ACCOUNT.size:
                        raise ValueError('T123 账户块不完整')
                    self.blocks[m, offset] = block
                if len(self.blocks) != self.state['blocks']:
                    raise ValueError('T123 账户块缺失')
                for start in self.state['open']:
                    self.rounds[start] = json.loads(self.db.execute('SELECT body FROM markets WHERE start=?', (start,)).fetchone()[0])
                    self.plans[start] = {}
                    for m, off in self.slots(start):
                        row = self.db.execute('SELECT codes FROM plans WHERE m=? AND off=? AND start=?', (m,off,start)).fetchone()
                        if row:
                            self.plans[start][m,off] = array('H', zlib.decompress(row[0]))
            else:
                if any(self.db.execute(f'SELECT 1 FROM {t} LIMIT 1').fetchone() for t in ('balances','markets','plans')):
                    raise ValueError('T123 缺少检查点')
                self.state = dict(started=started_us, last=started_us, digest=DIGEST, generation=0,
                                  current=None, labels={}, anchor=None, revision=0)
            self.grid = self.activation = None
            self._commit(set(), set(), set())
            self.worker = threading.Thread(target=self._run, daemon=True, name='t123-paper')
            self.worker.start()
        except BaseException:
            if self.db is not None:
                self.db.close()
            self.lockfile.close()
            raise

    def slots(self, start):
        minute = start//MINUTE + 480
        return [(m, minute%m) for m in self.intervals if (m, minute%m) in self.groups]

    def tick(self, market, books, feed, labels, now):
        if self.failure:
            raise RuntimeError(self.failure)
        try:
            self.queue.put_nowait((market, books, feed.get('timeSync',{}).get('status')=='synced', labels, now))
        except Full:
            self.failure = 'T123 处理积压，已暂停，检查磁盘和 CPU'
            raise RuntimeError(self.failure)

    def _run(self):
        while True:
            job = self.queue.get()
            try:
                if job is None:
                    return
                if not self.failure:
                    self._advance(*job)
            except Exception as exc:
                self.failure = f'{type(exc).__name__}: {exc}'
            finally:
                self.queue.task_done()

    def close(self):
        if self.db is None:
            return
        self.queue.put(None)
        self.worker.join()
        self.db.close()
        self.db = None
        self.lockfile.close()

    def open_markets(self):
        return [r['market'] for r in self.rounds.values()]

    def _commit(self, dirty, changed_plans, changed_blocks):
        s = self.state
        s.update(open=[t for t,r in self.rounds.items() if not r.get('settled')], blocks=len(self.blocks))
        if changed_blocks:
            s['revision'] += 1
        with self.db:
            for slot in changed_blocks:
                self.db.execute('REPLACE INTO balances VALUES (?,?,?)', (*slot,zlib.compress(self.blocks[slot], 1)))
            for start in changed_plans:
                self.db.executemany('REPLACE INTO plans VALUES (?,?,?,?)',
                    ((*slot,start,zlib.compress(plan, 1)) for slot, plan in self.plans[start].items()))
            for start in dirty:
                self.db.execute('REPLACE INTO markets VALUES (?,?)', (start, encode(self.rounds[start])))
            self.db.execute('REPLACE INTO meta VALUES (1,?)', (encode(s),))
        for start in tuple(self.rounds):
            if self.rounds[start].get('settled'):
                del self.rounds[start], self.plans[start]
        self.snapshot = (dict(s), self.blocks.copy())

    def _ref(self, start, lag, poly, now):
        prev = start-lag*MINUTE
        if poly:
            label = self.state['labels'].get(str(prev))
            return label['winner'] == 'UP' if label and label['receivedUs'] <= now else None
        with self.candles.lock:
            bars = [self.candles.minutes.get(prev+j*MINUTE) for j in range(5)]
        if not all(bars) or now < max(prev+ROUND+SECOND, max(b['received'] for b in bars)):
            return None
        first, last = bars[0]['open'], bars[-1]['close']
        return last > first if first != last else None

    def _activate(self, start, now):
        r = self.rounds[start]
        quotes, lookup = r['quotes'], {}
        for slot in self.slots(start):
            m, off = slot
            refs = (True, self._ref(start,5,False,now), self._ref(start,m,False,now),
                    self._ref(start,5,True,now), self._ref(start,m,True,now))
            anchor = self.state['anchor']//MINUTE + 480
            phase = (start//MINUTE+480 - anchor - (off-anchor)%m)//m
            rules = self.groups[slot]
            plan = self.plans[start].setdefault(slot, array('H',[0])*(4*len(rules)))
            held = [(p[slot], self.rounds[t]['quotes']) for t,p in self.plans.items()
                    if t != start and slot in p and not self.rounds[t].get('settled')]
            block = self.blocks.get(slot)
            for j, (ref, mode, word, _) in enumerate(rules):
                if refs[ref] is None:
                    continue
                for track in range(4):
                    i = j*4+track
                    if plan[i] or (held and any(h[i] == 1 or 'fill' in qs[h[i]] for h,qs in held)):
                        continue
                    n, _, pnl, _, _, step, _, _, gen, stopped = account(block, i)
                    if stopped:
                        continue
                    if gen != self.state['generation']:
                        step = 0
                    idx = (phase, n, step)[mode] % len(word)
                    side = SIDES[refs[ref] == (word[idx]=='A')]
                    budget = 1 << step if track < 2 else 1
                    if 2047+pnl+1e-9 < budget:
                        plan[i] = 1
                        continue
                    key = (side, budget, 1000 if track%2 else 300)
                    if key not in lookup:
                        lookup[key] = len(quotes)
                        quotes.append(dict(side=side, budget=budget, delay=key[2], eligible=now,
                                           generation=self.state['generation']))
                    plan[i] = lookup[key]

    def _advance(self, market, books, synced, labels, now):
        s = self.state
        if now < s['last']:
            return
        current = s['current']
        start = market['startUs'] if market else None
        if start is not None and (start % ROUND or market['endUs'] != start+ROUND or
                                  not start <= now < start+ROUND or (current is not None and start < current)):
            start = None
        changed = start is not None and current != start
        gap = is_gap(s['last'], now, changed, current+ROUND if current is not None else None, start)
        periodic = now//(5*SECOND) != s['last']//(5*SECOND)
        dirty, plans, balances = set(), set(), set()
        s['last'] = now
        if gap:
            s['generation'] += 1
        if changed:
            s['current'] = start
            if s['anchor'] is None:
                s['anchor'] = start
            self.rounds[start] = dict(market=market, quotes=[{}, {'reason':'余额不足'}], generation=s['generation'])
            self.plans[start] = {}
            dirty.add(start)
            self.activation = None
            s['labels'] = {k:v for k,v in s['labels'].items() if int(k)>=start-120*MINUTE}
        if start is not None and market['marketId'] != self.rounds[start]['market']['marketId']:
            raise ValueError('同一时隙的市场身份变化，已暂停 T123')
        for t, r in self.rounds.items():
            label = labels.get(r['market']['marketId'])
            if label and label['winner'] in SIDES:
                s['labels'][str(t)] = r['label'] = label
                dirty.add(t)
            if t != start or gap or now >= t + 240*SECOND:
                for q in r['quotes'][2:]:
                    if 'reason' not in q and 'fill' not in q and ('due' in q or now >= t+240*SECOND):
                        q['reason'] = '行情中断' if gap or start is None else '入场已截止'
                        dirty.add(t)
            if 'label' in r and now >= max(t+360*SECOND, r['label']['receivedUs']):
                for slot, plan in self.plans[t].items():
                    if any(plan):
                        self.blocks[slot] = settle(self.blocks.get(slot),plan,r['quotes'],r['label']['winner'],r['generation'])
                        balances.add(slot)
                r['settled'] = now
                dirty.add(t)
                self.activation = None
        if start is not None and now < start+240*SECOND and self.rounds[start]['generation']==s['generation']:
            grid = now//SECOND
            decide = synced and self.grid != grid
            if decide:
                self.grid = grid
                signature = (start, self.candles.revision, len(s['labels']), now>=start+SECOND)
                if signature != self.activation:
                    self._activate(start, now)
                    self.activation = signature
                    plans.add(start)
                    dirty.add(start)
            cache = {}
            for q in self.rounds[start]['quotes'][2:]:
                if 'reason' in q or 'fill' in q:
                    continue
                due = q.get('due')
                if (due is None and not decide) or (due is not None and now < due):
                    continue
                key = q['side'], q['budget']
                book = books.get(q['side'])
                if key not in cache:
                    cache[key] = buy_budget(book['asks'], Decimal(q['budget']), CAP) if synced and fresh(book,now) else None
                fill = cache[key]
                if due is None:
                    if not fill:
                        continue
                    q.update(decision=now, due=now+q['delay']*1000, decisionVwap=fill['vwap'])
                elif now-due > SECOND or not fill:
                    q.update(reason='调度超时' if now-due > SECOND else '校时、盘口或整单深度不满足', execution=now)
                else:
                    q.update(fill=fill, execution=now)
                dirty.add(start)
        if periodic or dirty or gap:
            self._commit(dirty, plans, balances)
