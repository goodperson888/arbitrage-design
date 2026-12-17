"""Incremental multi-timeframe features fed by the existing Binance connection.

No historical research files are needed at runtime. Network warm-up only obtains
public candles; observed close receipt times are retained for causal decisions.
"""
from collections import deque
from copy import deepcopy
import asyncio
import json
from pathlib import Path
import threading

import httpx

from .feed import REST, clock_us
from .indicators import MINUTE
from ...portable_strategy.features import FeatureState, Trend


class InventoryIndicators(FeatureState):
    def __init__(self, path: Path, *, traffic=None):
        self.traffic = traffic
        self.path, self.lock = path, threading.RLock()
        self.write_lock = threading.Lock()
        self._snapshot = None
        super().__init__()
        self.warm_frames = set()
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

    def accept_bar(self, bar, received):
        """Observer called once per closed minute, including REST replay."""
        with self.lock:
            super().accept_bar(bar, received)
            self._snapshot = None

    async def warmup(self, proxy):
        delay = 1
        while True:
            try:
                async with httpx.AsyncClient(proxy=proxy, timeout=15) as client:
                    for tf, interval in ((5, '5m'), (15, '15m'), (60, '1h')):
                        response = await client.get(REST, params=dict(symbol='BTCUSDT', interval=interval, limit=500))
                        if self.traffic is not None:
                            self.traffic.http("KLINES", response)
                        response.raise_for_status()
                        received = clock_us()
                        with self.lock:
                            self._snapshot = None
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
        # Serialize writers, but never block closed-candle ingestion on disk I/O.
        with self.write_lock:
            with self.lock:
                saved = json.dumps(dict(version=1, trends={f'{tf}:{period}:{factor:g}': t.s for (tf, period, factor), t in self.trends.items()},
                             rows=self.rows, ema=self.ema, emaState=self.ema_state,
                             lastEnd=self.last_end, minutes=self.minutes, five=self.five,
                             warmFrames=sorted(self.warm_frames)), allow_nan=False)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(saved, encoding='utf-8')
            temporary.replace(self.path)

    def snapshot(self):
        with self.lock:
            # Reuse detached, read-only inputs between actual candle updates.
            if self._snapshot is None:
                self._snapshot = dict(rows=deepcopy(self.rows), ema=deepcopy(self.ema), five=deepcopy(self.five))
            return dict(self._snapshot, status=self.status, error=self.error)
