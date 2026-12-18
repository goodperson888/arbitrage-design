"""Synthetic, local-only benchmark and interactive dashboard fixture."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter,time_ns
import json
import sys

from arb_research.live.combinations import CombinationObserver
from arb_research.live.partner_service import PartnerService
from arb_research.live.partner_index import open_index
from .test_partner_research import fixture,trade,append


def bench(name,call,n=1):
    values=[]
    for _ in range(n):
        t=perf_counter()
        result=call()
        values.append((perf_counter()-t)*1000)
    print(name,'median/p95 ms',*[round(sorted(values)[int(n*q)],3) for q in (.5,.95)],flush=True)
    return result


def run(folder,n,serve=False):
    config=fixture(folder,n)
    start=time_ns()//1000-1500*300000000
    markets=1000
    participants=3 if n==81 else 50
    for m in range(markets):
        rows=[]
        for k in range(participants):
            i=(m*7+k)%n
            rows.extend(trade(i,f'm{m}',start+m*300000000,'UP' if i%2 else 'DOWN',1+m%7,
                              'UP' if m%3 else 'DOWN',start))
        append(config,sorted(rows,key=lambda r:r['atUs']))
    if serve:
        from arb_research.live.dashboard import DashboardServer
        server=DashboardServer(lambda:{'service':{'status':'ready'}},port=0,data_dir=folder,combination_sources=[dict(config,source='demo')])
        server.start()
        try: input(f'http://127.0.0.1:{server.port}/#partners\n')
        finally: server.stop()
        return
    print(n,'strategies',participants*markets,'settlements')
    if n==81:
        def old():
            observer=CombinationObserver(config['journal'],config['definitions'])
            while observer.status!='ready':
                observer.refresh()
                if observer.status=='error': raise RuntimeError(observer.error)
            return observer
        obs=bench('old cold',old)
        obs.stop()
        obs=bench('old warm',old)
        bench('old list',lambda:obs.query(mode='all',sort='pnl',page_size=30),30)
        bench('old detail',lambda:obs.index.detail('martin11','S0','S1'),30)
    def new():
        svc=PartnerService(folder,[config])
        with closing(open_index(folder/'partner-v1.sqlite3')) as db:
            assert svc.read(db,{'mode':'rank'})['total']==n
        return svc
    svc=bench('new cold',new)
    svc=bench('new warm',new)
    with closing(open_index(folder/'partner-v1.sqlite3')) as db:
        for name,args in [('rank',dict(mode='rank')),('batch',dict(mode='smart')),('anchor',dict(mode='reverse',a='inventory/S0')),
                          ('detail',dict(mode='detail',a='inventory/S0',b='inventory/S1'))]:
            bench(name,lambda:json.dumps(svc.read(db,args)),30)
        append(config,trade(0,'new',start+markets*300000000,start=start))
        if n==81:
            bench('old incremental',obs.refresh)
            print('old index bytes',obs.checkpoint.path.stat().st_size)
            obs.stop()
        svc.last_sync=-100
        bench('new incremental + ranking',lambda:svc.read(db,dict(mode='rank')))
    print('new index bytes',(folder/'partner-v1.sqlite3').stat().st_size)


if __name__=='__main__':
    for size in ([81] if '--serve' in sys.argv else [81,1081]):
        with TemporaryDirectory() as folder: run(Path(folder),size,'--serve' in sys.argv)
