import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from arb_research.live.candidates.candle_engine import CandleEngine
from arb_research.live.candidates.candle_signals import MINUTE, ROUND, SECOND
from arb_research.live.candidates.candle_view import query


NOW = ROUND * 5900000
MARKET = dict(marketId='example', startUs=NOW, endUs=NOW+ROUND)
FEED = {'timeSync': {'status':'synced'}}


def warm(engine):
    for i in range(105):
        t = NOW-(105-i)*MINUTE
        engine.candles.accept(dict(openUs=t,endUs=t+MINUTE,open=100,close=101,
                                   high=102,low=96,volume=1 if i<100 else 6),NOW)


def tick(e, offset, volume='3000', price='.40', labels=None):
    now = NOW+int(offset*SECOND)
    book = dict(asks=[[price,volume]],sourceUs=now,receivedUs=now)
    e.tick(MARKET if offset<300 else None,{'UP':book,'DOWN':dict(book)},FEED,labels or {},now)


def test_catalogue_projection_and_isolated_export(tmp_path):
    e = CandleEngine(tmp_path,NOW)
    m = SimpleNamespace(candle=e,errors={})
    try:
        result,_ = query(m,{})
        assert (result['total'],result['versions'],len(result['rows']))==(392,937,30)
        assert len({spec['signal'] for spec in e.specs.values()})==543
        assert query(m,{'pool':'B'})[0]['versions']==61
        assert query(m,{'action':'反'})[0]['versions']==400
        args = dict(q='642',h='3',action='顺',filters='[{"field":"maxDrawdown","op":"lte","value":1}]')
        assert ['T121_S642_H3'] in [g['matched'] for g in query(m,args)[0]['rows']]
        x,filename = query(m,dict(id='T121_S642_H3',export='1'))
        assert filename=='T121_S642_H3.paper.json' and x['paperOnly']
        assert x['strategy']['action']=='顺' and x['strategy']['horizon']==3
        assert 'accounts' not in x and 'versions' not in x['strategy']
        with pytest.raises(ValueError):
            query(m,dict(id='../accounts',export='1'))
    finally:
        e.close()


def test_signal_once_depth_cache_restart_and_settlement(tmp_path):
    e = CandleEngine(tmp_path,NOW)
    try:
        warm(e)
        tick(e,0)
        assert not e.active
        tick(e,1,price='.50')
        tick(e,2,volume='1')
        assert e.active and not e.pending
        tick(e,3)
        assert len(e.pending)>100 and len(e.quotes)==2
        tick(e,3.3)
        assert len(e.held)>100 and not e.pending
        old = e.held.copy()
        e.close()
        e = CandleEngine(tmp_path,NOW+4*SECOND)
        assert e.held==old
        for i in range(4,360):
            tick(e,i,labels={'example':dict(winner='DOWN',receivedUs=NOW+i*SECOND)} if i==301 else {})
        assert e.held==old
        tick(e,360)
        assert not e.held
        a = e.accounts['T121_S73_H4']
        b = e.accounts['T121_S74_H0']
        assert a['losses']==a['step']==1 and b['wins']==1 and b['step']==0
        assert a['window'] and b['window'] is None
        m = SimpleNamespace(candle=e,errors={})
        assert query(m,dict(id=a['rule'],tab='losses'))[0]['events'][0]['streak']==1
        assert query(m,dict(id=b['rule'],tab='trades'))[0]['events'][0]['won']
        assert sum(a['levels'])==sum(b['levels'])==1
        e.close()
        e = CandleEngine(tmp_path,NOW+361*SECOND)
        tick(e,372)
        assert e.accounts[a['rule']]['gapRounds']==1
        assert e.accounts[a['rule']]['step']==0
    finally:
        e.close()


def test_missing_minute_and_no_second_submission(tmp_path):
    e = CandleEngine(tmp_path,NOW)
    try:
        tick(e,1)
        assert not e.pending
        warm(e)
        tick(e,2)
        assert e.pending
        tick(e,2.3,price='.50')
        tick(e,3)
        assert not e.pending and not e.held
        assert e.accounts['T121_S73_H4']['noFills']==1
        assert e.accounts['T121_S73_H4']['step']==0
    finally:
        e.close()


def test_missing_market_writes_one_checkpoint_per_interval(tmp_path):
    e = CandleEngine(tmp_path,NOW)
    try:
        before = e.db.total_changes
        for i in range(110):
            e.tick(None,{},FEED,{},NOW+i*100_000)
        assert e.db.total_changes-before == 2
    finally:
        e.close()


def test_frozen_catalogue_reproducible():
    from runpy import run_path
    module = run_path(str(Path(__file__).parents[1]/'experiments/binary_methods/T121_CANDLE_VOLUME/build_paper.py'))
    if not module['SOURCE'].is_file():
        pytest.skip('offline result not available')
    assert module['build']()==json.loads(module['DEST'].read_text(encoding='utf8'))
