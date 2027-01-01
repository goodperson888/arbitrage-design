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
from .gap_paths import status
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


def history(engine, slot, i, args, keep=False, since=0):
    # One indexed range read for this offset only. Page by scheduled market,
    # including non-fills so late/missing references don't look like losses.
    chunk = args.get('scan') == '1'
    size = 96 if chunk else 20
    before = int(args.get('before') or 2**63-1)
    after = max(since, int(args.get('after') or -1)+1)
    if not 0 <= after <= 2**63-1 or not 0 < before <= 2**63-1:
        raise ValueError('时隙游标超出范围')
    with closing(sqlite3.connect(engine.path.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        if chunk:
            result = {'more':False}
        else:
            count = db.execute('SELECT count(*) FROM plans WHERE m=? AND off=? AND start>=?',(*slot,since)).fetchone()[0]
            result = page(range(count), args, size)
        result['rows'] = rows = []
        for raw, body, alt in db.execute('''SELECT p.codes, m.body, k.codes FROM plans p JOIN markets m ON m.start=p.start
                LEFT JOIN keep_plans k ON k.m=p.m AND k.off=p.off AND k.start=p.start AND ?
                WHERE p.m=? AND p.off=? AND p.start>=? AND p.start<? ORDER BY p.start DESC LIMIT ? OFFSET ?''',
                (keep,*slot,after,before,size+int(chunk),(result.get('page',1)-1)*size)):
            if len(rows) == size:
                result['more'] = True
                break
            code = array('H', zlib.decompress(alt or raw))[i//4*2+i%4 if alt else i]
            market = json.loads(body)
            q = market['quotes'][code]
            item = dict(market=market['market']['marketId'], start=market['market']['startUs'], **q)
            item.update(generation=market['generation'],closed=bool(market.get('settled')),triggered=bool(code))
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
                      'interval','sort','family','id','export','state','funds','pair','brief','scan','before','after'}:
            raise ValueError('不支持其他来源或筛选条件')
        if not args.get('id') and set(args) & {'brief','scan','before','after'}:
            raise ValueError('请指定具体 T123 子项')
        e = getattr(self.manager,'clock',None)
        error = getattr(self.manager,'errors',{}).get(BATCH) or getattr(e,'failure',None)
        if not e or error:
            return dict(ready=False, message=error or 'T123 未启用，请检查纸上批次配置'), None
        s, blocks = e.snapshot
        track = TRACKS.index(args.get('track',TRACKS[0]))
        keep = track < 2 and args.get('funds')=='keep'
        if args.get('id'):
            m, off, *_ = args['id'].split('-')
            slot = int(m), int(off)
            for j, rule in enumerate(e.groups.get(slot,())):
                if identity(slot,rule) != args['id']:
                    continue
                spec = export_rule(slot,rule,track,s['anchor'])
                if args.get('export')=='1':
                    if keep:
                        spec.update(gapFunding='keep',resetAfterGapSec=None,signalGapSec=10)
                    return spec, f"T123-{args['id']}-{TRACKS[track]}.paper.json"
                i = j*4+track
                stats = account(blocks.get(slot),i)
                alt = account(s['keep'][slot],j*2+track) if track<2 and slot in s['keep'] else stats
                a = row(slot,rule,stats,s['generation'])
                b = row(slot,rule,alt,max(s['keepFrom'],alt[8]))
                watch = bool(track<2 and slot in e.fresh and e.fresh[slot][j*2+track])
                if watch:
                    b['observation'] = '再次停止' if b['stopped'] else '满100笔待复核' if b['n']>=100 else '重新积累中'
                return dict(ready=True,spec=spec,account=b if keep else a,started=s['started'],
                            keepFrom=s['keepFrom'],generation=s['generation'],asOf=s['last'],
                            pair=dict(reset=a,keep=b,since=s['keepSince'],fresh=watch,legacy=s['keepFrom']>0) if track<2 else None,
                            history=None if args.get('brief')=='1' else history(e,slot,i,args,keep,s['keepSince'] if watch and keep else 0)), None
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
        return dict(ready=True, started=s['started'], last=s['last'], anchor=s['anchor'],keepSince=s['keepSince'],
                    intervals=e.intervals, matched=matched, settled=settled,
                    **page(rows,args,12 if family else 30)), None

    def _filter(self, e, s, blocks, args, track, family):
        search = args.get('search','').lower().strip()
        minimum, win, pnl, dd, streak, interval = [number(args,k) for k in
            ('minTrades','minWinRate','minPnl','maxDrawdown','maxLoss','interval')]
        state = args.get('state','')
        mode = args.get('funds')=='keep' and track<2
        match = args.get('pair') if track<2 else None
        sort = args.get('sort','variants')
        groups, children = {}, []
        matched = settled = 0
        for slot, rules in e.groups.items():
            if interval and interval != slot[0]:
                continue
            block = blocks.get(slot)
            other = s['keep'].get(slot) if track<2 else None
            watch = e.fresh.get(slot) if track<2 else None
            for j, rule in enumerate(rules):
                fid = rule[-1]
                if family and fid != family or search and search not in searchable(rule):
                    continue
                stats = account(block, j*4+track)
                if mode or match:
                    alt = account(other,j*2+track) if other else stats
                    pending = bool(watch and watch[j*2+track])
                    if pending and mode and match!='pending':
                        # Different observation periods must not compete in the main ranking.
                        continue
                    if match and match != ('pending' if pending else status(stats[9],alt[9])):
                        continue
                    if mode:
                        stats = alt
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
                    children.append((rank,row(slot,rule,stats,max(s['keepFrom'],stats[8]) if mode else s['generation'])))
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
                     best=row(*best,max(s['keepFrom'],best[2][8]) if mode else s['generation']), rank=rank)
                for fid,(count,done,rank,best) in groups.items()]
        rows.sort(key=lambda r:r['name'])
        if sort != 'name':
            rows.sort(key=lambda r:r['count'] if sort=='variants' else r['rank'],reverse=True)
        return rows, matched, settled
