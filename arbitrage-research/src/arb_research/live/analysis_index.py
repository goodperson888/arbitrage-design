"""Disposable SQLite read models. Execution accounts never read this database.

Cursor, affected state, trades and published rows commit in one transaction.
Trades stay on disk and are read by account/market, rather than deserializing
the entire history on restart. Only the original NDJSON journal is authoritative.
"""
from collections import Counter, OrderedDict, deque
from collections.abc import MutableMapping
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from .analysis_checkpoint import _pack, _unpack


def encode(value):
    return json.dumps(_pack(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def checked(body, digest):
    if hashlib.sha256(body.encode()).hexdigest() != digest:
        raise ValueError("分析索引记录校验失败，需要从原账本重建")
    return _unpack(json.loads(body))


def record(section, key, value):
    body = encode(value)
    return section, encode(key), body, hashlib.sha256(body.encode()).hexdigest()


class AnalysisViews:
    """Bounded memoized background details; HTTP never waits for a calculation."""
    def __init__(self):
        self.lock, self.views, self.resources = threading.Lock(), OrderedDict(), {}
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis-detail")

    def get(self, key, calculate, *, resource=None, wait_seconds=0):
        with self.lock:
            future = self.views.get(key)
            if future is None:
                # During catch-up, a new financial version supersedes queued
                # work for the same detail/page. Keep the latest version next.
                if resource is not None:
                    for old, task in list(self.views.items()):
                        if self.resources.get(old) == resource and not task.done() and task.cancel():
                            self.views.pop(old)
                            self.resources.pop(old, None)
                # Obsolete queued requests can be discarded. Running work is
                # retained until finished so repeated polls never duplicate it.
                for old, task in list(self.views.items()):
                    if len(self.views) < 16:
                        break
                    if task.done() or task.cancel():
                        self.views.pop(old)
                        self.resources.pop(old, None)
                if len(self.views) >= 16:
                    return False, None
                future = self.worker.submit(calculate)
                self.views[key] = future
                self.resources[key] = resource
            self.views.move_to_end(key)
        # A fast, indexed read can finish in the first HTTP response. Never
        # hold the view lock or queue up a second calculation while waiting.
        if wait_seconds and not future.done():
            wait([future], timeout=wait_seconds)
        if not future.done() or future.cancelled():
            return False, None
        try:
            return True, future.result()
        except Exception:
            with self.lock:
                if self.views.get(key) is future:
                    self.views.pop(key)
                    self.resources.pop(key, None)
            raise

    def stop(self):
        self.worker.shutdown(wait=False, cancel_futures=True)

    def forget_completed(self, key):
        with self.lock:
            future = self.views.get(key)
            if future and future.done():
                self.views.pop(key)
                self.resources.pop(key, None)


class DiskTrades(MutableMapping):
    """Account buckets with bounded hot-market cache and transactional writes."""
    def __init__(self, store):
        self.store, self.buckets = store, {}

    def __getitem__(self, owner):
        if owner not in self.buckets:
            self.buckets[owner] = TradeBucket(self.store, owner)
        return self.buckets[owner]

    def __setitem__(self, owner, values):
        for market, trade in values.items():
            self[owner][market] = trade

    def __delitem__(self, owner):
        raise TypeError("分析索引不支持删除成交")

    def __iter__(self):
        with self.store.connection() as db:
            owners = {_unpack(json.loads(row[0])) for row in db.execute("SELECT DISTINCT owner FROM trades")}
        return iter(owners | set(self.buckets))

    def __len__(self):
        return sum(1 for _ in self)


class TradeBucket(MutableMapping):
    def __init__(self, store, owner):
        self.store, self.owner = store, encode(owner)

    def __getitem__(self, market):
        value = self.store.trade(self.owner, market)
        if value is None:
            raise KeyError(market)
        return value

    def __setitem__(self, market, value):
        self.store.stage_trade(self.owner, market, value)

    def __delitem__(self, market):
        raise TypeError("分析索引不支持删除成交")

    def items(self):
        with self.store.connection() as db:
            result = {key: checked(body, digest) for key, body, digest in db.execute(
                "SELECT market,body,digest FROM trades WHERE owner=?", (self.owner,))}
        with self.store.pending_lock:
            result.update({market: value for (owner, market), value in self.store.pending.items() if owner == self.owner})
        return result.items()

    def values(self):
        return (value for _, value in self.items())

    def __iter__(self):
        return (key for key, _ in self.items())

    def __len__(self):
        with self.store.connection() as db:
            keys = {row[0] for row in db.execute("SELECT market FROM trades WHERE owner=?", (self.owner,))}
        with self.store.pending_lock:
            keys.update(market for owner, market in self.store.pending if owner == self.owner)
        return len(keys)


class AnalysisIndex:
    """One derived database per journal/analysis model, using stdlib SQLite."""
    def __init__(self, journal, kind, model):
        if kind not in {"combinations", "paper"}:
            raise ValueError("Unknown analysis model")
        self.journal = Path(journal)
        self.path = self.journal.with_name(f"analysis-{self.journal.stem}-{kind}-v2.sqlite3")
        self.model = hashlib.sha256(json.dumps(model, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.kind, self.attempted, self.mode, self.error = kind, False, "full", None
        self.ready, self.header, self.saved = False, None, False
        self.pending, self.hot = {}, OrderedDict()
        self.pending_lock = threading.RLock()
        self.reader = threading.local()
        self.progress_lock = threading.Lock()
        self.progress = dict(phase="waiting", readBytes=0, totalBytes=0, events=0)
        self.phase_started = None
        self.started = self.base_offset = None
        self.samples = deque(maxlen=125)
        self.advanced = None

    def connection(self):
        # A fresh connection per operation is safe across the HTTP/reader threads.
        # contextlib.closing matters: sqlite's own context manager does not close.
        from contextlib import closing
        return closing(sqlite3.connect(self.path, timeout=.5))

    @contextmanager
    def replay_reads(self):
        """Reuse a read connection for cache misses in this thread's slice only."""
        with self.connection() as db:
            self.reader.db = db
            try:
                yield
            finally:
                del self.reader.db

    def _anchor(self, handle, offset):
        handle.seek(0)
        head = handle.read(min(offset, 65536))
        handle.seek(max(0, offset - 65536))
        return hashlib.sha256(head + b"\0" + handle.read(min(offset, 65536))).hexdigest()

    def _schema(self, db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT, digest TEXT);
            CREATE TABLE IF NOT EXISTS state (section TEXT, key TEXT, body TEXT, digest TEXT, PRIMARY KEY(section,key));
            CREATE TABLE IF NOT EXISTS trades (owner TEXT, market TEXT, body TEXT, digest TEXT, PRIMARY KEY(owner,market));
            CREATE INDEX IF NOT EXISTS trades_market ON trades(market);
            CREATE TABLE IF NOT EXISTS trade_order (owner TEXT, market TEXT, execution INTEGER, seq INTEGER,
                PRIMARY KEY(owner,market)) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS trade_page ON trade_order(owner,execution DESC,market);
            CREATE INDEX IF NOT EXISTS trade_delta ON trade_order(owner,seq);
            CREATE TRIGGER IF NOT EXISTS invalidate_trade_order AFTER INSERT ON trades
                BEGIN DELETE FROM trade_order WHERE owner=NEW.owner AND market=NEW.market; END;
            CREATE TABLE IF NOT EXISTS summaries (sizing TEXT, id TEXT, body TEXT, digest TEXT, search TEXT, PRIMARY KEY(sizing,id));
            CREATE INDEX IF NOT EXISTS summary_pnl ON summaries(sizing,json_extract(body,'$.pnl') DESC);
            CREATE INDEX IF NOT EXISTS summary_drawdown ON summaries(sizing,json_extract(body,'$.maxDrawdown'));
            CREATE INDEX IF NOT EXISTS summary_offset ON summaries(sizing,json_extract(body,'$.offsetRate') DESC);
        """)

    def prepare(self):
        if self.ready or not self.journal.is_file():
            return self.header
        if self.path.is_symlink() or self.path.with_name(self.path.name + "-wal").is_symlink() or self.path.with_name(self.path.name + "-shm").is_symlink():
            raise ValueError("分析索引不能经过符号链接")
        try:
            with self.connection() as db:
                db.execute("PRAGMA journal_mode=WAL")
                self._schema(db)
                row = db.execute("SELECT body,digest FROM metadata WHERE id=1").fetchone()
                header = checked(*row) if row else None
                if header is not None:
                    with self.journal.open("rb") as handle:
                        stat = os.fstat(handle.fileno())
                        offset, saved = header["offset"], header["source"]
                        valid = (header["model"] == self.model and type(offset) is int and 0 < offset <= stat.st_size
                            and [stat.st_dev, stat.st_ino] == saved["identity"] and stat.st_mtime_ns >= saved["mtimeNs"]
                            and (offset != stat.st_size or stat.st_mtime_ns == saved["mtimeNs"])
                            and self._anchor(handle, offset) == saved["anchor"])
                    if not valid:
                        header = None
                        self.error = "分析模型或账本来源已变化，正在重建独立索引"
                if header is None:
                    with db:
                        for table in ("metadata", "state", "trades", "trade_order", "summaries"):
                            db.execute(f"DELETE FROM {table}")
                self.header, self.ready = header, True
                if header:
                    self.mode, self.saved = "indexed", True
                return header
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, sqlite3.DatabaseError) and getattr(exc, "sqlite_errorcode", 0) not in {
                    sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                # Busy, permissions and I/O failures are not proof of corruption.
                raise
            self._rebuild_invalid(exc)
            return None

    def _rebuild_invalid(self, exc):
        # Retain the damaged derived file for diagnosis; never alter a journal.
        archive = self.path.with_name(self.path.name + f".invalid-{time.time_ns()}")
        if self.path.exists():
            self.path.replace(archive)
        for suffix in ("-wal", "-shm"):
            sidecar = self.path.with_name(self.path.name + suffix)
            if sidecar.exists():
                if sidecar.is_symlink():
                    raise ValueError("分析索引辅助文件不能是链接")
                sidecar.replace(archive.with_name(archive.name + suffix))
        self.error = f"分析索引无效，已保留副本并重建：{type(exc).__name__}"
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            self._schema(db)
        self.ready, self.header, self.saved, self.mode = True, None, False, "full"
        with self.pending_lock:
            self.pending.clear()
            self.hot.clear()

    def load(self):
        self.attempted = True
        self.note("restoring_index", 0, 0)
        header = self.prepare()
        if header is None:
            return None
        try:
            layout = header["layout"]
            if any(kind not in {"counter", "mapping", "value"} for kind in layout.values()):
                raise ValueError("Unknown index state layout")
            if self.kind == "combinations" and layout.get("pairs") != "mapping":
                raise ValueError("Missing combination pair state")
            state = {field: Counter() if kind == "counter" else {} if kind == "mapping" else None for field, kind in layout.items()}
            with self.connection() as db:
                total = db.execute('SELECT count(*) FROM state').fetchone()[0] if self.kind == 'paper' else 0
                if total:
                    self._step('restore', 0, total)
                for i, (section, key, body, digest) in enumerate(db.execute("SELECT section,key,body,digest FROM state"), 1):
                    value = checked(body, digest)
                    if layout[section] in {"mapping", "counter"}:
                        state[section][_unpack(json.loads(key))] = value
                    else:
                        state[section] = value
                    if total and (i % 16 == 0 or i == total):
                        self._step('restore', i, total)
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", 0) not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                raise
            self._rebuild_invalid(exc)
            return None
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            self.reset(f"分析索引状态校验失败，正在从原账本重建：{type(exc).__name__}")
            return None
        state["trades"] = {}
        if self.kind == "combinations":
            pairs = state.pop("pairs")
            state = dict(fields=state, pairs=pairs)
        self.base_offset = header["offset"]
        return header["offset"], state

    def trade(self, owner, market):
        key = owner, market
        with self.pending_lock:
            if key in self.pending:
                return self.pending[key]
            if market in self.hot:
                self.hot.move_to_end(market)
                return self.hot[market].get(owner)
        reader = getattr(self.reader, 'db', None)
        with (nullcontext(reader) if reader is not None else self.connection()) as db:
            values = {row[0]: checked(row[1], row[2]) for row in db.execute(
                "SELECT owner,body,digest FROM trades WHERE market=?", (market,))}
        with self.pending_lock:
            # Pending trades are looked up first. Refresh this market on commit
            # even if it was evicted and loaded again within the same batch.
            self.hot[market] = values
            while len(self.hot) > 64:
                self.hot.popitem(last=False)
            return self.pending.get(key, values.get(owner))

    def stage_trade(self, owner, market, value):
        with self.pending_lock:
            self.pending[owner, market] = value
            if market in self.hot:
                self.hot[market][owner] = value

    def attach(self, index):
        index.trades = DiskTrades(self)

    def ensure_trade_order(self, owner):
        """Upgrade only the selected account's old v2 trades, outside the writer transaction."""
        with self.connection() as db:
            missing = db.execute('''SELECT t.market,t.body,t.digest FROM trades t
                LEFT JOIN trade_order o USING(owner,market) WHERE t.owner=? AND o.market IS NULL''', (owner,))
            rows = []
            for market, body, digest in missing:
                t = checked(body, digest)
                rows.append((t['executionUs'], t['sequence'], owner, market, digest))
            # A settlement may have replaced the old fill since the read.
            # Only install a sort key for the exact revision we checked.
            for start in range(0, len(rows), 256):
                with db:
                    db.executemany('''INSERT OR IGNORE INTO trade_order
                        SELECT owner,market,?,? FROM trades WHERE owner=? AND market=? AND digest=?''',
                        rows[start:start + 256])

    @contextmanager
    def account_snapshot(self, key, *, compact=False):
        """One read transaction includes the cursor, account, totals and paged trades."""
        owner = encode(key)
        with self.connection() as db:
            db.execute('BEGIN')
            header = checked(*db.execute('SELECT body,digest FROM metadata WHERE id=1').fetchone())
            state = {}
            for section, kind in header['layout'].items():
                if compact and section == 'execution_diagnostics':
                    continue  # Evidence is fetched separately when the user expands it.
                scalar = kind == 'value'
                row = db.execute('SELECT body,digest FROM state WHERE section=? AND key=?',
                                 (section, encode('value') if scalar else owner)).fetchone()
                if row:
                    state[section] = checked(*row) if scalar else {key: checked(*row)}
            yield db, owner, header['offset'], state

    @staticmethod
    def trade_rows(db, owner, *, after=None, page=None):
        query = '''SELECT t.body,t.digest FROM trade_order o JOIN trades t USING(owner,market)
                   WHERE o.owner=? '''
        if page is not None:
            cursor = db.execute(query + 'ORDER BY o.execution DESC,o.market LIMIT ? OFFSET ?',
                                (owner, page['pageSize'], page['offset']))
        else:
            cursor = db.execute(query + 'AND o.seq>? ORDER BY o.seq', (owner, after))
        for body, digest in cursor:
            yield checked(body, digest)

    def reset(self, reason):
        """Clear only this derived model after a failed state validation."""
        with self.connection() as db, db:
            for table in ("metadata", "state", "trades", "trade_order", "summaries"):
                db.execute(f"DELETE FROM {table}")
        self.header, self.saved, self.mode, self.error = None, False, "full", reason
        with self.pending_lock:
            self.pending.clear()
            self.hot.clear()

    def due(self, ready=False):
        return True  # Small deltas commit with their cursor, not a 60-second full dump.

    def save(self, offset, state, *, force=False, accounts=None, pairs=None, rows=(), meta=None, changed=None):
        if offset <= 0:
            return False
        self.prepare()
        fields = dict(state["fields"], pairs=state["pairs"]) if self.kind == "combinations" else state
        layout, entries = {}, []
        first = self.header is None
        for field, value in fields.items():
            if field == "trades":
                continue
            layout[field] = "counter" if isinstance(value, Counter) else "mapping" if isinstance(value, dict) else "value"
            if isinstance(value, dict):
                keys = value.keys() if first or accounts is None else pairs if field == "pairs" else accounts
                if not first and changed and field in changed:
                    keys = changed[field]
                heavy = self.kind == 'paper' and field in ('rounds', 'execution_diagnostics')
                for i, key in enumerate(keys or ()):
                    if heavy and i % 8 == 0:
                        self._step(field, i, len(keys))
                    # Removed active rounds must disappear in the same transaction.
                    entries.append(record(field, key, value[key]) if key in value else (field, encode(key), None, None))
            else:
                entries.append(record(field, "value", value))
        with self.pending_lock:
            pending = dict(self.pending)
        trades = []
        for i, ((owner, market), value) in enumerate(pending.items()):
            if self.kind == 'paper' and i % 256 == 0:
                self._step('trades', i, len(pending))
            body = encode(value)
            trades.append((owner, market, body, hashlib.sha256(body.encode()).hexdigest()))
        summaries = []
        for row in rows:
            body = json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            summaries.append((row.get("sizing", ""), row["id"], body, hashlib.sha256(body.encode()).hexdigest(),
                f'{row.get("nameA", "")} {row.get("nameB", "")} {row["id"]}'.casefold()))
        with self.journal.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            if offset > stat.st_size:
                raise ValueError("原账本被截断，不能保存分析游标")
            source = dict(identity=[stat.st_dev, stat.st_ino], mtimeNs=stat.st_mtime_ns, anchor=self._anchor(handle, offset))
        header = dict(model=self.model, offset=offset, source=source, layout=layout, meta=meta or {})
        body = encode(header)
        if self.kind == 'paper':
            self._step('sqlite')
        with self.connection() as db, db:
            db.executemany("INSERT OR REPLACE INTO state VALUES(?,?,?,?)", (r for r in entries if r[2] is not None))
            db.executemany("DELETE FROM state WHERE section=? AND key=?", (r[:2] for r in entries if r[2] is None))
            db.executemany("INSERT OR REPLACE INTO trades VALUES(?,?,?,?)", trades)
            if self.kind == 'paper':
                db.executemany('INSERT INTO trade_order VALUES(?,?,?,?)', (
                    (owner, market, trade['executionUs'], trade['sequence'])
                    for (owner, market), trade in pending.items() if 'sequence' in trade))
            db.executemany("INSERT OR REPLACE INTO summaries VALUES(?,?,?,?,?)", summaries)
            db.execute("INSERT OR REPLACE INTO metadata VALUES(1,?,?)", (body, hashlib.sha256(body.encode()).hexdigest()))
        with self.pending_lock:
            for key, value in pending.items():
                if self.pending.get(key) is value:
                    owner, market = key
                    if market in self.hot:
                        self.hot[market][owner] = value
                    del self.pending[key]
        self.header, self.saved, self.error = header, True, None
        return True

    def query_rows(self, *, sizing, mode, sort, search, rule, peer, favorites, filters, page, page_size,
                   offset=0, fields, last_us=None):
        """SQL evaluates all conditions before counting/paging; NULL stays unknown."""
        self.prepare()
        clauses, values = ["sizing=?"], [sizing]
        def expression(field):
            if field not in fields:
                raise ValueError("不支持的分析索引字段")
            if field == "observationDays":
                return "max(0,analysis_end()-json_extract(body,'$.observationStartUs'))/86400000000.0"
            return f"json_extract(body,'$.{field}')"
        if mode in {"reverse", "exclusive"}:
            clauses.append(expression("oppositeMarkets" if mode == "reverse" else "exclusiveMarkets") + ">0")
        for selected in (rule, peer):
            if selected:
                clauses.append("(json_extract(body,'$.ruleA')=? OR json_extract(body,'$.ruleB')=?)")
                values.extend((selected, selected))
        if rule and rule == peer:
            clauses.append("0")
        if search:
            clauses.append("instr(search,?)>0")
            values.append(search.casefold())
        if favorites is not None:
            # Browser favorites are bounded by the actual strategy-pair set.
            favorites = sorted(favorites)
            clauses.append("id IN (" + ",".join("?" for _ in favorites) + ")" if favorites else "0")
            values.extend(favorites)
        operators = dict(gte=">=", lte="<=", gt=">", lt="<", eq="=", ne="!=")
        for field, op, expected in filters:
            clauses.append(expression(field) + operators[op] + "?")
            values.append(expected)
        where = " AND ".join(clauses)
        order = expression(sort)
        direction = "ASC" if sort in {"maxDrawdown", "currentDrawdown", "maxMarketLoss", "maxNetLoss", "maxDrawdownPct"} else "DESC"
        size = min(100, max(1, int(page_size)))
        offset = max(0, int(offset))
        with self.connection() as db:
            db.execute("BEGIN")
            saved = db.execute("SELECT body,digest FROM metadata WHERE id=1").fetchone()
            committed = checked(*saved) if saved else {}
            meta = committed.get("meta", {}).get(sizing, {})
            last_us = meta.get("lastUs", last_us)
            db.create_function("analysis_end", 0, lambda: int(last_us or 0))
            total = db.execute("SELECT count(*) FROM summaries WHERE " + where, values).fetchone()[0]
            pages = max(1, (total + size - 1) // size)
            current = min(pages, max(1, int(page))) if page is not None else offset // size + 1
            start = (current - 1) * size if page is not None else max(0, offset)
            result = db.execute("SELECT body,digest FROM summaries WHERE " + where +
                f" ORDER BY ({order} IS NOT NULL) DESC,{order} {direction},json_extract(body,'$.markets') DESC,id DESC LIMIT ? OFFSET ?",
                (*values, size, start)).fetchall()
            rows = []
            for body, digest in result:
                if hashlib.sha256(body.encode()).hexdigest() != digest:
                    raise ValueError("组合汇总索引校验失败，请重建分析索引")
                row = json.loads(body)
                row.update(observationEndUs=last_us, lastObservedAtUs=last_us,
                    observationDays=max(0, (last_us or 0) - row["observationStartUs"]) / 86400000000,
                    observationSpanDays=max(0, (last_us or 0) - row["observationStartUs"]) / 86400000000)
                rows.append(row)
        result = dict(meta=meta, rows=rows, total=total, page=current, pageSize=size, totalPages=pages, offset=start)
        if page is None:
            result["limit"] = size
        return result

    def _step(self, step, done=None, total=None):
        # Report actual work within slow phases, not a made-up byte rate.
        with self.progress_lock:
            self.progress.update(indexStep=step, stepDone=done, stepTotal=total)

    def note(self, phase, offset, events, **extra):
        now = time.monotonic()
        with self.progress_lock:
            if phase != self.progress['phase'] or self.phase_started is None:
                self.phase_started = now
                for name in ('indexStep', 'stepDone', 'stepTotal'):
                    self.progress.pop(name, None)
            # Restoring a saved cursor is not journal throughput: counting the
            # restored prefix would briefly suggest a bogus multi-GB/s ETA.
            if self.started is None or (phase == 'reading' and (self.progress['phase'] == 'ready' or
                    (self.kind == 'paper' and self.progress['phase'] == 'restoring_index'))):
                self.started, self.base_offset = now, offset
                self.samples.clear()
            if not self.samples or offset != self.progress['readBytes']:
                self.advanced = now
            if not self.samples or now - self.samples[-1][0] >= .5:
                self.samples.append((now, offset))
            self.progress = dict(self.progress, phase=phase, readBytes=offset, events=events, **extra)

    def status(self):
        with self.progress_lock:
            result = dict(self.progress)
            now = time.monotonic()
            if self.kind == 'paper' and self.phase_started is not None and result['phase'] != 'ready':
                result['phaseSeconds'] = round(now - self.phase_started, 1)
            elapsed = now - self.started if self.started else 0
            base = self.base_offset or 0
            sample_time, sample_offset = next((point for point in self.samples if now - point[0] <= 60), (now, 0))
            age = round(now - self.advanced, 1) if self.advanced is not None else None
        try:
            total = self.journal.stat().st_size
        except OSError:
            total = 0
        done = result["readBytes"]
        if result["phase"] == "ready":
            elapsed = 0  # Idle time is not history-processing time.
            base = done
        interval = now - sample_time
        speed = max(0, done - sample_offset) / interval if interval > .5 and elapsed and age < 30 else 0
        result.update(totalBytes=total, percent=min(100, done / total * 100) if total else None,
            backlogBytes=max(0, total - done), lastProgressSeconds=age,
            resumedBytes=base, committedBytes=(self.header or {}).get('offset', 0),
            elapsedSeconds=round(elapsed, 1), bytesPerSecond=round(speed),
            remainingSeconds=round(max(0, total - done) / speed) if speed else None,
            indexMode=self.mode, indexError=self.error, indexFormat="sqlite-v2")
        return result
