"""One cached public CLOB metadata reader for every V2-aligned paper account."""
import asyncio
from copy import deepcopy
import threading

import httpx

from ...execution.venue_fok import number, OrderRejected, SHARE_DECIMALS

CLOB = 'https://clob.polymarket.com'


def parse_metadata(market, raw, books, now):
    if not isinstance(raw, dict) or not isinstance(raw.get('fd'), dict):
        raise OrderRejected('missing_fee', '市场没有明确返回fd.r/fd.e；不假定零费率')
    rate = number(raw['fd'].get('r'), minimum=0, maximum=1)
    exponent = number(raw['fd'].get('e'), minimum=0, maximum=10)
    tick = number(raw.get('mts'))
    if tick not in SHARE_DECIMALS:
        raise OrderRejected('unsupported_tick', 'CLOB市场价格步长不受V2支持')
    result = dict(status='ready', marketId=market['marketId'], conditionId=market['conditionId'],
                  tokenByOutcome=dict(market['tokenByOutcome']), atUs=now,
                  rate=str(rate), exponent=str(exponent), source='CLOB /clob-markets + /book', books={})
    for side, token in market['tokenByOutcome'].items():
        book = books.get(side, {})
        if str(book.get('asset_id')) != str(token) or book.get('market') != market['conditionId']:
            raise OrderRejected('metadata_identity', '公开盘口执行参数的市场或Token不匹配')
        book_tick = number(book.get('tick_size'))
        if book_tick != tick:
            raise OrderRejected('metadata_tick_conflict', '市场与盘口价格步长不同，等待刷新')
        result['books'][side] = dict(tokenId=token, tickSize=str(book_tick),
            minShares=str(number(book.get('min_order_size'), minimum='.000001')))
    return result


class ExecutionMetadata:
    def __init__(self, observer=None, *, traffic=None, book_context=None, book_observer=None):
        self.book_context, self.book_observer = book_context, book_observer
        self.check_errors = 0
        self.traffic = traffic
        self.lock = threading.Lock()
        self.value = None
        self.generation = 0
        self.status = dict(status='waiting', reason='等待本场公开执行参数')
        self.observer = observer

    def snapshot(self, market, now):
        with self.lock:
            value, status = deepcopy(self.value), dict(self.status)
        if value and market and value['marketId'] == market['marketId'] and (
                value['conditionId'] == market['conditionId'] and value['tokenByOutcome'] == market['tokenByOutcome']):
            age = now - value['atUs']
            if 0 <= age <= 30_000_000:
                return value
            return dict(status='expired', reason='执行参数超过30秒或校时发生变化', atUs=value['atUs'])
        return {**status, 'status': 'waiting' if status['status'] == 'ready' else status['status']}

    def invalidate(self, reason):
        with self.lock:
            self.value = None
            self.generation += 1
            self.status = dict(status='waiting', reason=reason)

    async def refresh(self, client, market, clock):
        with self.lock:
            generation = self.generation
            # gather can leave a sibling request running after an HTTP error.
            attempt = self._book_attempt = object()
        urls = [CLOB + '/clob-markets/' + market['conditionId']]
        urls.extend(CLOB + '/book?token_id=' + str(token) for token in market['tokenByOutcome'].values())

        def report(side, before, response):
            if generation != self.generation or attempt is not self._book_attempt:
                return
            try:
                after = self.book_context(market['tokenByOutcome'][side])
                raw, headers = None, {}
                if response is None:
                    after = dict(after, checkError='完整盘口请求失败')
                elif response.status_code != 200:
                    after = dict(after, checkError=f'完整盘口请求失败（HTTP {response.status_code}）')
                else:
                    try:
                        raw, headers = response.json(), response.headers
                    except ValueError:
                        after = dict(after, checkError='完整盘口响应格式无效')
                self.book_observer(market, side, raw, headers, before, after)
            except Exception:
                # Diagnostics must not change success or failure of parameter refresh.
                self.check_errors += 1

        async def fetch(url, side=None):
            # Reuse the two public responses. No extra poll, no credentials.
            before = None
            if side and self.book_observer and self.book_context:
                token = market['tokenByOutcome'][side]
                try:
                    before = self.book_context(token)
                except Exception:
                    self.check_errors += 1
            if before is None:
                response = await client.get(url)
            else:
                try:
                    response = await client.get(url, headers={'Cache-Control': 'no-cache', 'Pragma': 'no-cache'})
                except httpx.RequestError:
                    report(side, before, None)
                    raise
                report(side, before, response)
            if self.traffic is not None:
                self.traffic.http('EXECUTION', response)
            return response

        responses = await asyncio.gather(fetch(urls[0]), *(fetch(url, side) for url, side in
                                         zip(urls[1:], market['tokenByOutcome'])))
        for response in responses:
            response.raise_for_status()
        books = {side: response.json() for side, response in zip(market['tokenByOutcome'], responses[1:])}
        value = parse_metadata(market, responses[0].json(), books, clock())
        with self.lock:
            if generation != self.generation:
                return False  # A newer tick-size event invalidated the in-flight response.
            self.value = value
            self.status = dict(status='ready', atUs=value['atUs'])
        if self.observer is not None:
            await asyncio.to_thread(self.observer, deepcopy(value))
        return True

    async def run(self, proxy, market_supplier, stop_event, clock):
        next_refresh, identity, retry = 0, None, 1
        async with httpx.AsyncClient(proxy=proxy, timeout=8) as client:
            while not stop_event.is_set():
                market, now = market_supplier(), clock()
                current = None if not market else (market['conditionId'], tuple(sorted(market['tokenByOutcome'].items())))
                if current != identity:
                    self.invalidate('市场切换，等待本场执行参数')
                    identity, next_refresh, retry = current, 0, 1
                if market and (now >= next_refresh or self.snapshot(market, now)['status'] == 'expired'):
                    try:
                        accepted = await self.refresh(client, market, clock)
                        next_refresh, retry = clock() + (15_000_000 if accepted else 500_000), 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        with self.lock:
                            self.value = None
                            self.status = dict(status='failed', reason=f'{type(exc).__name__}: {exc}'[:240], atUs=clock())
                        next_refresh = clock() + retry * 1_000_000
                        retry = min(15, retry * 2)
                elif market and self.snapshot(market, now)['status'] == 'waiting':
                    # Tick-size invalidation must not wait for the periodic TTL.
                    next_refresh = 0
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=.5)
                except asyncio.TimeoutError:
                    pass
