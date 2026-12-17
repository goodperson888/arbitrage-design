"""Bounded download counters. No payloads, endpoints or proxy settings leave the meter."""
from __future__ import annotations

from collections import Counter, deque
import json
from pathlib import Path
import threading
import time
from uuid import uuid4


class DownloadMeter:
    def __init__(self):
        self.identity = uuid4().hex
        self.start = time.monotonic()
        self.total = Counter()
        self.seconds = deque()
        self.lock = threading.Lock()

    def _expire(self, second):
        while self.seconds and self.seconds[0][0] <= second - 60:
            self.seconds.popleft()

    def add(self, source, size):
        if not size:
            return
        with self.lock:
            second = int(time.monotonic())
            if not self.seconds or self.seconds[-1][0] != second:
                self._expire(second)
                self.seconds.append((second, Counter()))
            self.seconds[-1][1][source] += size
            self.total[source] += size

    def http(self, source, response):
        # httpx and requests expose the body length *before* decompression.
        size = getattr(response, 'num_bytes_downloaded', None)
        if size is None:
            try:
                size = response.raw.tell()
            except (AttributeError, OSError, ValueError):
                return
        if type(size) is int and size > 0:
            self.add(source, size)

    def websocket(self, source):
        from websockets.asyncio.client import ClientConnection
        meter = self

        class MeasuredConnection(ClientConnection):
            def data_received(self, data):
                # After TLS, before WebSocket decompression, including frame headers.
                meter.add(source, len(data))
                super().data_received(data)

        return MeasuredConnection

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            self._expire(int(now))
            recent = Counter()
            for _, bucket in self.seconds:
                recent.update(bucket)
            return dict(id=self.identity, seconds=round(now - self.start, 2),
                        total=dict(self.total), recent=dict(recent))


def _latest(path: Path):
    # Use local file time, independent of each worker's corrected exchange clock.
    try:
        info = path.stat()
        if not -2 <= time.time() - info.st_mtime <= 15 or info.st_size > 2_000_000:
            return None
        state = json.loads(path.read_bytes())
        if state['service']['status'] != 'stopped' and isinstance(state['traffic'], dict):
            return state['traffic']
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def traffic_report(paper, root):
    """One latest snapshot per worker. Paired feeds have a single meter ID."""
    workers = []
    meters = {}

    def record(scope, item):
        if not isinstance(item, dict):
            return
        identity = item.get('id')
        seconds = item.get('seconds')
        if not isinstance(identity, str) or type(seconds) not in (int, float) or not 0 <= seconds < 1e10:
            return
        if not all(isinstance(item.get(k), dict) for k in ('recent', 'total')):
            return
        previous = meters.get(identity)
        if previous is not None:
            if {scope, previous['scope']} == {'5m', '15m'}:
                previous['scope'] = scope = 'shared'
            if previous['seconds'] >= seconds:
                return
        meters[identity] = dict(scope=scope, seconds=seconds, total=item['total'], recent=item['recent'])

    record('paper', paper)
    if root is not None:
        for scope, folder in [('5m', 'cross_market_validation'), ('15m', 'cross_market_validation_15m'),
                              ('gate', 'gate_monitor')]:
            data = _latest(root / folder / 'state/latest.json')
            if data is None:
                continue
            workers.append(scope)
            record(scope, data)
            # If one period restarted independently, its peer still owns the
            # original meter. Only matching IDs prove the feed is still shared.
            record(scope, data.get('shared'))
    rows = []
    for meter in meters.values():
        for source, size in meter['total'].items():
            recent = meter['recent'].get(source, 0)
            if type(size) is int and type(recent) is int and 0 <= recent <= size:
                rows.append(dict(scope=meter['scope'], source=source, total=size,
                                 recent=recent, seconds=meter['seconds']))
    rows.sort(key=lambda row: (-row['recent'], -row['total']))
    return dict(workers=workers, shared=any(m['scope'] == 'shared' for m in meters.values()), rows=rows)
