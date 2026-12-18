"""T121 catalogue and causal five-minute candle matching, shared by every window."""
import hashlib
import json
import math
from pathlib import Path
from statistics import median
from threading import Lock

SECOND = 1_000_000
MINUTE = 60 * SECOND
ROUND = 5 * MINUTE
BATCH = 't121-v1'
RULES = dict(symbol='BTCUSDT', intervalSeconds=300, lagMs=1000, orderDelayMs=300,
             maxBookAgeMs=2000, exclusivePriceCap='0.50', excludeLastSeconds=60,
             feeRate='0.07', quantityStep='0.01', settlementHoldSeconds=60,
             gapReset=True, stopAfterFailure=True, stopAfterWin=True, firstSubmissionOnly=True,
             sizing='martin11', levels=11, multiplier=2, baseAmount='1', capital='2047')


def catalogue():
    groups, specs = {}, {}
    for *params, variants in json.loads(Path(__file__).with_name('t121.json').read_text(encoding='utf8')):
        group = str(min(v[0] for v in variants))
        name = ' · '.join(x for x in params if x not in ('全部','无','不限'))
        ids = []
        for sid, action, h, pool, risk in sorted(variants, key=lambda x:(x[1]=='反',x[2] or 6)):
            uid = f'T121_S{sid}_H{h}'
            ids.append(uid)
            specs[uid] = dict(id=uid, signal=sid, group=group, action=action, horizon=h,
                              pool=pool, historicalGapStreak=risk, minRemaining=60, gapReset=True)
        groups[group] = dict(id=group, name=name, params=params, versions=ids)
    if len(groups) != 392 or len(specs) != 937 or len({s['signal'] for s in specs.values()}) != 543:
        raise ValueError('T121 策略清单不完整')
    digest = hashlib.sha256(json.dumps([BATCH, RULES, groups, specs], sort_keys=True).encode()).hexdigest()
    return groups, specs, digest


def match(history, groups):
    """Newest closed bar first. Volume is in BTC, not quote notional."""
    b, prior = history[:2]
    o,h,l,c = [round(b[k]*100) for k in ('open','high','low','close')]
    color = (c>o)-(c<o)
    if not color:
        return {}
    body, span = abs(c-o), h-l
    size = '大' if body*10 >= span*7 else '小' if body*10 < span*3 else '中'
    cone = int(min(o,c)*2 > h+l) - int(max(o,c)*2 < h+l)
    volumes = {'无'}
    prev = [round(x['volume']*1e8) for x in history[1:21]]
    current = round(b['volume']*1e8)
    if min(prev)>0:
        for label, base in [('均量',sum(prev)),('中位量',20*median(prev))]:
            for mult in (1.5,2,3,4,5):
                if 20*current >= mult*base:
                    volumes.add(f'{label}{mult}倍')
    col = '阳' if color==1 else '阴'
    if cone:
        wick = min(o,c)-l if cone==1 else h-max(o,c)
        shapes = {p for p, d, n in [('P1',span,3),('P2',span,4),('P3',wick,3),('P4',wick,4)] if body*n<d}
        colors = {'不限',col,'同色' if cone==color else '异色'}
        zones = {'全部'}
        edge = l if cone==1 else -h
        old = round(prior['low' if cone==1 else 'high']*100)*cone
        if edge < old:
            zones.add('破位')
            if c*cone > old:
                zones.update(('收回','全收回' if o*cone>old else '仅收盘收回'))
            else:
                zones.add('未收回')
        else:
            zones.add('未破' if edge>old else '相等')
        for n in (2,3,4):
            for sign, label in ((1,'同向'),(-1,'反向')):
                if all((a['close']-a['open'])*cone*sign>0 for a in history[1:n+1]):
                    zones.add(f'前{n}连{label}')
    hits = {}
    for group, row in groups.items():
        family, volume, shape, side, tint, zone = row['params']
        if volume not in volumes:
            continue
        if family in ('爆量','基准'):
            if shape in ('全部',size) and side in ('双向',col+'线'):
                hits[group] = color
        elif (cone and shape in shapes and tint in colors and zone in zones and
              side in ('双向','涨锥' if cone==1 else '跌锥')):
            hits[group] = cone
    return hits


class CandleBuffer:
    def __init__(self):
        self.lock = Lock()
        self.minutes = {}
        self.revision = 0

    def accept(self, bar, received):
        t = int(bar['openUs'])
        if t % MINUTE or bar['endUs'] != t+MINUTE or received < t+MINUTE or bar.get('volume') is None:
            return
        prices = {k:float(bar[k]) for k in ('open','high','low','close','volume')}
        if not all(math.isfinite(x) and x>0 for x in prices.values()):
            return
        if not prices['low'] <= min(prices['open'],prices['close']) <= max(prices['open'],prices['close']) <= prices['high']:
            return
        with self.lock:
            if t not in self.minutes:
                self.minutes[t] = dict(prices, received=received)
                if len(self.minutes)>130:
                    del self.minutes[min(self.minutes)]
                self.revision += 1

    def history(self, start):
        with self.lock:
            bars = [self.minutes.get(start-i*MINUTE) for i in range(105,0,-1)]
        if not all(bars):
            return [], 0, sum(bool(x) for x in bars)
        candles = []
        for i in range(100,-1,-5):
            block = bars[i:i+5]
            candles.append(dict(open=block[0]['open'],close=block[-1]['close'],
                                low=min(x['low'] for x in block),high=max(x['high'] for x in block),
                                volume=sum(round(x['volume']*1e8) for x in block)/1e8))
        return candles, max(start+SECOND,max(r['received'] for r in bars)), 105
