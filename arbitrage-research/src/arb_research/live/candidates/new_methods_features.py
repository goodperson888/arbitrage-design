"""Bounded causal inputs shared by all prospective new-method accounts."""
from collections import Counter, deque
from copy import deepcopy
import math
import threading

SECOND = 1_000_000
MINUTE = 60 * SECOND
ROUND = 5 * MINUTE
HISTORY = 10 * SECOND
SIDES = ('UP', 'DOWN')


def finite(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def market_id(market):
    return str(market.get('marketId') or market.get('slug') or market.get('id') or '')


def fresh(value, at_us):
    """The research model accepts no future source-clock tolerance."""
    try:
        return bool(value and all(0 <= at_us-int(value[key]) <= 2*SECOND
                                  for key in ('sourceUs', 'receivedUs')))
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def _at(rows, at_us):
    for row in reversed(rows):
        if row.get('availableUs', row['receivedUs']) <= at_us:
            return row if not row.get('unavailable') and fresh(row, at_us) else None
    return None


def _copy_book(row):
    # Cache book rows contain scalar metadata and two-scalar level lists.
    # Copy those directly instead of recursively walking every decimal string.
    result = dict(row)
    if 'asks' in row:
        result['asks'] = [list(level) for level in row['asks']]
    return result


def books_at(data, market, at_us):
    """Return only actual snapshots available at this historical decision time."""
    pair = data.get('books', {}).get(market_id(market), {})
    return {side: _copy_book(row) for side in SIDES
            if (row := _at(pair.get(side, ()), at_us)) is not None}


def spot_at(data, at_us):
    return _at(data.get('spots', ()), at_us)


class NewMethodFeatures:
    """No disk, network or trading calls; event ingestion has bounded work.

    Books are accepted by the host's 20 Hz worker, never by its socket reader.
    Identical source/receipt/content identities do not create extra snapshots.
    Closed candles retain their actual arrival time, including REST warm-up.
    """
    def __init__(self):
        self.lock = threading.RLock()
        self.minutes, self.five, self.sigma = {}, {}, {}
        self.spots = deque(maxlen=8192)
        self.books = {}
        self.trades = deque(maxlen=8192)
        self.trade_ids, self.trade_id_queue = set(), deque()
        self.audit = Counter()

    def accept_bar(self, bar, received_us):
        try:
            start, end, received = int(bar['openUs']), int(bar['endUs']), int(received_us)
            opening, closing = finite(bar['open']), finite(bar['close'])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if (start < 0 or start % MINUTE or end != start+MINUTE or end > received or
                opening is None or closing is None or min(opening, closing) <= 0):
            return False
        row = dict(openUs=start, endUs=end, open=opening, close=closing,
                   receivedUs=received, availableUs=max(end+SECOND, received))
        with self.lock:
            if start in self.minutes:
                self.audit['duplicate_or_revised_bar'] += 1
                return False
            self.minutes[start] = row
            self.minutes = dict(sorted(self.minutes.items())[-512:])
            prior, returns, receipts, sigma = None, deque(maxlen=60), deque(maxlen=61), {}
            for candle in self.minutes.values():
                if prior is None or candle['openUs'] != prior['endUs']:
                    returns.clear()
                    receipts.clear()
                if prior is not None and candle['openUs'] == prior['endUs']:
                    returns.append(math.log(candle['close']/prior['close']))
                receipts.append(candle['receivedUs'])
                sigma[candle['endUs']] = dict(
                    barEndUs=candle['endUs'],
                    availableUs=max(candle['endUs']+SECOND, max(receipts)),
                    sigma60=math.sqrt(math.fsum(x*x for x in returns)/60) if len(returns) == 60 else None)
                prior = candle
            self.sigma = sigma
            first = start-start % ROUND
            five = [self.minutes.get(first+i*MINUTE) for i in range(5)]
            if all(five):
                self.five[first] = dict(openUs=first, endUs=first+ROUND,
                    open=five[0]['open'], close=five[-1]['close'],
                    receivedUs=max(r['receivedUs'] for r in five),
                    availableUs=max(first+ROUND+SECOND, max(r['receivedUs'] for r in five)))
                self.five = dict(sorted(self.five.items())[-40:])
            self.audit['accepted_bars'] += 1
        return True

    def accept_spot(self, price, source_us, received_us):
        price = finite(price)
        try:
            source, received = int(source_us), int(received_us)
        except (TypeError, ValueError, OverflowError):
            return False
        if price is None or price <= 0 or min(source, received) <= 0:
            return False
        row = dict(price=price, sourceUs=source, receivedUs=received)
        with self.lock:
            if self.spots and row == self.spots[-1]:
                return False
            if self.spots and received < self.spots[-1]['receivedUs']:
                self.audit['regressing_spot_receipt'] += 1
                return False
            self.spots.append(row)
            while self.spots and self.spots[0]['receivedUs'] < received-HISTORY:
                self.spots.popleft()
            self.audit['accepted_spots'] += 1
        return True

    def accept_books(self, market, books, now_us):
        key = market_id(market)
        if not key:
            return False
        accepted = False
        books = books if isinstance(books, dict) else {}
        with self.lock:
            pair = self.books.setdefault(key, {side: deque(maxlen=512) for side in SIDES})
            for side in SIDES:
                history = pair[side]
                book = books.get(side)
                if not book:
                    accepted |= self._unavailable_book(history, now_us, 'missing_book', book)
                    continue
                try:
                    source, received = int(book['sourceUs']), int(book['receivedUs'])
                    raw_levels = [(str(p), str(q)) for p, q in book['asks']]
                    levels = [(finite(p), finite(q)) for p, q in raw_levels]
                except (KeyError, TypeError, ValueError, OverflowError):
                    self.audit['invalid_books'] += 1
                    accepted |= self._unavailable_book(history, now_us, 'invalid_book', book)
                    continue
                if (min(source, received) <= 0 or received > now_us or
                        not levels or any(p is None or q is None or not 0 < p < 1 or q <= 0 for p, q in levels)):
                    self.audit['invalid_books'] += 1
                    accepted |= self._unavailable_book(history, now_us, 'invalid_book', book)
                    continue
                # Preserve exact decimal strings for the host's money/depth
                # calculation; floats are only the feature-validation view.
                row = dict(asks=sorted([list(level) for level in raw_levels], key=lambda x: float(x[0])),
                           sourceUs=source, receivedUs=received)
                previous = history[-1] if history else {}
                previous_receipt = previous.get('lastValidReceivedUs', previous.get('receivedUs', 0))
                if history and received < previous_receipt:
                    self.audit['regressing_book_receipt'] += 1
                    accepted |= self._unavailable_book(history, now_us, 'regressing_book_receipt', book)
                    continue
                if previous and not previous.get('unavailable') and all(previous.get(key) == value for key, value in row.items()):
                    continue
                floor = now_us if previous.get('unavailable') else previous.get('availabilityFloorUs')
                if floor is not None:
                    # A reconnect snapshot may carry an earlier real receipt.
                    # Keep that timestamp, but never backfill the outage.
                    row.update(availabilityFloorUs=floor,
                               availableUs=max(received, now_us if received < floor else floor))
                history.append(row)
                self.audit['accepted_books'] += 1
                accepted = True
            for history in pair.values():
                while len(history) > 1 and history[0].get('availableUs', history[0]['receivedUs']) < now_us-HISTORY:
                    history.popleft()
            # At a market boundary only the active and immediately prior pair
            # can still be useful to the one-second decision worker.
            while len(self.books) > 2:
                self.books.pop(next(iter(self.books)))
        return accepted

    def _unavailable_book(self, history, now_us, reason, book):
        """Record an observed outage without changing real packet timestamps."""
        previous = history[-1] if history else {}
        if previous.get('unavailable') and previous.get('reason') == reason:
            return False
        marker = dict(unavailable=True, reason=reason, availableUs=now_us,
                      sourceUs=0, receivedUs=now_us,
                      lastValidReceivedUs=previous.get('lastValidReceivedUs', previous.get('receivedUs', 0)))
        if isinstance(book, dict):
            for key in ('sourceUs', 'receivedUs'):
                try:
                    marker[key] = int(book[key])
                except (KeyError, ValueError, TypeError, OverflowError):
                    pass
        history.append(marker)
        self.audit['unavailable_books'] += 1
        return True

    def accept_trade(self, event):
        """Keep reported BUY/SELL evidence; never infer its aggressor side."""
        if not isinstance(event, dict) or not isinstance(event.get('payload'), dict):
            return False
        try:
            payload = event['payload']
            event_id = str(event['eventId'] or '')
            market = str(event['marketId'] or '')
            source, received = int(event['sourceTimeUs']), int(event['receivedTimeUs'])
            outcome = str(event.get('outcome') or payload.get('outcome') or '').upper()
            side = str(payload.get('side') or '').upper()
            price, size = finite(payload['price']), finite(payload['size'])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        with self.lock:
            if event_id in self.trade_ids:
                self.audit['duplicate_trade_id'] += 1
                return False
            self.trade_ids.add(event_id)
            self.trade_id_queue.append(event_id)
            if len(self.trade_id_queue) > 16384:
                self.trade_ids.remove(self.trade_id_queue.popleft())
            if (event.get('eventType') != 'TRADE' or not event_id or not market or
                    min(source, received) <= 0 or not 0 <= received-source <= 2*SECOND or
                    outcome not in SIDES or side not in ('BUY', 'SELL') or
                    price is None or size is None or not 0 < price < 1 or size <= 0):
                self.audit['invalid_trade'] += 1
                return False
            if self.trades and received < self.trades[-1]['receivedUs']:
                self.audit['regressing_trade_receipt'] += 1
                return False
            self.trades.append(dict(eventId=event_id, marketId=market,
                sourceUs=source, receivedUs=received, outcome=outcome, side=side, price=price, size=size))
            while self.trades and self.trades[0]['receivedUs'] < received-HISTORY:
                self.trades.popleft()
            self.audit['accepted_trades'] += 1
        return True

    def snapshot(self, now_us):
        with self.lock:
            cutoff = now_us-HISTORY
            return dict(version=1, atUs=now_us,
                minutes=deepcopy(list(self.minutes.values())),
                five=deepcopy(list(self.five.values())),
                sigma=deepcopy(list(self.sigma.values())),
                spots=deepcopy([r for r in self.spots if cutoff <= r['receivedUs'] <= now_us]),
                books={key: {side: [_copy_book(r) for r in rows
                                   if cutoff <= r.get('availableUs', r['receivedUs']) <= now_us]
                             for side, rows in pair.items()} for key, pair in self.books.items()},
                trades=deepcopy([r for r in self.trades if cutoff <= r['receivedUs'] <= now_us]),
                audit=dict(self.audit))
