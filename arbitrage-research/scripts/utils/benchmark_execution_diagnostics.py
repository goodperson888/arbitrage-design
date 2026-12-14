"""Synthetic, temporary-only diagnostic cost measurement. Never starts a trader."""
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'src'))
from arb_research.execution_telemetry import ExecutionTelemetry


def benchmark(accounts=1000):
    with tempfile.TemporaryDirectory(prefix='arb-execution-benchmark-') as name:
        directory = Path(name)
        observer = ExecutionTelemetry(directory)
        at = 1_800_000_122_000_000
        calls = []
        started = time.perf_counter()
        for i in range(accounts):
            before = time.perf_counter()
            observer.record(dict(kind='filled', source='synthetic', mode='paper', accountId=str(i),
                strategyId='benchmark', definitionHash='fixed', marketId='fixture', side='UP',
                firstUs=at, decisionUs=at, atUs=at, endUs=at+100_000_000, anchorUs=at,
                referenceAsk='.40', referenceMid='.39', quantity='2.4', cost='.98', fee='.02', vwap='.4',
                timeBasis='simulated_fill', clockSynced=True))
            calls.append((time.perf_counter()-before)*1000)
        snapshot_calls = []
        for seconds in (1, 3, 5, 10):
            now = at+seconds*1_000_000
            books = {side: dict(asks=[['.41', '10000']], bids=[['.39', '10000']],
                     sourceUs=now, receivedUs=now) for side in ('UP', 'DOWN')}
            before = time.perf_counter()
            observer.snapshot(dict(marketId='fixture'), books, dict(timeSync=dict(status='synced')), now)
            snapshot_calls.append((time.perf_counter()-before)*1000)
        observer.snapshot(None, {}, {}, at+101_000_000, {'fixture': dict(winner='UP')})
        if not observer.flush(timeout=30):
            raise RuntimeError(observer.status())
        duration = time.perf_counter()-started
        before = time.perf_counter()
        data = observer.query(source='synthetic', account='0')
        query_ms = (time.perf_counter()-before)*1000
        health = observer.status()
        observer.close()
        disk = sum(p.stat().st_size for p in directory.iterdir() if p.is_file())
        return dict(accounts=accounts, orders=accounts, pointsPerOrder=4,
            callerMedianMs=statistics.median(calls), callerP95Ms=sorted(calls)[int(accounts*.95)],
            sharedSnapshotMaxMs=max(snapshot_calls), backgroundAndEnqueueSeconds=duration,
            singleAccountReadMs=query_ms, databaseAndHealthBytes=disk,
            orderObservedPoints=len(data['items'][0]['markouts']), health=health)


if __name__ == '__main__':
    print(json.dumps(benchmark(), ensure_ascii=False, indent=2))
