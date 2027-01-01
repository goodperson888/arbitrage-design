"""One bounded background job. Never append to the paper journal or the evidence DB."""
from contextlib import closing
import sqlite3
import threading

from .archive import DB, FOLDER, LIMIT, decode, encode
from .methods import baseline
from .replay import Replay
from ..candidates.inventory import FINGERPRINT, REGISTRY

VERSION = 'v1'
MAX_BLOCKS = 2880


class Lab:
    def __init__(self, directory, manager=None):
        self.folder = directory / FOLDER if directory else None
        self.manager = manager
        self.methods = baseline(manager)
        self.method_skip = 0
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.active = None
        self.progress = {}
        self.errors = {}
        self.rechecks = {}
        self.renewed = {}
        self.specs = {s['id']:s for s in REGISTRY['strategies']}

    def _rule(self, args):
        if not isinstance(args,dict) or set(args) != {'source','rule'} or not isinstance(args['rule'],str):
            raise ValueError('请指定一条冻结策略')
        rule = args['rule']
        candle = getattr(self.manager,'candle',None)
        if args['source'] == 'inventory' and rule in self.specs:
            return 'inventory', self.specs[rule], FINGERPRINT
        if args['source'] == 't121-v1' and candle and rule in candle.specs:
            return 'candle', candle.specs[rule], candle.fingerprint
        if self.methods and args['source'] == self.methods.batch_id and rule in self.methods.specs:
            return 'methods', self.methods.specs[rule], self.methods.fingerprint
        raise ValueError('仅支持原候选、爆量与锥形及新方法 300ms 基准的已启用策略')

    def _method_skip(self, db):
        # An older archive has no method signals. Never scan it or infer signals from fills.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='method_start'").fetchone():
            row = db.execute('SELECT first_block FROM method_start WHERE digest=?',
                             (self.methods.fingerprint,)).fetchone()
            if row:
                return row[0]-1
        return None

    def _read(self):
        path = self.folder / DB
        if self.folder.is_symlink() or path.is_symlink():
            raise ValueError('不支持链接目录')
        return sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)

    def checkpoints(self):
        """Restore the cross-page counters without decoding any evidence or result blobs."""
        self.rechecks = {}
        self.renewed = {}
        if not self.folder or not (self.folder/DB).is_file():
            return {}, 0, None
        with closing(self._read()) as db:
            uid, correction = db.execute('SELECT uid,correction FROM info WHERE id=1').fetchone()
            total = db.execute('SELECT coalesce(max(id),0) FROM blocks').fetchone()[0]
            self.method_skip = self._method_skip(db) if self.methods else None
        if correction:
            return {}, total, '发现官方胜负冲突，暂停研究待核对'
        cache = self.folder/'results.sqlite3'
        if not cache.is_file() or cache.is_symlink():
            return {}, total, None
        candle = getattr(self.manager,'candle',None)
        prefixes = {f'{VERSION}:{uid}:inventory:{FINGERPRINT}:':'inventory:'}
        if candle:
            prefixes[f'{VERSION}:{uid}:candle:{candle.fingerprint}:'] = 't121-v1:'
        if self.methods and self.method_skip is not None:
            prefixes[f'{VERSION}:{uid}:methods:{self.methods.fingerprint}:'] = self.methods.batch_id+':'
        cursors = {}
        with closing(sqlite3.connect(cache.resolve().as_uri()+'?mode=ro', uri=True,timeout=.25)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result'").fetchone():
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='renew_summary'").fetchone():
                    for key,n,body in db.execute('SELECT k,n,body FROM renew_summary'):
                        if key.startswith(tuple(prefixes)) and n<=total:
                            self.renewed[key] = dict(decode(body),done=n,total=total)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gap_summary'").fetchone():
                    for key,n,body in db.execute('SELECT k,n,body FROM gap_summary'):
                        for prefix,source in prefixes.items():
                            if key.startswith(prefix) and key.endswith(':gap-v1') and 0<n<=total:
                                uid = source+key[len(prefix):-7]
                                self.rechecks[uid] = dict(decode(body),done=n,total=total)
                for key, n in db.execute('SELECT k,n FROM result'):
                    for prefix, source in prefixes.items():
                        if key.startswith(prefix) and ':watch:' not in key and not key.endswith(':gap-v1') and 0<n<=total:
                            cursors[source+key[len(prefix):]] = n
        return cursors, total, None

    def request(self, args, *, run=False, incremental=False, background=False, forward=None, recheck=False):
        source, spec, digest = self._rule(args)
        archive = getattr(self.manager,'ladder_archive',None)
        info = dict(dropped=getattr(archive,'dropped',0), archiveError=getattr(archive,'error',None),
                    lastFlush=getattr(archive,'last_flush',None), written=getattr(archive,'payload_bytes',0),
                    limit=LIMIT, active=self.active, progress=self.progress)
        if not self.folder or not (self.folder/DB).is_file():
            return dict(info, message='暂无新版采样，需在运行采集的电脑上使用。')
        try:
            with closing(self._read()) as db:
                uid, correction = db.execute('SELECT uid,correction FROM info WHERE id=1').fetchone()
                total = db.execute('SELECT coalesce(max(id),0) FROM blocks').fetchone()[0]
                start = self._method_skip(db) if source == 'methods' else 0
            info.update(total=total, size=(self.folder/DB).stat().st_size)
            if not total:
                return dict(info, message='等待首批证据写入（约30秒）。')
            if correction:
                return dict(info, message='发现同场官方胜负冲突，缓存已隔离，暂停计算待核对。')
            if start is None or start >= total:
                return dict(info, total=0, message='等待新版新方法采样，旧账本不反推信号。')
            key = ':'.join([VERSION, uid, source, digest, spec['id']])
            if recheck:
                if forward or not spec.get('gapReset'):
                    raise ValueError('本策略不适用断档复验')
                key += ':gap-v1'
            if forward:
                if forward['origin'] != key or not start <= forward['block'] <= total:
                    raise ValueError('采样库或策略版本变化，原前向记录已隔离')
                key += ':watch:' + forward['id']
                start = forward['block']
            info['origin'] = key
            cache = self.folder/'results.sqlite3'
            if cache.is_symlink():
                raise ValueError('不支持链接文件')
            saved = None
            if cache.is_file():
                with closing(sqlite3.connect(cache, timeout=.5)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result'").fetchone():
                        saved = db.execute('SELECT n,output FROM result WHERE k=?',(key,)).fetchone()
            done = saved[0] if saved else start
            if not start <= done <= total:
                raise ValueError('检查点超出采样范围，请核对证据库')
            info.update(done=done, skipped=start, result=decode(saved[1]) if saved else None)
            with self.lock:
                if incremental and (not saved or total-done>120):
                    info['message'] = '首次计算或积压超过 120 块，请手动更新。'
                    return info
                if run and done < total and self.active is None and not self.stop_event.is_set():
                    self.active = spec['id']
                    self.progress = dict(done=done, target=min(total,done+(64 if background else MAX_BLOCKS)),
                                         background=background, forward=bool(forward), skipped=start)
                    self.errors.pop(key,None)
                    self.thread = threading.Thread(target=self._job, daemon=True, name='paper-ladder',
                        args=(cache,key,source,spec,digest,done,self.progress['target'],background,forward,start))
                    self.thread.start()
                info.update(active=self.active, progress=self.progress, message=self.errors.get(key))
            return info
        except (sqlite3.Error, OSError, TypeError) as exc:
            return dict(info, message=f'采样或缓存暂不可读：{type(exc).__name__}')

    def _job(self, cache, key, source, spec, digest, done, target, background=False, forward=None, start=0):
        try:
            with closing(self._read()) as db, closing(sqlite3.connect(cache,timeout=1)) as out:
                out.execute('CREATE TABLE IF NOT EXISTS result(k TEXT PRIMARY KEY,n INTEGER,state BLOB,output BLOB)')
                record = out.execute('SELECT state FROM result WHERE k=? AND n=?',(key,done)).fetchone()
                if done != start and not record:
                    raise ValueError('检查点发生变化，请重新打开详情')
                recheck = key.endswith(':gap-v1')
                renew = forward and forward.get('renew')
                if renew:
                    out.execute('CREATE TABLE IF NOT EXISTS renew_summary(k TEXT PRIMARY KEY,n INTEGER,body BLOB)')
                if recheck:
                    out.execute('CREATE TABLE IF NOT EXISTS gap_summary(k TEXT PRIMARY KEY,n INTEGER,body BLOB)')
                runner = Replay(spec,source,digest,decode(record[0]) if record else None,forward=forward,gap_only=recheck)
                while done < target and not self.stop_event.is_set():
                    uid, correction = db.execute('SELECT uid,correction FROM info WHERE id=1').fetchone()
                    if correction or not key.startswith(f'{VERSION}:{uid}:'):
                        raise ValueError('采样库变化或结算冲突，暂停计算')
                    rows = db.execute('SELECT id,payload FROM blocks WHERE id>? AND id<=? ORDER BY id LIMIT 8',
                                      (done,target)).fetchall()
                    if not rows:
                        raise ValueError('证据库已变化，请重新核对')
                    for n, blob in rows:
                        if n != done+1:
                            raise ValueError('证据分块不连续，已暂停')
                        runner.block(decode(blob))
                        done = n
                    self.progress = dict(done=done,target=target,background=background,forward=bool(forward),skipped=start)
                    if done == target or self.stop_event.is_set() or (target-done)%64 < 8:
                        with out:
                            if renew:
                                a = runner.paths[0].a
                                summary = dict(n=a['wins']+a['losses'], wins=a['wins'], pnl=float(a['pnl']),
                                    dd=float(a['maxDrawdown']), loss=a['maxLossStreak'], step=a['step'],
                                    maxBudget=float(a['maxBudget']),
                                    completed=float(a['completedPnl']), stopped=a.get('stopReason'),
                                    first=runner.state['first'], last=runner.state['last'],
                                    open=bool(a['pending'] or a['position']),
                                    incomplete=bool(runner.state['missed'] or runner.state.get('missingMethods')))
                                out.execute('INSERT OR REPLACE INTO renew_summary VALUES(?,?,?)',(key,done,encode(summary)))
                            if recheck:
                                paths = runner.result()['gapTest']['paths']
                                summary = dict(first=runner.state['first'],last=runner.state['last'],
                                    missed=runner.state['missed'],interrupted=runner.state.get('missingMethods',False),
                                    paths=[{k:p[k] for k in ('wins','losses','pnl','maxDrawdown','maxLossStreak',
                                        'gapRounds','capLossCycles','stopReason','open','noFills')} for p in paths])
                                out.execute('INSERT OR REPLACE INTO gap_summary VALUES(?,?,?)',(key,done,encode(summary)))
                            out.execute('INSERT OR REPLACE INTO result VALUES(?,?,?,?)',
                                        (key,done,encode(runner.state),encode(runner.result())))
                    self.stop_event.wait(.06 if background else .01)
        except Exception as exc:
            self.errors[key] = str(exc) if isinstance(exc,ValueError) else f'计算中断：{type(exc).__name__}'
        finally:
            with self.lock:
                self.active = None

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)
