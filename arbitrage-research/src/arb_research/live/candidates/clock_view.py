"""T123-only projections. Never resolve a generic paper source or a backtest CSV."""
from array import array
from contextlib import closing
from functools import lru_cache
import json
import math
import sqlite3
import threading
import zlib

from .clock_engine import account
from .clock_rules import BATCH, TRACKS, title, identity, export_rule, directions


@lru_cache(maxsize=6000)
def searchable(rule):
    ref, mode, word, family = rule
    return ' '.join((title(ref,mode,word),word,directions(ref,word),family_title(family))).lower()


@lru_cache(maxsize=512)
def family_title(family):
    ref, mode, word = family.split('-')
    return title(int(ref), int(mode), word)


def number(args, key):
    if not args.get(key):
        return None
    v = float(args[key])
    if not math.isfinite(v):
        raise ValueError('无效数字')
    return v


def page(rows, args, size):
    pages = max(1, (len(rows)+size-1)//size)
    p = max(1, min(pages, int(args.get('page',1))))
    return dict(rows=rows[(p-1)*size:p*size], total=len(rows), page=p, pages=pages)


def row(slot, rule, stats, generation):
    n, wins, net, peak, dd, step, longest, across, gen, stopped = stats
    return dict(id=identity(slot,rule), family=rule[-1], name=title(*rule[:3]), word=rule[2],
                minutes=slot[0], offset=slot[1], n=n, wins=wins, net=net, dd=dd,
                roi=net/20.47, wr=wins*100/n if n else None, longest=longest,
                step=step if gen==generation or stopped else 0, across=across,
                stopped=('', '11 连亏停单', '余额不足停单')[stopped])


def history(engine, slot, i, args):
    # One indexed range read for this offset only. Page by scheduled market,
    # including non-fills so late/missing references don't look like losses.
    size = 20
    with closing(sqlite3.connect(engine.path.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        count = db.execute('SELECT count(*) FROM plans WHERE m=? AND off=?',slot).fetchone()[0]
        result = page(range(count), args, size)
        result['rows'] = rows = []
        for raw, body in db.execute('''SELECT p.codes, m.body FROM plans p JOIN markets m ON m.start=p.start
                WHERE p.m=? AND p.off=? ORDER BY p.start DESC LIMIT ? OFFSET ?''',
                (*slot,size,(result['page']-1)*size)):
            code = array('H', zlib.decompress(raw))[i]
            market = json.loads(body)
            q = market['quotes'][code]
            item = dict(market=market['market']['marketId'], start=market['market']['startUs'], **q)
            if not code:
                item['reason'] = '未触发（参考缺失、等待上局或已停单）'
            elif 'fill' in q and market.get('settled'):
                winner = market['label']['winner']
                item.update(winner=winner, settled=market['settled'],
                            pnl=(float(q['fill']['quantity']) if winner==q['side'] else 0)-float(q['fill']['cost']))
            rows.append(item)
    return result


class ClockView:
    def __init__(self, manager):
        self.manager = manager
        self.lock = threading.Lock()
        self.cache = {}

    def query(self, args):
        if set(args)-{'page','track','search','minTrades','minWinRate','minPnl','maxDrawdown','maxLoss',
                      'interval','sort','family','id','export','state'}:
            raise ValueError('不支持其他来源或筛选条件')
        e = getattr(self.manager,'clock',None)
        error = getattr(self.manager,'errors',{}).get(BATCH) or getattr(e,'failure',None)
        if not e or error:
            return dict(ready=False, message=error or 'T123 未启用，请检查纸上批次配置'), None
        s, blocks = e.snapshot
        track = TRACKS.index(args.get('track',TRACKS[0]))
        if args.get('id'):
            m, off, *_ = args['id'].split('-')
            slot = int(m), int(off)
            for j, rule in enumerate(e.groups.get(slot,())):
                if identity(slot,rule) != args['id']:
                    continue
                spec = export_rule(slot,rule,track,s['anchor'])
                if args.get('export')=='1':
                    return spec, f"T123-{args['id']}-{TRACKS[track]}.paper.json"
                i = j*4+track
                return dict(ready=True, spec=spec, account=row(slot,rule,account(blocks.get(slot),i),s['generation']),
                            history=history(e,slot,i,args)), None
            raise ValueError('未找到此 T123 子项')
        family = args.get('family')
        cache_key = (s['revision'],s['generation'],tuple(sorted((k,v) for k,v in args.items() if k!='page')))
        with self.lock:
            if cache_key not in self.cache:
                result = self._filter(e, s, blocks, args, track, family)
                if len(self.cache) >= 8:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[cache_key] = result
            rows, matched, settled = self.cache[cache_key]
        return dict(ready=True, started=s['started'], last=s['last'], anchor=s['anchor'],
                    intervals=e.intervals, matched=matched, settled=settled,
                    **page(rows,args,12 if family else 30)), None

    def _filter(self, e, s, blocks, args, track, family):
        search = args.get('search','').lower().strip()
        minimum, win, pnl, dd, streak, interval = [number(args,k) for k in
            ('minTrades','minWinRate','minPnl','maxDrawdown','maxLoss','interval')]
        state = args.get('state','')
        sort = args.get('sort','variants')
        groups, children = {}, []
        matched = settled = 0
        for slot, rules in e.groups.items():
            if interval and interval != slot[0]:
                continue
            block = blocks.get(slot)
            for j, rule in enumerate(rules):
                fid = rule[-1]
                if family and fid != family or search and search not in searchable(rule):
                    continue
                stats = account(block, j*4+track)
                n, wins, net, _, draw, _, longest, _, _, stopped = stats
                if ((minimum and n<minimum) or (win is not None and (not n or wins*100 < win*n)) or
                        (pnl is not None and (not n or net<pnl)) or (dd is not None and draw>dd) or
                        (streak is not None and longest>streak) or (state=='active' and stopped) or
                        (state=='stopped' and not stopped)):
                    continue
                matched += 1
                settled += bool(n)
                rank = (bool(n), wins/n if n else 0, n) if sort=='winrate' else (
                    (bool(n), -draw, n) if sort=='drawdown' else (bool(n), net, n))
                if family:
                    children.append((rank,row(slot,rule,stats,s['generation'])))
                    continue
                group = groups.get(fid)
                if group is None:
                    group = groups[fid] = [0,0,None,None]
                group[0] += 1
                group[1] += bool(n)
                if group[2] is None or group[2] < rank:
                    group[2], group[3] = rank, (slot,rule,stats)
        if family:
            children.sort(key=lambda x:x[0],reverse=True)
            return [r for _,r in children],matched,settled
        rows = [dict(id=fid, name=family_title(fid), count=count, settled=done,
                     best=row(*best,s['generation']), rank=rank)
                for fid,(count,done,rank,best) in groups.items()]
        rows.sort(key=lambda r:r['name'])
        if sort != 'name':
            rows.sort(key=lambda r:r['count'] if sort=='variants' else r['rank'],reverse=True)
        return rows, matched, settled
