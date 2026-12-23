"""Bounded background screening. No scheduler or JSON work on the trading loop."""
from collections import Counter
from contextlib import closing
import json
import sqlite3
import threading
import time
from uuid import uuid4

from ...market_clock import market_clock
from .screen import Accounts, DEFAULTS, classify, settings


def compact(info):
    result = info.get('result') or {}
    paths = result.get('policies', [])
    return dict(done=info.get('done',0), total=info.get('total',0), message=info.get('message'),
                skipped=info.get('skipped',0), last=result.get('last'), gaps=result.get('gaps'),
                paths=[dict(name=p['name'], n=p['wins']+p['losses'], wins=p['wins'],
                            pnl=float(p['pnl']), dd=float(p['maxDrawdown']), loss=p['maxLossStreak'],
                            stopped=p['stopReason'], missing=p['missing']) for p in paths])


def rank(r):
    return (-r['score'], r['streak'], -r['trades'], r['key'])


def motion(paths):
    # A single preselected comparison, not the most profitable of many variants.
    by_name = {p['name']:p for p in paths}
    before = by_name.get('5秒 · 仅剔除缺测')
    after = by_name.get('5秒正向 · 第1档起')
    if not before or not after or not before['n'] or not after['n']:
        return None
    return dict(control=before['n'],filtered=after['n'],pnl=after['pnl']-before['pnl'],
                dd=after['dd']-before['dd'],stopped=bool(before['stopped'] or after['stopped']))


def select(rows, slots):
    groups, keys = set(), []
    for r in sorted(rows, key=rank):
        if r['stage'] == 'ready' and r['group'] not in groups:
            groups.add(r['group'])
            keys.append(r['key'])
            if len(keys) >= slots:
                break
    return keys


def gate(r, pool):
    if not pool or pool == 'all':
        return True
    if pool == 'survived':
        return r['stage'] in ('growing','quality','basic','ready')
    if pool == 'sample':
        return r['stage'] in ('quality','basic','ready')
    if pool == 'passed':
        return r['stage'] in ('basic','ready')
    if pool == 'research':
        lab = r.get('lab',{})
        return r['stage'] == 'ready' and lab.get('done',0) > lab.get('skipped',0)
    if pool == 'forward':
        return bool(r.get('watch'))
    if pool == 'rescue':
        return r['supported'] and r['stage'] in ('risk','failed','quality','stopped')
    if pool == 'queue':
        return r.get('slot') is not None
    if pool == 'review':
        return r.get('review', False)
    return r['stage'] == pool


class Funnel:
    def __init__(self, lab, inventory=None, health=None):
        self.lab, self.health = lab, health
        self.accounts = Accounts(inventory, lab.manager)
        self.file = lab.folder/'funnel.sqlite3' if lab.folder else None
        self.rules, self.watches = dict(DEFAULTS), {}
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.results = {}
        self.cursors, self.total = {}, 0
        self.cursor = 0
        self.notice = '等待首次调度'
        self.error = None
        self.loaded = False
        self.rows = {}
        self.updated = 0

    def _store(self, save=False):
        if not self.file:
            if save:
                raise ValueError('尚未设置纸上数据目录')
            return
        if self.file.parent.is_symlink() or self.file.is_symlink():
            raise ValueError('漏斗目录不可使用链接')
        if not save and not self.file.exists():
            return
        if save:
            self.file.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.file, timeout=.5)) as db, db:
            if save:
                db.execute('CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, body TEXT)')
                db.execute('INSERT OR REPLACE INTO config VALUES(1,?)',
                           (json.dumps([self.rules,self.watches],allow_nan=False),))
            else:
                saved = db.execute('SELECT body FROM config WHERE id=1').fetchone()
                if saved:
                    rules, watches = json.loads(saved[0])
                    self.rules, self.watches = settings(rules), watches

    def _refresh(self, force=False):
        if not self.loaded:
            self._store()
            self.loaded = True
        if not force and self.rows and time.monotonic()-self.updated < 4:
            return
        rows = {}
        for r in self.accounts.read():
            r['stage'], r['reason'] = classify(r,self.rules)
            key = r['key']
            rows[key] = r
            if key in self.cursors:
                skip = self.lab.method_skip if self.lab.methods and r['source']==self.lab.methods.batch_id else 0
                r['lab'] = dict(done=self.cursors[key],total=self.total,skipped=skip or 0)
            if key in self.results:
                r['lab'] = self.results[key]
            if key in self.watches:
                w = self.watches[key]
                f = self.results.get(w['id'], {})
                r.update(watch=w, forward=f)
                if (f.get('paths') and not f.get('message') and r['stage']=='ready'
                        and self.rules['automatic'] and not self.error and not self._archive_error()):
                    p = f['paths'][-1]
                    r['review'] = (not w.get('ended') and f['total']-f['done'] <= 2 and
                                   0 <= market_clock.now_us() - (f.get('last') or 0) <= 180_000_000 and
                                   p['n'] >= w['minimum'] and not p['stopped'] and
                                   p['loss'] <= w['maxStreak'] and p['pnl']>0 and
                                   (w['maxDrawdown'] is None or p['dd'] <= w['maxDrawdown']))
        self.rows = rows
        if self.rules['automatic']:
            for i,k in enumerate(select(rows.values(),self.rules['slots'])):
                rows[k]['slot'] = i+1
        self.updated = time.monotonic()

    @staticmethod
    def _args(r):
        return dict(source=r['source'],rule=r['rule'])

    def _read_job(self, r, watch=None):
        key = watch['id'] if watch else r['key']
        try:
            info = self.lab.request(self._args(r),forward=watch)
            self.results[key] = compact(info)
            return info
        except ValueError as exc:
            self.results[key] = compact(dict(message=str(exc)))
            return {}

    def _busy(self):
        runtime = (self.health() or {}).get('runtime',{}) if self.health else {}
        archive = getattr(self.lab.manager,'ladder_archive',None)
        return (runtime.get('stale') or (runtime.get('eventLoopLagMs') or 0)>100 or
                (runtime.get('heartbeatAgeSeconds') or 0)>2 or
                (archive and archive.queue.qsize()>32))

    def _archive_error(self):
        return getattr(getattr(self.lab.manager,'ladder_archive',None),'error',None)

    def tick(self):
        with self.lock:
            self.error = None
            if self._busy():
                self.notice = '监控繁忙，暂缓派发'
                return
            if self.lab.active:
                self.notice = '等待当前对照完成'
                return
            if self._archive_error() == 'lowDisk':
                self.notice = '磁盘空间不足，暂缓派发'
                return
            if self.loaded and not self.rules['automatic']:
                self.notice = '已暂停自动研究，手动对照仍可使用'
                return
            self.cursors, self.total, self.error = self.lab.checkpoints()
            # Only keep reports still published by this evidence database.
            self.results = {k:v for k,v in self.results.items() if not self.error and
                            (':' not in k or (k in self.cursors and v['done']==self.cursors[k]))}
            for key, result in self.results.items():
                if key in self.cursors:
                    result['total'] = self.total
            self._refresh(True)
            if self.error:
                return
            if not self.rules['automatic']:
                self.notice = '已暂停自动研究，手动对照仍可使用'
                return
            jobs = [(r, r['watch']) for r in self.rows.values() if r.get('watch')
                    and not r['watch'].get('ended') and not r['error']]
            queued = (r for r in self.rows.values() if r.get('slot'))
            jobs += [(r,None) for r in sorted(queued,key=lambda x:x['slot'])]
            self.notice = '没有待计算的合格版本' if not jobs else '已追至最新采样'
            if jobs and not self.total:
                self.notice = '等待新版研究采样'
                return
            for _ in range(len(jobs)):
                self.cursor %= len(jobs)
                r, w = jobs[self.cursor]
                self.cursor += 1
                if not w and r['key'] in self.results and self.total and self.cursors.get(r['key'])==self.total:
                    continue
                info = self._read_job(r,w)
                self.updated = 0
                if not info or info.get('message'):
                    self.notice = info.get('message') or '部分任务需核对'
                    continue
                if info['done'] < info['total']:
                    self.lab.request(self._args(r),run=True,background=True,forward=w)
                    self.notice = ('前向观察' if w else '动量与资金对照')+' · '+r['rule']
                    break

    def start(self):
        if not self.file or self.thread:
            return
        def loop():
            while not self.stop_event.wait(15):
                try:
                    self.tick()
                except Exception as exc:
                    self.error = f'自动研究暂缓：{type(exc).__name__} · {exc}'
        self.thread = threading.Thread(target=loop,daemon=True,name='paper-funnel')
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2)

    def change(self, body):
        if not isinstance(body,dict):
            raise ValueError('请求格式无效')
        with self.lock:
            self._refresh(True)
            old = self.rules, self.watches
            if set(body)=={'rules'}:
                self.rules = settings(body['rules'])
            else:
                key = body.get('key')
                r = self.rows.get(key)
                if not r or not r['supported']:
                    raise ValueError('未接入动量回放')
                if set(body)=={'key','freeze'}:
                    if r['stage']!='ready' or key in self.watches or not self.rules['automatic']:
                        raise ValueError('仅可在自动研究开启时冻结初筛通过且尚未观察的版本')
                    if sum(not w.get('ended') for w in self.watches.values())>=5:
                        raise ValueError('同时最多观察 5 条，请先结束一条')
                    info = self._read_job(r)
                    i = body['freeze']
                    paths = self.results[key]['paths']
                    if (type(i) is not int or not 0 <= i < len(paths) or info.get('message') or
                            info['total']-info['done']>2 or not paths[i]['n'] or paths[i]['stopped']):
                        raise ValueError('请先计算至最新并选择有结算且未停止的方案')
                    w = dict(id=uuid4().hex, origin=info['origin'], block=info['total'], policy=i,
                             name=paths[i]['name'], at=max(market_clock.now_us(),info['result']['last']),
                             minimum=self.rules['minTrades'],maxStreak=self.rules['maxStreak'],
                             maxDrawdown=self.rules['maxDrawdown'])
                elif set(body)=={'key','end'} and key in self.watches and body['end']==self.watches[key]['id']:
                    if self.watches[key].get('ended'):
                        raise ValueError('观察已结束')
                    w = dict(self.watches[key],ended=market_clock.now_us())
                else:
                    raise ValueError('未知观察操作')
                self.watches = {**self.watches,key:w}
            try:
                self._store(True)
            except Exception:
                self.rules, self.watches = old
                raise
            self.updated = 0
            self.notice = '等待下次调度' if self.rules['automatic'] else '已暂停，当前小批次完成后不再派发'
            return dict(ok=True)

    def listing(self, args):
        with self.lock:
            self._refresh()
            if args.get('detail'):
                r = self.rows.get(args['detail'])
                if not r:
                    raise ValueError('策略不在当前观察批次')
                if r['supported']:
                    self._read_job(r)
                    if r.get('watch'):
                        self._read_job(r,r['watch'])
                    self._refresh(True)
                return self.rows[r['key']]
            pool = args.get('pool','all')
            query = args.get('q','').strip().casefold()
            order = args.get('sort','score')
            if order not in ('score','pnl','completed','drawdown','streak','trades','level','per100'):
                raise ValueError('排序条件无效')
            counts = Counter()
            groups = {}
            for r in self.rows.values():
                for k in ('all','survived','sample','passed','research','forward','review','rescue','queue',r['stage']):
                    counts[k] += int(gate(r,k))
                if not gate(r,pool) or query not in (r['name']+' '+r['key']).casefold():
                    continue
                groups.setdefault(r['group'],[]).append(r)
            def sort_key(r):
                v = r[order]
                return (v is None, v if order in ('drawdown','streak','level') else -(v or 0), r['key'])
            for group in groups.values():
                group.sort(key=sort_key)
            pages = max(1,(len(groups)+29)//30)
            page = min(pages,max(1,int(args.get('page',1))))
            visible = sorted(groups.values(),key=lambda g:sort_key(g[0]))[(page-1)*30:page*30]
            def brief(r):
                item = {k:v for k,v in r.items() if k not in ('lab','forward','watch')}
                lab = r.get('lab',{})
                skipped = lab.get('skipped',0)
                done = lab.get('done',0)-skipped
                item.update(observing=bool(r.get('watch')),done=done,total=lab.get('total',0)-skipped,
                            problem=lab.get('message'),results=done>0,
                            motion=motion(lab.get('paths',[])))
                return item
            archive = getattr(self.lab.manager,'ladder_archive',None)
            return dict(rules=self.rules,counts=counts,groups=len(groups),pages=pages,page=page,
                        notice=self.error or self.notice,active=self.lab.active,progress=self.lab.progress,
                        archiveError=getattr(archive,'error',None),lastFlush=getattr(archive,'last_flush',None),
                        errors=list(getattr(self.lab.manager,'errors',{})),
                        rows=[[brief(r) for r in group] for group in visible])
