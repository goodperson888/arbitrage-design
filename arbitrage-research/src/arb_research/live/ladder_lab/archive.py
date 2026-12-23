"""One compressed, append-only stream. No queries or disk I/O on the monitor thread."""
import json
import shutil
import sqlite3
import threading
import zlib
from queue import Empty, Queue
from uuid import uuid4

from ...portable_strategy.liquidity import SECOND
from .methods import MethodCapture

LIMIT = 512 * 1024**2
FOLDER = 'research_evidence_v1'
DB = 'frames.sqlite3'


def encode(value):
    return zlib.compress(json.dumps(value, separators=(',', ':'), ensure_ascii=False,
                                    allow_nan=False).encode(), 2)


def decode(blob):
    return json.loads(zlib.decompress(blob))


def compact(book, diagnostic):
    # Monitor has already restricted these asks to <= .50 or one outside quote.
    quality = book.get('quality') or {}
    return dict(asks=book['asks'], sourceUs=book['sourceUs'], receivedUs=book['receivedUs'],
                incident=quality.get('activeIncidentId'), rejectUs=quality.get('lastRejectTimeUs'),
                clockUncertaintyUs=book.get('clockUncertaintyUs', 0),
                askSource=diagnostic.get('sourceUs'), askReceived=diagnostic.get('receivedUs'),
                bid=diagnostic.get('bids', [])[:1], bidSource=diagnostic.get('bidSourceUs'),
                bidReceived=diagnostic.get('bidReceivedUs'), scope='through_050')


class Archive:
    def __init__(self, directory, manager=None):
        self.path = directory / FOLDER / DB
        self.methods = MethodCapture(manager)
        self.method_digest = None
        self.queue = Queue(maxsize=128)
        self.due, self.grid, self.last = [], None, None
        self.dropped = 0
        self.payload_bytes = 0
        self.last_flush = None
        self.error = None
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._write, daemon=True, name='paper-evidence')
        self.thread.start()

    def observe(self, market, books, diagnostic, feed, data, labels, now, inventory, candle):
        if self.error or self.stopping.is_set():
            return
        try:
            gap = self.last is None or not 0 <= now-self.last <= 10*SECOND
            self.last = now
            grid = now // SECOND
            decision = grid != self.grid
            self.grid = grid
            if gap:
                self.due.clear()
            execution = bool(self.due and self.due[0] <= now)
            if not (decision or execution or labels or gap):
                return
            while self.due and self.due[0] <= now:
                self.due.pop(0)
            sync = feed.get('timeSync') or {}
            row = dict(t=now, m=market, grid=decision, synced=sync.get('status') == 'synced',
                       generation=sync.get('generation'), gap=gap, labels=labels, missed=self.dropped,
                       books={k:compact(v, diagnostic.get(k, {})) for k,v in books.items()},
                       inventory=inventory.fingerprint,
                       candle=None if getattr(candle,'failure',None) else getattr(candle,'fingerprint',None))
            if decision and market:
                if row['synced'] and any(b.get('asks') for b in books.values()):
                    self.due.append(now+300_000)
                at, hits = getattr(candle, 'research_hits', (None, {}))
                row.update(moves=getattr(inventory, 'diagnostic_context', {}).get('motion', {}),
                           probes=[[key.rsplit('|',1)[0],p['side'],p['allowed']]
                                   for key,p in inventory.probes.items() if p['atUs'] == now],
                           hits=hits if at == now else None, five=data.get('five', {}),
                           terms=feed.get('executionMetadata'))
            try:
                due = self.methods.record(row)
            except Exception:
                # Keep the shared paper evidence intact; isolate this family's gap.
                self.methods.key = None
                row.pop('methodEvent', None)
                row['methods'] = due = None
            if due is not None and due not in self.due:
                # The actual decision clock can precede this tick. Execution is always
                # on a subsequent tick, including when the decision arrived late.
                self.due.append(due)
                self.due.sort()
            self.queue.put_nowait(row)
        except Exception:
            # Missing frames must never silently turn into hypothetical fills.
            self.dropped += 1
            self.last = None

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=2)

    def _write(self):
        try:
            if self.path.parent.is_symlink() or self.path.is_symlink():
                raise ValueError('不支持链接目录')
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, timeout=1)
            try:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('PRAGMA synchronous=NORMAL')
                db.executescript('''
                    CREATE TABLE IF NOT EXISTS blocks(id INTEGER PRIMARY KEY, first_us INTEGER,
                        last_us INTEGER, grids INTEGER, missed INTEGER, payload BLOB);
                    CREATE TABLE IF NOT EXISTS info(id INTEGER PRIMARY KEY, uid TEXT, correction INTEGER DEFAULT 0);
                    CREATE TABLE IF NOT EXISTS outcomes(market TEXT PRIMARY KEY, winner TEXT, received INTEGER);
                    CREATE TABLE IF NOT EXISTS method_start(digest TEXT PRIMARY KEY, first_block INTEGER);
                ''')
                db.execute('INSERT OR IGNORE INTO info(id,uid) VALUES(1,?)', (uuid4().hex,))
                db.commit()
                rows = []
                while not self.stopping.is_set() or not self.queue.empty():
                    try:
                        row = self.queue.get(timeout=.25)
                    except Empty:
                        continue
                    rows.append(row)
                    if len(rows) >= 70 or row['t']-rows[0]['t'] >= 30*SECOND or row['labels']:
                        self._flush(db, rows)
                        rows = []
                if rows:
                    self._flush(db, rows)
            finally:
                db.close()
        except Exception as exc:
            self.error = type(exc).__name__

    def _flush(self, db, rows):
        if self.path.stat().st_size >= LIMIT:
            raise OverflowError('证据库达到试运行容量上限')
        if shutil.disk_usage(self.path.parent).free < 1024**3:
            self.error = 'lowDisk'
            self.stopping.set()
            return
        with db:
            previous = None
            for row in rows:
                if 'five' in row:
                    if previous is row['five']:
                        del row['five']
                    else:
                        previous = row['five']
                for key, label in row['labels'].items():
                    prev = db.execute('SELECT winner FROM outcomes WHERE market=?', (key,)).fetchone()
                    if prev and prev[0] != label['winner']:
                        db.execute('UPDATE info SET correction=correction+1')
                    db.execute('INSERT OR REPLACE INTO outcomes VALUES(?,?,?)',
                               (key, label['winner'], label['receivedUs']))
            packed = encode(rows)
            block = db.execute('INSERT INTO blocks(first_us,last_us,grids,missed,payload) VALUES(?,?,?,?,?)',
                       (rows[0]['t'], rows[-1]['t'], sum(r['grid'] for r in rows), rows[-1]['missed'], packed))
            digest = next((r['methods'] for r in rows if r.get('methods')), None)
            if digest and digest != self.method_digest:
                db.execute('INSERT OR IGNORE INTO method_start VALUES(?,?)', (digest, block.lastrowid))
                self.method_digest = digest
        self.payload_bytes += len(packed)
        self.last_flush = rows[-1]['t']
