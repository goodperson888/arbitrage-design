from contextlib import closing
import json
import time
from pathlib import Path

import pytest

from arb_research.live.candidates.candle_engine import CandleEngine
from arb_research.live.partner_service import PartnerService
from arb_research.live.partner_index import open_index
from arb_research.live.data_hub.registry import Registry
from .test_data_hub import export, import_file
from .test_t121_paper import NOW, tick, warm


def fixture(path,n=2):
    return dict(journal=path/'accounts.ndjson',source='inventory',fingerprint='v1',
                definitions=[dict(id=f'S{i}',name=f'策略{i}') for i in range(n)])


def trade(i,market,at,side='UP',level=1,winner='DOWN',start=NOW):
    cost=2**(level-1)
    account=dict(rule=f'S{i}',sizing='martin11',step=level-1,startedUs=start,
                 position=dict(executionUs=at,market=dict(endUs=at+5_000_000)))
    row=dict(type='FILLED',atUs=at,fingerprint='v1',accountId=f'S{i}',account=account,
             marketId=market,side=side,cost=str(cost),quantity=str(2*cost),fee='0')
    return [row,dict(row,type='SETTLED',atUs=at+10_000_000,account=dict(account,position=None),
                     winner=winner,won=side==winner,pnl=str(cost if side==winner else -cost))]


def append(config,rows):
    with config['journal'].open('a') as f:
        for r in rows: f.write(json.dumps(r)+'\n')


def test_partners_exact_and_incremental(tmp_path):
    cfg=fixture(tmp_path)
    append(cfg,trade(0,'first',NOW,level=7)+trade(1,'first',NOW,'DOWN',level=5))
    svc=PartnerService(tmp_path,[cfg])
    args=dict(period='0',mode='detail',a='inventory/S0',b='inventory/S1')
    with closing(open_index(tmp_path/'index.db')) as db:
        result=svc.read(db,args)['detail']
        assert result['offset']==16 and result['maxDrawdown']==48 and result['rate']==.25
        assert result['counts']=={'level5':1,'opposite':1} and result['maxLocked']==80
        assert len(result['curve'])==1
        assert svc.read(db,dict(period='0',mode='reverse'))['rows'][0]['opposite']==1
        append(cfg,trade(1,'second',NOW+300000000,'UP'))
        svc.last_sync=-100
        assert svc.read(db,args)['detail']['single']==[0,-1]
        assert svc.read(db,dict(period='0',mode='loss'))['rows'][0]['relief']==1
        assert svc.read(db,dict(period='0',mode='rank'))['rows'][0]['pnl']==15
        assert db.execute('SELECT count(*) FROM fills').fetchone()[0]==3
        with cfg['journal'].open('wb') as f: f.write(b'{}\n')
        svc.last_sync=-100
        with pytest.raises(ValueError,match='截断'): svc.read(db,args)


def test_cross_batch_and_transfer(tmp_path):
    root=tmp_path/'live_monitor'
    engine=CandleEngine(root/'candidates/batches/t121-v1',NOW)
    try:
        cfg=fixture(tmp_path)
        append(cfg,trade(0,'example',NOW,'DOWN'))
        warm(engine)
        tick(engine,1)
        tick(engine,1.3)
        for i in range(2,361):
            tick(engine,i,labels={'example':dict(winner='DOWN',receivedUs=NOW+360000000)} if i==360 else {})
        svc=PartnerService(root,[cfg,dict(cfg,source='retry',executionProfile='v2-fok-v1')],engine)
        assert len(svc.names)==939 and not (root/'partner-v1.sqlite3').exists()
        args=dict(period='0',mode='detail',a='inventory/S0',b='t121-v1/T121_S73_H4')
        try:
            for _ in range(200):
                r=svc.query(args)
                if not r.get('loading'): break
                time.sleep(.01)
            assert 'error' not in r,r
            assert r['detail']['counts']['opposite']==1
        finally: svc.stop()
        data=(tmp_path,root,None,NOW)
        exported=export(data,tmp_path,incremental=True)
        assert exported['records']==937+145
        registry=Registry(tmp_path/'registry')
        import_file(registry,exported['path'])
        assert registry.query()['pagination']['total']==937
        assert export(data,tmp_path,incremental=True)['records']==0
        assert export(data,tmp_path,periods=[15])['records']==0
    finally: engine.close()


def test_discovery_ignores_pre_activation_and_uses_common_minimum(tmp_path):
    cfg=fixture(tmp_path)
    later=NOW+300000000
    rows=trade(0,'first',NOW)+trade(0,'second',later)+trade(1,'second',later,'DOWN',start=later)
    append(cfg,rows)
    svc=PartnerService(tmp_path,[cfg])
    with closing(open_index(tmp_path/'index.db')) as db:
        args=dict(period='0',mode='reverse')
        pair=svc.read(db,args)['rows'][0]
        assert pair['only']==0 and pair['markets']==1
        assert pair['left']['count']==pair['right']['count']==1
        assert not svc.read(db,dict(args,mode='exclusive'))['rows']
        assert svc.read(db,dict(args,mode='rank',q='S0'))['rows'][0]['count']==2


def test_shipping_config_has_only_base_accounts(tmp_path):
    from arb_research.live.candidates.batches import PaperBatchManager
    from arb_research.live.candidates.inventory import InventoryEngine
    from arb_research.live.dashboard import DashboardServer
    cfg=Path(__file__).parents[1]/'configs/research/paper_batches_v1.json'
    batch=PaperBatchManager(tmp_path/'candidates/batches',cfg,NOW)
    original=InventoryEngine(tmp_path/'candidates/inventory-v1',NOW)
    try:
        assert not batch.errors
        server=DashboardServer(lambda:{},data_dir=tmp_path,inventory_journal=original.journal,
                               combination_sources=batch.combination_sources(),candle_manager=batch)
        service=server.partners
        assert service.thread is None and len(service.names)==1081
        with closing(open_index(tmp_path/'index.db')) as db:
            data=service.read(db,dict(mode='rank',period='0'))
            assert data['matched']==1081 and len(data['rows'])==30
            assert db.execute('SELECT count(*) FROM owners').fetchone()[0]==144
    finally:
        original.close()
        batch.close()
