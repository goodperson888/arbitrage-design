"""One lazy reader per dashboard, bounded work queue and result cache."""
import threading
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

from .candidates.candle_signals import BATCH
from .data_hub.common import date_us
from .partner_index import open_index, sync_candles, sync_journal
from .partner_metrics import build, discover, detail, overlap, MODES, DAY


class PartnerService:
    def __init__(self, directory, configs, candle=None):
        self.directory = Path(directory) if directory else None
        self.configs = [c for c in configs if c.get('executionDelayMs') in (None,300)
                        and not c.get('executionProfile') and not c.get('retryPolicy')]
        self.candle = candle
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.thread = None
        self.pending = OrderedDict()
        self.cache = OrderedDict()
        self.progress = '等待读取'
        self.view = self.period = None
        self.last_sync = -100
        self.names = {c['source']+'/'+s['id']:s.get('name',s['id']) for c in self.configs for s in c['definitions']}
        if candle:
            for key,v in candle.specs.items():
                self.names[BATCH+'/'+key] = f"{candle.groups[v['group']]['name']} · {v['action']}向 {v['horizon'] or '至赢'}"

    def report(self,source,done,total):
        self.progress = f'{source} · {done*100/max(total,1):.0f}%'
        if self.closed.wait(.002):
            raise InterruptedError()

    def query(self,args):
        if not self.directory or self.closed.is_set():
            raise ValueError('没有可读取的本机纸上目录')
        if set(args)-{'mode','q','a','b','page','minimum','sort','period','from','to','since','batch'} or any(len(v)>220 for v in args.values()):
            raise ValueError('查询参数无效')
        key = tuple(sorted(args.items()))
        with self.lock:
            cached = self.cache.get(key)
            if cached and time.monotonic()-cached[0]<15:
                return cached[1]
            if key not in self.pending and len(self.pending)<4:
                self.pending[key] = args
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self.worker,daemon=True,name='paper-partners')
                self.thread.start()
            return dict(loading=True,progress=self.progress)

    def worker(self):
        while not self.closed.is_set():
            with self.lock:
                if not self.pending:
                    self.thread = None
                    return
                key = next(iter(self.pending))
            try:
                self.directory.mkdir(exist_ok=True,parents=True)
                with closing(open_index(self.directory/'partner-v1.sqlite3')) as db:
                    result = self.read(db,self.pending[key])
            except Exception as exc:
                self.view = None
                self.last_sync = -100
                result = dict(error=str(exc))
            with self.lock:
                self.pending.pop(key)
                self.cache[key] = time.monotonic(),result
                self.cache.move_to_end(key)
                while len(self.cache)>24: self.cache.popitem(last=False)

    def read(self,db,args):
        now = time.time_ns()//1000
        mode = args.get('mode','smart')
        period = args.get('period','7')
        if period=='custom':
            start,end = date_us(args.get('from')),date_us(args.get('to'),end=True)
            if not start or not end or start>=end: raise ValueError('请选择有效日期范围')
        elif period in ('1','7','30','0'):
            start,end = (now//300_000_000*300_000_000-int(period)*DAY if int(period) else 0),2**63-1
        else: raise ValueError('统计时间无效')
        if time.monotonic()-self.last_sync>=15:
            for c in self.configs: sync_journal(db,c,self.report)
            if self.candle: sync_candles(db,self.candle,self.report)
            self.last_sync = time.monotonic()
        dirty = {r[0] for r in db.execute('SELECT uid FROM dirty')}
        if self.period!=(start,end) or not self.view or dirty:
            self.view = build(db,self.names,start,end,self.report,self.view if self.period==(start,end) else None,dirty)
            self.period = start,end
            with db: db.execute('DELETE FROM dirty')
            with self.lock: self.cache.clear()
        profiles = self.view[1]
        a,b = args.get('a'),args.get('b')
        if a and a not in profiles or b and b not in profiles: raise ValueError('未找到该基准策略')
        search = args.get('q','').strip().lower()
        minimum = max(0,int(args.get('minimum',0)))
        info = dict(updated=now,start=start,end=min(end,now),total=len(profiles))
        if mode=='rank':
            field = args.get('sort','pnl')
            if field not in ('pnl','count','dd','streak'): raise ValueError('排序字段无效')
            rows = [p for p in profiles.values() if p.count>=minimum and search in (p.key+' '+p.name).lower()]
            rows.sort(key=lambda p:(not p.count,getattr(p,field)*(-1 if field in ('pnl','count') else 1),p.key))
            pages = max(1,(len(rows)+29)//30)
            page = min(pages,max(1,int(args.get('page',1))))
            return dict(info,matched=len(rows),page=page,pages=pages,rows=[p.row() for p in rows[30*(page-1):30*page]])
        if mode=='detail' and a and b and a!=b:
            return dict(info,detail=detail(db,profiles[a],profiles[b],max(start,int(args.get('since',0))),min(now,end)))
        if mode not in MODES: raise ValueError('请选择两个不同的策略')
        data = discover(db,self.view,end,mode,a,max(0,int(args.get('batch',0))),max(1,minimum),search)
        for r in data['rows']:
            left,right=profiles[r['a']],profiles[r['b']]
            r.update(left=overlap(db,self.view[0],left,right.start,end).row(),
                     right=overlap(db,self.view[0],right,left.start,end).row())
        return dict(info,**data)

    def stop(self):
        self.closed.set()
        if self.thread: self.thread.join(timeout=3)
