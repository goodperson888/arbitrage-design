import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from arb_research.live.candidates import clock_engine as clock
from arb_research.live.candidates.batches import PaperBatchManager
from arb_research.live.candidates.clock_rules import core, identity
from arb_research.live.candidates.clock_view import ClockView
from arb_research.live.candidates.clock_engine import SECOND, MINUTE, ROUND

T = ROUND*5900000
FEED = {'timeSync': {'status':'synced'}}


def tick(e, sec, *, price='.4', labels=None, stale=False, synced=True):
    now = T+int(sec*SECOND)
    start = now//ROUND*ROUND
    market = dict(startUs=start,endUs=start+ROUND,marketId=str(start))
    book = dict(asks=[[price,'5000']], sourceUs=now-(3*SECOND if stale else 0),receivedUs=now)
    e.tick(market,{'UP':book,'DOWN':book},FEED if synced else {},labels or {},now)
    e.queue.join()
    assert not e.failure


def view(e):
    return ClockView(SimpleNamespace(clock=e,errors={}))


def test_full_catalogue_no_fallback_and_representative(tmp_path):
    config = Path(__file__).parents[1]/'configs/research/paper_batches_v1.json'
    definition = next(x for x in json.loads(config.read_text())['batches'] if x['id']=='t123-v1')
    path = tmp_path/'batches.json'
    path.write_text(json.dumps(dict(schemaVersion=1,batches=[definition])))
    manager = PaperBatchManager(tmp_path/'paper',path,T)
    try:
        assert not manager.errors and not manager.engines and not manager.journal_sources()
        v = ClockView(manager)
        result,_ = v.query({})
        assert (result['total'],result['matched'],result['settled']) == (479,457004,0)
        assert all(g['best']['wr'] is None and not g['best']['net'] for g in result['rows'])
        with pytest.raises(ValueError):
            v.query({'paperSource':'current'})
        for sec in (0,.3,1):
            tick(manager.clock,sec)
        tick(manager.clock,360,labels={str(T):dict(winner='DOWN',receivedUs=T+ROUND)})
        args = dict(minTrades='1',minWinRate='50',maxDrawdown='0',sort='winrate')
        group = v.query(args)[0]['rows'][0]
        rows = v.query(dict(args,family=group['id']))[0]['rows']
        assert group['best']==rows[0] and rows[0]['wr']==100 and rows[0]['net']>0
        spec,name = v.query(dict(id=rows[0]['id'],track='fixed1000',export='1'))
        assert spec['paperOnly'] and spec['delayMs']==1000 and name.endswith('.paper.json')
        assert 'net' not in spec and 'history' not in spec and spec['sizing']=='fixed'
    finally:
        manager.close()
    assert not ClockView(None).query({})[0]['ready']


@pytest.fixture
def small(monkeypatch):
    rules = [core(0,i,'AB') for i in range(3)] + [core(1,0,'A'),core(3,0,'A'),core(0,0,'B')]
    monkeypatch.setattr(clock,'catalogue',lambda:{(5,0):rules})
    return rules


def test_dual_delay_restart_position_and_idempotent_settlement(tmp_path,small):
    e = clock.ClockEngine(tmp_path,T)
    uid = identity((5,0),small[0])
    try:
        tick(e,0,price='.50')
        tick(e,1,stale=True)
        tick(e,2,synced=False)
        tick(e,3)
        tick(e,3.3,price='.55')
        tick(e,4)
        tick(e,5)
        d = view(e).query(dict(id=uid))[0]
        assert d['history']['rows'][0]['reason'] and not d['account']['n']
    finally:
        e.close()
    e = clock.ClockEngine(tmp_path,T+6*SECOND)
    label = {str(T):dict(winner='UP',receivedUs=T+ROUND)}
    try:
        for sec in range(10,360,10):
            tick(e,sec,labels=label if sec==300 else None)
        assert not e.blocks
        tick(e,360)
        assert clock.account(e.blocks[5,0],0)[:2]==(0,0)
        assert clock.account(e.blocks[5,0],1)[:2]==(1,1)
        assert clock.account(e.blocks[5,0],21)[:2]==(1,0)
        assert e.rounds[T+ROUND]['quotes'][e.plans[T+ROUND][5,0][21]]['budget']==2
        assert e.rounds[T+ROUND]['quotes'][e.plans[T+ROUND][5,0][23]]['budget']==1
        assert e.rounds[T+ROUND]['quotes'][e.plans[T+ROUND][5,0][1]]['side']=='DOWN'
        assert e.rounds[T+ROUND]['quotes'][e.plans[T+ROUND][5,0][9]]['side']=='UP'
    finally:
        e.close()
    e = clock.ClockEngine(tmp_path,T+361*SECOND)
    try:
        tick(e,362,labels=label)
        assert clock.account(e.blocks[5,0],1)[:2]==(1,1)
        assert T not in e.rounds
    finally:
        e.close()


def test_causal_reference_and_no_fill_phase(tmp_path,small):
    e = clock.ClockEngine(tmp_path,T)
    try:
        for i in range(5):
            t = T-(5-i)*MINUTE
            e.candles.accept(dict(openUs=t,endUs=t+MINUTE,open=101,close=100,low=99,high=102,volume=1),T)
        tick(e,0,price='.5')
        assert not e.plans[T][5,0][12]
        tick(e,1,price='.5')
        assert e.rounds[T]['quotes'][e.plans[T][5,0][12]]['side']=='DOWN'
        assert not e.plans[T][5,0][16]
        for sec in range(10,301,10):
            tick(e,sec,price='.5')
        start = T+ROUND
        assert not e.plans[start][5,0][16]
        tick(e,301,labels={str(T):dict(winner='DOWN',receivedUs=start+SECOND)})
        quotes = e.rounds[start]['quotes']
        assert [quotes[e.plans[start][5,0][i]]['side'] for i in (0,4,8,16)] == ['DOWN','UP','UP','DOWN']
        assert all('fill' not in q for q in e.rounds[T]['quotes'])
    finally:
        e.close()


def test_gap_split_separate_side_stake_history_and_resume(tmp_path,small):
    uid = identity((5,0),small[2])
    e = clock.ClockEngine(tmp_path,T)
    try:
        for sec in (0,.3,1):
            tick(e,sec)
        assert not e.keep and not e.keep_plans
        tick(e,360,labels={str(T):dict(winner='DOWN',receivedUs=T+ROUND)})
        tick(e,360.3)
        tick(e,361)
        for track in ('martin300','martin1000'):
            for funds,side,size in [('keep','DOWN',2),('reset','UP',1)]:
                result = view(e).query(dict(id=uid,track=track,funds=funds))[0]
                latest = result['history']['rows'][0]
                assert (latest['side'],latest['budget']) == (side,size)
                assert result['account']['step']==size-1
        e.close()
        e = clock.ClockEngine(tmp_path,T+362*SECOND)
        tick(e,660,labels={str(T+ROUND):dict(winner='UP',receivedUs=T+2*ROUND)})
        pair = view(e).query(dict(id=uid))[0]['pair']
        assert pair['reset']['wins']==1 and pair['keep']['wins']==0
        assert pair['reset']['n']==pair['keep']['n']==2
        assert pair['keep']['step']==2
        e.close()
        e = clock.ClockEngine(tmp_path,T+661*SECOND)
        assert view(e).query(dict(id=uid))[0]['pair']==pair
        assert view(e).query(dict(id=uid,track='fixed300'))[0]['pair'] is None
    finally:
        e.close()


def test_legacy_stop_stays_stopped_and_new_observation_is_separate(tmp_path,small):
    import sqlite3
    import zlib
    rule=small[0]
    uid=identity((5,0),rule)
    e=clock.ClockEngine(tmp_path,T)
    e.close()
    # Pre-dual ledger: one exhausted martingale, another unaffected delay.
    raw=bytearray(len(small)*4*clock.ACCOUNT.size)
    clock.ACCOUNT.pack_into(raw,0,11,0,-2047.,0.,2047.,11,11,11,1,1)
    with sqlite3.connect(e.path) as db:
        s=json.loads(db.execute('SELECT body FROM meta').fetchone()[0])
        for k in ('keepSince','keepFrom','keepBlocks'):
            s.pop(k)
        s.update(blocks=1,generation=1)
        db.execute('UPDATE meta SET body=?',(clock.encode(s),))
        db.execute('INSERT INTO balances VALUES(5,0,?)',(zlib.compress(raw),))
    db.close()
    e=clock.ClockEngine(tmp_path,T+10*SECOND)
    try:
        tick(e,11)
        assert e.keep_plans[T][5,0][0]==0
        tick(e,300)
        tick(e,300.3)
        assert e.plans[T+ROUND][5,0][0]==0 and e.keep_plans[T+ROUND][5,0][0]>1
        tick(e,660,labels={str(T+ROUND):dict(winner='DOWN',receivedUs=T+2*ROUND)})
        e.close()
        e=clock.ClockEngine(tmp_path,T+661*SECOND)
        v=view(e)
        assert v.query(dict(funds='keep',pair='pending'))[0]['matched']==1
        assert v.query(dict(funds='keep'))[0]['matched']==len(small)-1
        detail=v.query(dict(funds='keep',id=uid))[0]
        assert detail['pair']['fresh'] and detail['account']['n']==1
        assert detail['pair']['reset']['net']==-2047 and detail['pair']['reset']['stopped']
        assert min(r['start'] for r in detail['history']['rows'])==T+ROUND
    finally:
        e.close()


def test_stops_are_per_account_and_gaps_do_not_erase_losses():
    quotes = [{},{},dict(side='UP',fill=dict(cost='1',quantity='2'))]
    block = None
    for i in range(11):
        block = clock.settle(block,[2,0,2,0],quotes,'DOWN',0)
    assert clock.account(block,0)[-1]==1 and not clock.account(block,2)[-1]
    block = clock.settle(block,[0,1,2,0],quotes,'DOWN',1)
    assert clock.account(block,1)[-1]==2
    assert clock.account(block,2)[5:8]==(1,12,12)


def test_keep_tracks_for_every_rule_stop_at_11():
    quotes=[{},{},dict(side='UP',fill=dict(cost='1',quantity='2'))]
    block=None
    for generation in range(11):
        block=clock.settle(block,[2]*8,quotes,'DOWN',generation,keep_from=0)
    assert all(clock.account(block,i)[9]==1 for i in range(8))


def test_summary_avoids_history_and_cursor_has_no_overlap(tmp_path,small,monkeypatch):
    e=clock.ClockEngine(tmp_path,T)
    v=view(e)
    args=dict(id=identity((5,0),small[0]),funds='keep')
    try:
        for i in range(102):
            tick(e,i*300)
            tick(e,i*300+.3)
            if i:
                tick(e,i*300+60,labels={str(T+(i-1)*ROUND):dict(winner='UP',receivedUs=T+i*ROUND)})
        h=v.query(dict(args,scan='1'))[0]['history']
        assert h['more'] and len(h['rows'])==96
        older=v.query(dict(args,scan='1',before=str(h['rows'][-1]['start'])))[0]['history']
        assert not older['more'] and len(older['rows'])==6
        full=h['rows']+older['rows']
        assert [r['start'] for r in full]==[T+i*ROUND for i in reversed(range(102))]
        assert not full[0]['closed'] and full[-1]['closed']
        assert v.query(dict(args,scan='1',after=str(full[3]['start'])))[0]['history']['rows']==full[:3]
        with pytest.raises(ValueError):
            v.query(dict(args,scan='1',before='-1'))
        monkeypatch.setattr('arb_research.live.candidates.clock_view.history',lambda *a:pytest.fail('历史不应读取'))
        d=v.query(dict(args,brief='1'))[0]
        assert d['history'] is None
        assert sum(r.get('pnl',0) for r in full)==pytest.approx(d['account']['net'])
    finally:
        e.close()
