"""Incremental multi-timeframe features fed by the existing Binance connection.

No historical research files are needed at runtime. Network warm-up only obtains
public candles; observed close receipt times are retained for causal decisions.
"""
from collections import deque
from copy import deepcopy
import asyncio
import json
import math
from pathlib import Path
import threading

import httpx

from .feed import REST, clock_us
from .indicators import MINUTE


class Trend:
    def __init__(self, period=14, factor=3., state=None):
        self.period, self.factor = period, factor
        self.s = state or dict(previous=None, seed=[], atr=None, upper=None,
                               lower=None, direction=None, confirmed=False)

    def push(self, bar):
        s, previous = self.s, self.s['previous']
        if previous and previous['endUs'] != bar['openUs']:
            self.__init__(self.period, self.factor)
            s, previous = self.s, None
        tr = bar['high'] - bar['low']
        if previous:
            tr = max(tr, abs(bar['high'] - previous['close']), abs(bar['low'] - previous['close']))
        if s['atr'] is None:
            s['seed'].append(tr)
            if len(s['seed']) == self.period:
                s['atr'] = math.fsum(s['seed']) / self.period
        else:
            s['atr'] = (s['atr'] * (self.period - 1) + tr) / self.period
        flip = None
        if s['atr'] is not None:
            middle = (bar['high'] + bar['low']) / 2
            upper, lower = middle + self.factor * s['atr'], middle - self.factor * s['atr']
            s['upper'] = upper if s['upper'] is None or upper < s['upper'] or previous['close'] > s['upper'] else s['upper']
            s['lower'] = lower if s['lower'] is None or lower > s['lower'] or previous['close'] < s['lower'] else s['lower']
            old = s['direction']
            if old is None:
                s['direction'] = 'DOWN'
            elif old == 'DOWN' and bar['close'] > s['upper']:
                s['direction'] = 'UP'
            elif old == 'UP' and bar['close'] < s['lower']:
                s['direction'] = 'DOWN'
            if old is not None and old != s['direction']:
                flip, s['confirmed'] = s['direction'], True
        s['previous'] = dict(bar)
        return dict(barEndUs=bar['endUs'], close=bar['close'], atr=s['atr'],
                    direction=s['direction'] if s['confirmed'] and s['atr'] and s['atr'] > 0 else None,
                    flip=flip if s['atr'] and s['atr'] > 0 else None)


class InventoryIndicators:
    def __init__(self, path: Path):
        self.path, self.lock = path, threading.RLock()
        self.trends = {(tf, period, factor): Trend(period, factor)
                       for tf in (1, 5, 15) for period in (14,)
                       for factor in (1.5, 2., 3.)}
        self.trends[(1, 10, 3.)] = Trend(10, 3.)
        self.rows, self.ema = {}, {}
        self.ema_state = {tf: dict(seed=[], value=None, previousEnd=None) for tf in (15, 60)}
        self.last_end = {tf: 0 for tf in (1, 5, 15, 60)}
        self.warm_frames = set()
        self.minutes, self.five = {}, {}
        self.status, self.error = 'warming', None
        if path.exists():
            saved = json.loads(path.read_text())
            if saved['version'] != 1:
                raise ValueError('unknown inventory indicator state version')
            for key, value in saved['trends'].items():
                tf, period, factor = key.split(':')
                self.trends[(int(tf), int(period), float(factor))].s = value
            self.rows, self.ema = saved['rows'], saved['ema']
            self.ema_state = {int(k): v for k, v in saved['emaState'].items()}
            self.last_end = {int(k): v for k, v in saved['lastEnd'].items()}
            self.minutes, self.five = saved['minutes'], saved['five']
            self.warm_frames = set(saved.get('warmFrames', []))

    def _push(self, tf, bar, received):
        if bar['endUs'] <= self.last_end[tf]:
            return
        for (frame, period, factor), trend in self.trends.items():
            if frame == tf:
                key = f'{tf}:{period}:{factor:g}'
                row = {**trend.push(bar), 'receivedUs': received, 'timeframe': tf}
                self.rows[key] = (self.rows.get(key, []) + [row])[-3:]
        if tf in self.ema_state:
            s = self.ema_state[tf]
            if s['previousEnd'] != bar['openUs']:
                s = dict(seed=[], value=None, previousEnd=None)
            previous = s['value']
            if previous is None:
                s['seed'].append(bar['close'])
                if len(s['seed']) == 20:
                    s['value'] = math.fsum(s['seed']) / 20
            else:
                s['value'] += 2 / 21 * (bar['close'] - s['value'])
            ready = previous is not None and s['value'] is not None
            direction = ('UP' if bar['close'] > s['value'] else 'DOWN' if bar['close'] < s['value'] else None) if ready else None
            row = dict(barEndUs=bar['endUs'], receivedUs=received, direction=direction,
                       value=s['value'], close=bar['close'], timeframe=tf)
            self.ema[str(tf)] = (self.ema.get(str(tf), []) + [row])[-3:]
            s['previousEnd'], self.ema_state[tf] = bar['endUs'], s
        self.last_end[tf] = bar['endUs']
        if tf == 5:
            self.five[str(bar['openUs'])] = {**bar, 'receivedUs': received}
            self.five = dict(sorted(self.five.items(), key=lambda x: int(x[0]))[-32:])

    def accept_bar(self, bar, received):
        """Observer called once per closed minute, including REST replay."""
        with self.lock:
            self.minutes[str(bar['openUs'])] = dict(bar)
            self.minutes = {k: v for k, v in self.minutes.items() if int(k) >= bar['openUs'] - 61 * MINUTE}
            self._push(1, bar, received)
            for tf in (5, 15, 60):
                if bar['endUs'] % (tf * MINUTE):
                    continue
                start = bar['endUs'] - tf * MINUTE
                rows = [self.minutes.get(str(start + i * MINUTE)) for i in range(tf)]
                if all(rows):
                    merged = dict(openUs=start, endUs=bar['endUs'], open=rows[0]['open'],
                                  close=rows[-1]['close'], high=max(r['high'] for r in rows),
                                  low=min(r['low'] for r in rows))
                    self._push(tf, merged, received)

    async def warmup(self, proxy):
        delay = 1
        while True:
            try:
                async with httpx.AsyncClient(proxy=proxy, timeout=15) as client:
                    for tf, interval in ((5, '5m'), (15, '15m'), (60, '1h')):
                        response = await client.get(REST, params=dict(symbol='BTCUSDT', interval=interval, limit=500))
                        response.raise_for_status()
                        received = clock_us()
                        with self.lock:
                            # A new timeframe must start from the complete REST
                            # prefix, not a few concurrent minute-derived bars.
                            cold = tf not in self.warm_frames
                            if cold:
                                for key in self.trends:
                                    if key[0] == tf:
                                        self.trends[key] = Trend(key[1], key[2])
                                        self.rows.pop(f'{key[0]}:{key[1]}:{key[2]:g}', None)
                                self.last_end[tf] = 0
                                if tf in self.ema_state:
                                    self.ema_state[tf] = dict(seed=[], value=None, previousEnd=None)
                                    self.ema.pop(str(tf), None)
                            for row in response.json():
                                bar = dict(openUs=int(row[0]) * 1000, endUs=(int(row[0]) + tf * 60_000) * 1000,
                                           open=float(row[1]), high=float(row[2]), low=float(row[3]), close=float(row[4]))
                                if bar['endUs'] <= received:
                                    self._push(tf, bar, received)
                            self.warm_frames.add(tf)
                self.status, self.error = 'live', None
                await asyncio.to_thread(self.checkpoint)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status, self.error = 'reconnecting', f'{type(exc).__name__}: {exc}'
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)

    def checkpoint(self):
        with self.lock:
            saved = dict(version=1, trends={f'{tf}:{period}:{factor:g}': t.s for (tf, period, factor), t in self.trends.items()},
                         rows=self.rows, ema=self.ema, emaState=self.ema_state,
                         lastEnd=self.last_end, minutes=self.minutes, five=self.five,
                         warmFrames=sorted(self.warm_frames))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps(saved, allow_nan=False), encoding='utf-8')
            temporary.replace(self.path)

    def snapshot(self):
        with self.lock:
            return dict(status=self.status, error=self.error, rows=deepcopy(self.rows),
                        ema=deepcopy(self.ema), five=deepcopy(self.five))
