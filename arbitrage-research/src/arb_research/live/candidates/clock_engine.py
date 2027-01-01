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


def settle(block, plan, quotes, winner, generation, *, keep_from=None):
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
            same = old == generation or (keep_from is not None and old >= keep_from)
            step = 0 if won else (step if same else 0)+1
            # A keep block contains only martingale tracks (two per rule).
            stop = int((keep_from is not None or i % 4 < 2) and step >= 11)
            n += 1
            wins += won
        ACCOUNT.pack_into(out, i*ACCOUNT.size, n, wins, net, peak, dd, step, longest, across, generation, stop)
    return bytes(out)


def martin_block(block):
    # Copy only the two martingale columns, once per diverging interval/offset.
    width = ACCOUNT.size * 2
    return b''.join(block[i:i+width] for i in range(0,len(block),width*2)) if block else None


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
                CREATE TABLE IF NOT EXISTS keep_balances(m INTEGER, off INTEGER, data BLOB, PRIMARY KEY(m,off));
                CREATE TABLE IF NOT EXISTS fresh_mask(m INTEGER, off INTEGER, data BLOB, PRIMARY KEY(m,off));
                CREATE TABLE IF NOT EXISTS keep_plans(m INTEGER, off INTEGER, start INTEGER, codes BLOB,
                    PRIMARY KEY(m,off,start)) WITHOUT ROWID;
            ''')
            saved = self.db.execute('SELECT body FROM meta WHERE id=1').fetchone()
            self.blocks, self.rounds, self.plans = {}, {}, {}
            self.keep, self.keep_plans = {}, {}
            self.fresh = {}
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
                for m, offset, raw in self.db.execute('SELECT * FROM keep_balances'):
                    block = zlib.decompress(raw)
                    if len(block) != len(self.groups[m,offset])*2*ACCOUNT.size:
                        raise ValueError('T123 保档对照块损坏')
                    self.keep[m,offset] = block
                if len(self.keep) != self.state.get('keepBlocks',0):
                    raise ValueError('T123 保档对照缺失')
                for m, offset, raw in self.db.execute('SELECT * FROM fresh_mask'):
                    mask = zlib.decompress(raw)
                    if (m,offset) not in self.keep or len(mask)!=len(self.groups[m,offset])*2:
                        raise ValueError('T123 新观察标识损坏')
                    self.fresh[m,offset] = mask
                if len(self.fresh) != self.state.get('freshSlots',0):
                    raise ValueError('T123 新观察标识缺失')
                for start in self.state['open']:
                    self.rounds[start] = json.loads(self.db.execute('SELECT body FROM markets WHERE start=?', (start,)).fetchone()[0])
                    self.plans[start] = {}
                    for m, off in self.slots(start):
                        row = self.db.execute('SELECT codes FROM plans WHERE m=? AND off=? AND start=?', (m,off,start)).fetchone()
                        if row:
                            self.plans[start][m,off] = array('H', zlib.decompress(row[0]))
                        other = self.db.execute('SELECT codes FROM keep_plans WHERE m=? AND off=? AND start=?', (m,off,start)).fetchone()
                        if other:
                            values = array('H', zlib.decompress(other[0]))
                            if not row or len(values)*2 != len(self.plans[start][m,off]):
                                raise ValueError('T123 保档计划损坏')
                            self.keep_plans.setdefault(start,{})[m,off] = values
            else:
                if any(self.db.execute(f'SELECT 1 FROM {t} LIMIT 1').fetchone() for t in ('balances','markets','plans')):
                    raise ValueError('T123 缺少检查点')
                self.state = dict(started=started_us, last=started_us, digest=DIGEST, generation=0,
                                  current=None, labels={}, anchor=None, revision=0)
            upgrade = 'keepFrom' not in self.state and self.state['generation']>0
            if upgrade:
                # Legacy plans contain only chosen amounts. Do not invent a
                # historical fill at a different size or revive a stopped ledger.
                for slot,block in self.blocks.items():
                    mask = bytes(int(bool(x[8] and x[9])) for i,x in enumerate(ACCOUNT.iter_unpack(block)) if i%4<2)
                    if any(mask):
                        seeded = bytearray(martin_block(block))
                        for i,watch in enumerate(mask):
                            if watch:
                                ACCOUNT.pack_into(seeded,i*ACCOUNT.size,*ZERO)
                        self.fresh[slot] = mask
                        self.keep[slot] = bytes(seeded)
            self.state.setdefault('keepFrom',self.state['generation'])
            self.state.setdefault('keepSince',started_us)
            self.grid = self.activation = None
            repaired = set()
            if not self.state.get('keepStopChecked'):
                for slot, block in self.keep.items():
                    corrected = None
                    for i, x in enumerate(ACCOUNT.iter_unpack(block)):
                        if x[5] >= 11 and not x[9]:
                            if corrected is None:
                                corrected = bytearray(block)
                            ACCOUNT.pack_into(corrected, i*ACCOUNT.size, *x[:-1], 1)
                    if corrected is not None:
                        self.keep[slot] = bytes(corrected)
                        repaired.add(slot)
                self.state['keepStopChecked'] = True
            self._commit(set(), set(), repaired, upgrade=upgrade)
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

    def _commit(self, dirty, changed_plans, changed_blocks, *, upgrade=False):
        s = self.state
        s.update(open=[t for t,r in self.rounds.items() if not r.get('settled')], blocks=len(self.blocks),keepBlocks=len(self.keep))
        if changed_blocks:
            s['revision'] += 1
        with self.db:
            if upgrade:
                s['freshSlots'] = len(self.fresh)
                for slot,mask in self.fresh.items():
                    self.db.execute('INSERT INTO fresh_mask VALUES (?,?,?)',(*slot,zlib.compress(mask,1)))
                    self.db.execute('INSERT INTO keep_balances VALUES (?,?,?)',(*slot,zlib.compress(self.keep[slot],1)))
            for slot in changed_blocks:
                self.db.execute('REPLACE INTO balances VALUES (?,?,?)', (*slot,zlib.compress(self.blocks[slot], 1)))
                if slot in self.keep:
                    self.db.execute('REPLACE INTO keep_balances VALUES (?,?,?)', (*slot,zlib.compress(self.keep[slot],1)))
            for start in changed_plans:
                self.db.executemany('REPLACE INTO plans VALUES (?,?,?,?)',
                    ((*slot,start,zlib.compress(plan, 1)) for slot, plan in self.plans[start].items()))
                self.db.executemany('REPLACE INTO keep_plans VALUES (?,?,?,?)',
                    ((*slot,start,zlib.compress(plan,1)) for slot,plan in self.keep_plans.get(start,{}).items()))
            for start in dirty:
                self.db.execute('REPLACE INTO markets VALUES (?,?)', (start, encode(self.rounds[start])))
            self.db.execute('REPLACE INTO meta VALUES (1,?)', (encode(s),))
        for start in tuple(self.rounds):
            if self.rounds[start].get('settled'):
                del self.rounds[start], self.plans[start]
                self.keep_plans.pop(start,None)
        self.snapshot = (dict(s,keep=self.keep.copy()), self.blocks.copy())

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
            held = [(p[slot], self.rounds[t]['quotes'],self.keep_plans.get(t,{}).get(slot)) for t,p in self.plans.items()
                    if t != start and slot in p and not self.rounds[t].get('settled')]
            block = self.blocks.get(slot)
            floor = self.state['keepFrom']
            generation = self.state['generation']
            other = self.keep_plans.get(start,{}).get(slot)
            alt = self.keep.get(slot)
            watch = self.fresh.get(slot)
            if other is None and (alt or (generation > floor and block and any(
                    x[5] and floor <= x[8] < generation and not x[9]
                    for i,x in enumerate(ACCOUNT.iter_unpack(block)) if i%4 < 2))):
                # If a late settlement caused a fork within this market, inherit
                # its already-issued intents rather than submitting them again.
                other = array('H',(code for i,code in enumerate(plan) if i%4 < 2))
                self.keep_plans.setdefault(start,{})[slot] = other
            for j, (ref, mode, word, _) in enumerate(rules):
                if refs[ref] is None:
                    continue
                for col in range(6 if other is not None else 4):
                    keep = col >= 4
                    track = col % 4
                    base = j*4+track
                    i = j*2+track if keep else base
                    if keep and watch and watch[i] and start < self.state['keepSince']:
                        continue
                    target = other if keep else plan
                    if target[i] or (held and any(code==1 or 'fill' in qs[code] for h,qs,k in held
                            for code in (k[i] if keep and k is not None else h[base],))):
                        continue
                    stats = account(alt,i) if keep and alt else account(block,base)
                    n, _, pnl, _, _, step, _, _, gen, stopped = stats
                    if stopped:
                        continue
                    if gen != generation and not (keep and gen >= floor):
                        step = 0
                    idx = (phase, n, step)[mode] % len(word)
                    side = SIDES[refs[ref] == (word[idx]=='A')]
                    budget = 1 << step if track < 2 else 1
                    if 2047+pnl+1e-9 < budget:
                        target[i] = 1
                        continue
                    key = (side, budget, 1000 if track%2 else 300)
                    if key not in lookup:
                        lookup[key] = len(quotes)
                        quotes.append(dict(side=side, budget=budget, delay=key[2], eligible=now,
                                           generation=self.state['generation']))
                    target[i] = lookup[key]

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
                    control = self.keep_plans.get(t,{}).get(slot)
                    if control is None and slot in self.keep:
                        # Outstanding pre-upgrade intents still settle once for
                        # unchanged accounts sharing a block with fresh observers.
                        control = array('H',(code for i,code in enumerate(plan) if i%4<2))
                    if any(plan) or (control is not None and any(control)):
                        if control is not None:
                            base = self.keep.get(slot) or martin_block(self.blocks.get(slot))
                            self.keep[slot] = settle(base,control,r['quotes'],r['label']['winner'],r['generation'],
                                                     keep_from=s['keepFrom'])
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
