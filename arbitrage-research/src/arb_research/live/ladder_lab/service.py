"""One bounded background job. Never append to the paper journal or the evidence DB."""
from contextlib import closing
import sqlite3
import threading

from .archive import DB, FOLDER, LIMIT, decode, encode
from .replay import Replay
from ..candidates.inventory import FINGERPRINT, REGISTRY

VERSION = 'v1'
MAX_BLOCKS = 2880


class Lab:
    def __init__(self, directory, manager=None):
        self.folder = directory / FOLDER if directory else None
        self.manager = manager
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.active = None
        self.progress = {}
        self.errors = {}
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
        raise ValueError('仅支持原候选及爆量与锥形的已启用策略')

    def _read(self):
        path = self.folder / DB
        if self.folder.is_symlink() or path.is_symlink():
            raise ValueError('不支持链接目录')
        return sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)

    def request(self, args, *, run=False, incremental=False):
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
            info.update(total=total, size=(self.folder/DB).stat().st_size)
            if not total:
                return dict(info, message='等待首批证据写入（约30秒）。')
            if correction:
                return dict(info, message='发现同场官方胜负冲突，缓存已隔离，暂停计算待核对。')
            key = ':'.join([VERSION, uid, source, digest, spec['id']])
            cache = self.folder/'results.sqlite3'
            if cache.is_symlink():
                raise ValueError('不支持链接文件')
            saved = None
            if cache.is_file():
                with closing(sqlite3.connect(cache, timeout=.5)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result'").fetchone():
                        saved = db.execute('SELECT n,output FROM result WHERE k=?',(key,)).fetchone()
            done = saved[0] if saved else 0
            info.update(done=done, result=decode(saved[1]) if saved else None)
            with self.lock:
                if incremental and (not done or total-done>120):
                    info['message'] = '首次计算或积压超过 120 块，请手动更新。'
                    return info
                if run and done < total and self.active is None and not self.stop_event.is_set():
                    self.active = spec['id']
                    self.progress = dict(done=done, target=min(total,done+MAX_BLOCKS))
                    self.errors.pop(key,None)
                    self.thread = threading.Thread(target=self._job, daemon=True, name='paper-ladder',
                        args=(cache,key,source,spec,digest,done,self.progress['target']))
                    self.thread.start()
                info.update(active=self.active, progress=self.progress, message=self.errors.get(key))
            return info
        except (sqlite3.Error, OSError, TypeError) as exc:
            return dict(info, message=f'采样或缓存暂不可读：{type(exc).__name__}')

    def _job(self, cache, key, source, spec, digest, done, target):
        try:
            with closing(self._read()) as db, closing(sqlite3.connect(cache,timeout=1)) as out:
                out.execute('CREATE TABLE IF NOT EXISTS result(k TEXT PRIMARY KEY,n INTEGER,state BLOB,output BLOB)')
                record = out.execute('SELECT state FROM result WHERE k=? AND n=?',(key,done)).fetchone()
                if done and not record:
                    raise ValueError('检查点发生变化，请重新打开详情')
                runner = Replay(spec,source,digest,decode(record[0]) if record else None)
                while done < target and not self.stop_event.is_set():
                    rows = db.execute('SELECT id,payload FROM blocks WHERE id>? AND id<=? ORDER BY id LIMIT 8',
                                      (done,target)).fetchall()
                    if not rows:
                        raise ValueError('证据库已变化，请重新核对')
                    for n, blob in rows:
                        if n != done+1:
                            raise ValueError('证据分块不连续，已暂停')
                        runner.block(decode(blob))
                        done = n
                    self.progress = dict(done=done,target=target)
                    if done == target or self.stop_event.is_set() or (target-done)%64 < 8:
                        with out:
                            out.execute('INSERT OR REPLACE INTO result VALUES(?,?,?,?)',
                                        (key,done,encode(runner.state),encode(runner.result())))
                    self.stop_event.wait(.01)
        except Exception as exc:
            self.errors[key] = str(exc) if isinstance(exc,ValueError) else f'计算中断：{type(exc).__name__}'
        finally:
            with self.lock:
                self.active = None

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)
