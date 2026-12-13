"""Synthetic offline benchmark; temp ledgers only, no sockets or user data.

From repo root: PYTHONPATH=arbitrage-research/src python
arbitrage-research/tests/benchmark_retry_paper.py
"""
import json
import math
from pathlib import Path
import statistics
import tempfile
from time import perf_counter

from arb_research.live.candidates.batches import PaperBatchManager

SECOND = 1_000_000
MINUTE = 60*SECOND
START = 1_800_000_000*SECOND
CONFIG = Path(__file__).parents[1]/'configs/research/paper_batches_v1.json'


def run(include_retry, *, thin):
    with tempfile.TemporaryDirectory(prefix='paper-retry-bench-') as name:
        root = Path(name)
        payload = json.loads(CONFIG.read_text())
        if not include_retry:
            payload['batches'] = [b for b in payload['batches'] if not b.get('retryPolicy')]
        config = root/'config.json'
        config.write_text(json.dumps(payload))
        manager = PaperBatchManager(root/'batches', config, START+120*SECOND)
        if manager.errors:
            raise RuntimeError(manager.errors)
        size_before = sum(p.stat().st_size for p in root.rglob('accounts.ndjson'))
        for i in range(-90, 2):
            start = START+i*MINUTE
            opening = 100+0.01*i+math.sin(i)*.08
            bar = dict(openUs=start, endUs=start+MINUTE, open=opening, close=opening+.02)
            manager.accept_bar(bar, start+MINUTE+SECOND)
        market = dict(marketId='benchmark-market', conditionId='c', startUs=START,
                      endUs=START+300*SECOND, tokenByOutcome=dict(UP='u', DOWN='d'))
        durations = []
        for i in range(120, 240):
            for offset in (0, 300_000):
                now = START+i*SECOND+offset
                price = .40+(i % 5)*.003
                size = '.001' if thin else '100000'
                books = {side: dict(sourceUs=now, receivedUs=now,
                    asks=[[str(price), size], ['.43', size], ['.46', size], ['.51', size]])
                    for side in ('UP', 'DOWN')}
                metadata = dict(status='ready', marketId=market['marketId'], conditionId='c',
                    tokenByOutcome=market['tokenByOutcome'], atUs=now-100_000, rate='.07', exponent='1',
                    books={s: dict(tokenId=t, minShares='1', tickSize='.01') for s, t in market['tokenByOutcome'].items()})
                spot = dict(price=102+i*.02, sourceUs=now, receivedUs=now)
                feed = dict(timeSync=dict(status='synced'), executionMetadata=metadata, spot=spot,
                            opens={str(START): dict(price=100, receivedUs=START+SECOND)})
                rows = {}
                for tf, period, factor in {(s['timeframe'], s['period'], s['factor'])
                        for e in manager.engines.values() for s in e.specs.values() if s['mode'] != 'NEW'}:
                    end = now//(tf*MINUTE)*(tf*MINUTE)
                    rows[f'{tf}:{period}:{factor:g}'] = [dict(barEndUs=end, receivedUs=end,
                        timeframe=tf, atr=1, close=100, flip='UP', direction='UP')]
                data = dict(rows=rows, five={}, ema={str(tf): [dict(barEndUs=now//(tf*MINUTE)*(tf*MINUTE),
                    receivedUs=now//(tf*MINUTE)*(tf*MINUTE), timeframe=tf, direction='UP')] for tf in (15, 60)})
                started = perf_counter()
                manager.tick(market, books, feed, data, {}, now, full_books=books)
                durations.append((perf_counter()-started)*1000)
        if manager.errors:
            raise RuntimeError(manager.errors)
        accounts = [a for e in manager.engines.values() for a in e.accounts.values()]
        checks = sum(a.get('retryStats', {}).get('checks', 0) for a in accounts)
        snapshots = manager.retry_signals.evaluations
        manager.close()
        size_after = sum(p.stat().st_size for p in root.rglob('accounts.ndjson'))
        return dict(accounts=len(accounts), thinDepth=thin, ticks=len(durations),
            medianTickMs=round(statistics.median(durations), 3),
            p95TickMs=round(sorted(durations)[int(.95*(len(durations)-1))], 3),
            totalMsPerSimulatedSecond=round(sum(durations)/120, 3),
            addedLedgerBytes=size_after-size_before,
            filled=sum(a['fills'] for a in accounts), retryChecks=checks,
            sharedRetrySignalEvaluations=snapshots)


if __name__ == '__main__':
    print(json.dumps({scenario: {mode: run(mode == 'withRetry', thin=scenario == 'thin')
        for mode in ('before', 'withRetry')} for scenario in ('liquid', 'thin')}, indent=2))
