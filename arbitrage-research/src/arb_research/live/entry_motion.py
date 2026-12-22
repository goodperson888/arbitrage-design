"""Small as-of ask history per feed, never per strategy. Prices in 1/10000."""
from collections import deque
from ..execution_telemetry.contract import decimal


def motion(current, prior):
    if current is None or prior is None:
        return '缺测'
    if not 3000 <= current <= 5000:
        return '区间外'
    if prior < 3000:
        return '低位上穿'
    if prior > 5000:
        return '高位回落'
    delta = current - prior
    if not delta:
        return '横盘'
    return ('大幅' if abs(delta) >= 500 else '中幅' if abs(delta) >= 300 else '小幅') + ('上涨' if delta > 0 else '回落')


class AskTrail:
    def __init__(self):
        self.key = None
        self.frames = deque(maxlen=128)

    @staticmethod
    def _ask(book, now):
        if not book or not book.get('asks') or 'crossed_book' in book.get('flags', ()):
            return None
        if any(not book.get(k) or not 0 <= now - int(book[k]) <= 2_000_000
               for k in ('sourceUs', 'receivedUs')):
            return None
        p = decimal(book['asks'][0][0])
        return int(p*10000) if p and 0 < p < 1 else None

    def update(self, market, books, feed, now, *, deltas=False):
        sync = feed.get('timeSync') or {}
        key = (market and market.get('marketId'), sync.get('generation'))
        if not key[0] or sync.get('status') != 'synced':
            self.frames.clear()
            return {}
        if key != self.key or (self.frames and now < self.frames[-1][0]):
            self.key = key
            self.frames.clear()
        prices = {}
        for side in ('UP', 'DOWN'):
            try:
                prices[side] = self._ask(books.get(side), now)
            except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError):
                prices[side] = None
        if not self.frames or now-self.frames[-1][0] >= 50_000:
            self.frames.append((now, prices))
        result = {s:{} for s in prices}
        for seconds in (1,3,5):
            at = now - seconds*1_000_000
            old = next(((ts, v) for ts,v in reversed(self.frames) if ts <= at), None)
            for side, p in prices.items():
                prior = old[1][side] if old and at-old[0] <= 750_000 else None
                result[side][f'move{seconds}'] = motion(p, prior)
                if deltas and p is not None and prior is not None:
                    result[side][f'delta{seconds}'] = p - prior
        return result
