"""Lightweight settled-market masks for discovery, exact cash flows on demand."""
from collections import defaultdict
from decimal import Decimal as D
from heapq import nlargest

from .pair_performance import performance

DAY = 86400_000_000
MODES = ('smart','reverse','exclusive','loss','high','similar')


class Profile:
    def __init__(self, uid, key, name, start, stop, gaps):
        self.uid, self.key, self.name = uid,key,name
        self.start,self.stop,self.gaps = start,stop,gaps
        self.play = self.up = self.won = self.high = self.seven = self.nine = 0
        self.recovery = self.loss_period = 0
        self.count = self.wins = self.streak = self.longest = 0
        self.pnl = self.peak = self.dd = 0.
        self.first = None
        self.slices = {}

    def add(self, bit, side, level, pnl, won):
        self.play |= bit
        if side=='UP': self.up |= bit
        if won: self.won |= bit
        if level>=5: self.high |= bit
        if level>=7: self.seven |= bit
        if level>=9: self.nine |= bit
        self.count += 1
        self.wins += int(won)
        self.streak = 0 if won else self.streak+1
        self.longest = max(self.longest,self.streak)
        self.pnl += float(pnl)
        self.peak = max(self.peak,self.pnl)
        self.dd = max(self.dd,self.peak-self.pnl)

    def row(self):
        return dict(key=self.key,name=self.name,start=self.start,stop=self.stop,gaps=self.gaps,
                    count=self.count,wins=self.wins,dd=self.dd,pnl=self.pnl,streak=self.longest)


def load_profile(db,markets,p,start,end):
    days = markets.setdefault(None,{})
    daily = defaultdict(float)
    for mid,side,level,pnl,winner,entered in db.execute('''SELECT market,side,level,pnl,winner,entered
        FROM fills JOIN markets ON markets.id=fills.market WHERE owner=? AND entered>=? AND entered<?
        AND released<? ORDER BY entered''',(p.uid,start,end,end)):
        if p.first is None: p.first = entered
        slot = markets.setdefault(mid,len(markets))
        p.add(1<<slot,side,level,pnl,side==winner)
        daily[(entered+8*3600_000_000)//DAY] += float(pnl)
    for day,value in daily.items():
        mask = 1<<days.setdefault(day,len(days))
        if value>0: p.recovery |= mask
        if value<0: p.loss_period |= mask
    return p


def overlap(db,markets,p,start,end):
    if p.first is None or p.first>=start: return p
    if start not in p.slices:
        if len(p.slices)>=4: p.slices.pop(next(iter(p.slices)))
        part = Profile(p.uid,p.key,p.name,p.start,p.stop,p.gaps)
        p.slices[start] = load_profile(db,markets,part,start,end)
    return p.slices[start]


def build(db, names, start, end, progress, previous=None, changed=None):
    # One bit per distinct market across all sources, independent of ingestion order.
    # Reuse the market mapping for incremental updates to a fixed window.
    if previous is None:
        markets,profiles = {},{}
    else:
        markets,profiles = previous
    rows = db.execute('SELECT id,name,start,stop,gaps FROM owners').fetchall()
    if previous: rows = [r for r in rows if r[0] in changed]
    for i,(uid,key,born,stop,gaps) in enumerate(rows):
        if i%50==0: progress('汇总已结算场次',i,len(rows))
        if key not in names: continue
        p = Profile(uid,key,names[key],born,stop,gaps)
        profiles[key] = load_profile(db,markets,p,start,end)
    for key,name in names.items():
        if key not in profiles:
            profiles[key] = Profile(None,key,name,0,None,0)
    return markets,profiles


def compare(a,b,mode):
    both = a.play & b.play
    union = a.play | b.play
    n = union.bit_count()
    opposite = (both & (a.up ^ b.up)).bit_count()
    only = (a.play ^ b.play).bit_count()
    together = (a.high & b.high).bit_count()
    same = both.bit_count()-opposite
    losses = (both & ~(a.won|b.won)).bit_count()
    # A loss day and B profitable day are compared separately from same-market hedges.
    relief = (a.loss_period & b.recovery).bit_count()+(b.loss_period & a.recovery).bit_count()
    exposed = min(a.high.bit_count(),b.high.bit_count())
    if not n: return None
    scores = {'reverse':opposite, 'exclusive':only*min(a.count,b.count)/n,
              'loss':relief, 'high':(exposed-together)/(1+together), 'similar':same/n,
              'smart':(opposite+only*.2+relief-losses-2*together)/n * min(1,n/30)}
    score = scores[mode]
    if score<=0: return None
    return dict(a=a.key,b=b.key,score=score,markets=n,opposite=opposite,only=only,same=same,
                high=together,losses=losses,relief=relief,similar=same/n)


def discover(db,view,end,mode,anchor='',batch=0,minimum=1,search=''):
    markets,profiles = view
    active = [p for p in profiles.values() if p.count>=minimum and not p.stop]
    active.sort(key=lambda p:(-p.count,p.key))
    if anchor:
        anchors = [profiles[anchor]] if not profiles[anchor].stop else []
    else:
        anchors = active[batch*12:batch*12+12]
    def candidates():
        skip = set()
        for a in anchors:
            for b in active:
                if b.key==a.key or b.key in skip or (search and search not in (b.key+' '+b.name).lower()): continue
                left = overlap(db,markets,a,b.start,end)
                right = overlap(db,markets,b,a.start,end)
                if min(left.count,right.count)<minimum: continue
                row = compare(left,right,mode)
                if row: yield row
            if not search or search in (a.key+' '+a.name).lower(): skip.add(a.key)
    return dict(rows=nlargest(30,candidates(),key=lambda x:(x['score'],x['markets'])),
                active=len(active),anchors=len(anchors),batches=max(1,(len(active)+11)//12))


def detail(db,a,b,start,end):
    start = max(start,a.start,b.start)
    end = min(end,a.stop+1 if a.stop else end,b.stop+1 if b.stop else end)
    trades = defaultdict(dict)
    flows,capital = defaultdict(lambda:[D(0),D(0)]),defaultdict(lambda:D(0))
    for j,p in enumerate((a,b)):
        for mid,at,side,level,cost,release,pnl in db.execute('''SELECT market,entered,side,level,cost,released,pnl
            FROM fills WHERE owner=? AND entered>=? AND entered<? AND released<? ORDER BY entered''',(p.uid,start,end,end)):
            trades[mid][j]=(at,release,side,level,D(pnl))
            flows[release][j] += D(pnl)
            capital[at] += D(cost)
            capital[release] -= D(cost)
    offset = loss = worst = locked = max_locked = D(0)
    single = [D(0),D(0)]
    counts = defaultdict(int)
    for market in trades.values():
        loss += sum(max(D(0),-x[4]) for x in market.values())
        worst = max(worst,-sum(x[4] for x in market.values()))
        if len(market)==1:
            j = next(iter(market))
            single[j]+=market[j][4]
            counts['only'+str(j)]+=1
            continue
        x,y = market[0],market[1]
        if x[4]*y[4]>0: counts['won' if x[4]>0 else 'lost']+=1
        if max(x[0],y[0])<min(x[1],y[1]):
            for threshold in (5,7,9):
                if min(x[3],y[3])>=threshold: counts['level'+str(threshold)]+=1
            if x[2]!=y[2]:
                counts['opposite']+=1
                offset += min(max(-x[4],D(0)),max(y[4],D(0)))+min(max(-y[4],D(0)),max(x[4],D(0)))
            else: counts['same']+=1
    for at in sorted(capital):
        locked += capital[at]
        max_locked = max(locked,max_locked)
    totals,peaks,dds = [D(0)]*3,[D(0)]*3,[D(0)]*3
    curve, trough = [],D(0)
    during = [D(0),D(0)]
    for at in sorted(flows):
        x,y = flows[at]
        for j in (0,1):
            if totals[j]<peaks[j]: during[j]+=flows[at][1-j]
        for j,delta in enumerate((x,y,x+y)):
            totals[j]+=delta
            peaks[j]=max(peaks[j],totals[j])
            dds[j]=max(dds[j],peaks[j]-totals[j])
        trough = min(trough,totals[2])
        curve.append(dict(atUs=at,a=float(totals[0]),b=float(totals[1]),combined=float(totals[2]),drawdown=float(peaks[2]-totals[2])))
    metrics = performance(totals[2],peaks[2],trough,dds[2],worst)
    return dict(metrics,start=start,end=end,a=a.row(),b=b.row(),markets=len(trades),counts=dict(counts),
                pnl=list(map(float,totals)),dd=list(map(float,dds)),single=list(map(float,single)),
                during=list(map(float,during)),offset=float(offset),rate=float(offset/loss) if loss else None,
                maxLocked=float(max_locked),curve=curve[-300:])
