"""Opt-in, independent paper FOK books. No credentials, ledger or live feed imports."""

import asyncio
from decimal import Decimal, InvalidOperation
from time import monotonic

import httpx

from ..portable_strategy.liquidity import fresh
from .candidates.execution_metadata import CLOB
from .paper_book_health import validate_snapshot

POLICY = 'paper-rest-fok-v1'


def _identity(market, side, context):
    return (
        market['conditionId'],
        market['tokenByOutcome'][side],
        context['market'],
        context['connection'],
        context['clockRound'],
        context['metadataGeneration'],
    )


def _available(market, context):
    return (
        context['synced']
        and context['live']
        and context['connection']
        and context['market'] == market['marketId']
        and context['atUs'] < market['endUs']
    )


class ReserveBooks:
    """Event-loop owned. Each side has at most one proof and one request in flight.

    No mutation of the streaming book. Server Date proves this complete response
    only. Its raw version can be old on a quiet market, but cannot go backwards.
    """

    def __init__(self, context, traffic):
        self.context, self.traffic = context, traffic
        self.cache, self.status, self.watermarks = {}, {}, {}
        self.next_try, self.failures = {}, {}
        self.requests = 0

    def retain_versions(self, market, versions):
        """The WS baseline resets on reconnect; REST must not forget a newer version."""
        for side, token in market.token_by_outcome.items():
            identity = (market.condition_id, token, market.market_id)
            old, version = self.watermarks.get(side, (None, 0))
            self.watermarks[side] = identity, max(version if old == identity else 0, versions.get(token, 0))

    def accept(self, market, side, before, after, raw, headers):
        identity = _identity(market, side, after)
        if (
            not _available(market, before)
            or not _available(market, after)
            or _identity(market, side, before) != identity
        ):
            raise ValueError('切场、连接、校时或参数变化')
        proof, levels = validate_snapshot(
            raw, headers, market=market, side=side, before=before, after=after, require_recent_version=False
        )
        source = proof['sourceUs']
        last_id, last_source = self.watermarks.get(side, (None, 0))
        if last_id == identity[:3] and source < last_source:
            raise ValueError('完整盘口版本回退')
        at = after['atUs']
        book = dict(
            freshnessSource='clob_rest_snapshot',
            sourceUs=proof['dateUs'],
            receivedUs=at,
            requestedUs=before['atUs'],
            verifiedUs=at,
            rawSourceUs=source,
            rawReceivedUs=at,
            tickSize=proof['tick'],
            minShares=proof['minShares'],
            bookHash=proof['hash'],
            tokenId=identity[1],
            clockUncertaintyUs=after['uncertaintyUs'],
            clockRound=after['clockRound'],
            rttMs=proof['rttMs'],
        )
        if not fresh(book, at):
            raise ValueError('核验时间超过2秒')
        for name in ('asks', 'bids'):
            book[name] = tuple(
                (str(p), str(levels[name][p])) for p in sorted(levels[name], reverse=name == 'bids')
            )
        self.cache[side] = identity, after['sequence'], book
        self.watermarks[side] = identity[:3], source
        self.status[side] = dict(marketId=market['marketId'], atUs=at, status='核验通过', rawSourceUs=source)

    def select(self, market, ws, metadata, now):
        selected = dict(ws)
        if (
            not market
            or metadata.get('status') != 'ready'
            or any(metadata.get(k) != market[k] for k in ('marketId', 'conditionId', 'tokenByOutcome'))
        ):
            return selected
        for side, token in market['tokenByOutcome'].items():
            if side not in self.cache:
                continue
            ctx = self.context(token)
            identity, seq, book = self.cache[side]
            # Never stamp a newer/same-ms WS replacement with the old proof.
            if (
                not _available(market, ctx)
                or _identity(market, side, ctx) != identity
                or ctx['watermark'] > book['rawSourceUs']
                or (ctx['sequence'] != seq and ctx['watermark'] == book['rawSourceUs'])
                or not fresh(book, now)
            ):
                self.cache.pop(side)
                continue
            if fresh(ws.get(side), now):  # even empty, thin or outside the strategy cap
                continue
            try:
                rules = metadata['books'][side]
                match = rules['tokenId'] == token and all(
                    Decimal(rules[k]) == Decimal(book[k]) for k in ('tickSize', 'minShares')
                )
            except (InvalidOperation, KeyError, TypeError, ValueError):
                match = False
            if not match:
                self.cache.pop(side)
                self.status[side] = dict(marketId=market['marketId'], atUs=now, status='步长或最小份额变化')
                continue
            selected[side] = dict(book, wsSourceUs=ctx['askSourceUs'], wsReceivedUs=ctx['askReceivedUs'])
        return selected

    async def poll(self, client, market, side):
        token = market['tokenByOutcome'][side]
        before = self.context(token)
        ws = dict(
            sourceUs=before['askSourceUs'],
            receivedUs=before['askReceivedUs'],
            clockUncertaintyUs=before['uncertaintyUs'],
        )
        if (
            not _available(market, before)
            or fresh(ws, before['atUs'])
            or monotonic() < self.next_try.get(side, 0)
        ):
            return
        self.requests += 1
        self.next_try[side] = monotonic() + 1
        try:
            response = await client.get(
                CLOB + '/book',
                params={'token_id': token},
                headers={'Cache-Control': 'no-cache, no-store', 'Pragma': 'no-cache'},
            )
            after = self.context(token)
            if self.traffic is not None:
                self.traffic.http('EXECUTION', response)
            if response.status_code != 200:
                raise ValueError(f'HTTP {response.status_code}')
            self.accept(market, side, before, after, response.json(), response.headers)
            self.failures[side] = 0
        except Exception as exc:
            self.cache.pop(side, None)
            retries = self.failures[side] = min(5, self.failures.get(side, 0) + 1)
            self.next_try[side] = monotonic() + 2 ** (retries - 1)
            self.status[side] = dict(
                marketId=market['marketId'],
                atUs=before['atUs'],
                status=str(exc)[:80] if isinstance(exc, ValueError) else type(exc).__name__,
            )

    async def run(self, proxy, supplier, stop):
        async with httpx.AsyncClient(proxy=proxy, timeout=1.2) as client:
            while not stop.is_set():
                market = supplier()
                if market:
                    await asyncio.gather(
                        *(self.poll(client, market, side) for side in market['tokenByOutcome'])
                    )
                await asyncio.sleep(0.2)


def book_evidence(book):
    if not book:
        return {'freshnessSource': 'missing'}
    result = {
        k: book[k]
        for k in (
            'sourceUs',
            'receivedUs',
            'requestedUs',
            'verifiedUs',
            'rawSourceUs',
            'rawReceivedUs',
            'wsSourceUs',
            'wsReceivedUs',
            'tickSize',
            'minShares',
            'bookHash',
            'tokenId',
            'clockRound',
            'clockUncertaintyUs',
            'rttMs',
        )
        if k in book
    }
    result['freshnessSource'] = book.get('freshnessSource', 'market_stream')
    if book.get('asks'):
        result['bestAsk'], result['bestAskShares'] = book['asks'][0]
    return result
