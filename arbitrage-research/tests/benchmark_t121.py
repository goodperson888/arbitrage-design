"""Local synthetic T121 benchmark. Uses only a temporary account database."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

from arb_research.live.candidates.candle_engine import CandleEngine, encode
from arb_research.live.candidates.candle_view import query
from .test_t121_paper import NOW, tick, warm


def bench(name, call, n=100):
    values = []
    for _ in range(n):
        t = perf_counter()
        result = call()
        values.append((perf_counter()-t)*1000)
    values.sort()
    print(name, 'median/p95 ms', round(values[n//2],3),round(values[int(n*.95)],3))
    return result


def run(path):
    e = CandleEngine(path,NOW)
    try:
        warm(e)
        bench('activate',lambda:tick(e,1),1)
        bench('fill',lambda:tick(e,1.3),1)
        print('fills',len(e.held),'quotes',len(e.quotes))
        for i in range(2,360):
            tick(e,i)
        bench('settle',lambda:tick(e,360,labels={'example':dict(winner='DOWN',receivedUs=NOW+360000000)}),1)
        ids = list(e.specs)
        body = e.db.execute("SELECT body FROM events WHERE kind='SETTLED' LIMIT 1").fetchone()[0]
        with e.db:
            e.db.executemany('INSERT INTO events(rule,kind,at_us,body) VALUES (?,?,?,?)',
                             ((ids[i%len(ids)],'SETTLED',NOW+i,body) for i in range(500000)))
    finally:
        e.close()
    e = bench('restart',lambda:CandleEngine(path,NOW+360000000),1)
    try:
        manager = SimpleNamespace(candle=e,errors={})
        for name,args in [('list',dict(filters='[{"field":"balanceStatus","op":"eq","value":"active"}]')),
                          ('chart',dict(id=ids[0])),('trades',dict(id=ids[0],tab='trades'))]:
            payload = bench(name,lambda:encode(query(manager,args)[0]).encode())
            print(name,len(payload),'bytes')
    finally:
        e.close()


if __name__=='__main__':
    with TemporaryDirectory() as folder:
        run(Path(folder))
