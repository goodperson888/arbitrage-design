from types import SimpleNamespace

from arb_research.live.candidates.inventory import InventoryEngine
from arb_research.live.candidates.candle_engine import CandleEngine
from arb_research.live.candidates.candle_view import query
from arb_research.live.ladder_lab.funnel import Funnel, recheck_status
from arb_research.live.ladder_lab.service import Lab
from tests.test_candidate_inventory import martin, settle_position, spec
from tests.test_ladder_lab import collect, trades
from tests.test_t121_paper import NOW, SECOND, tick, warm


def test_fork_only_after_loss_and_each_path_stops_independently(tmp_path):
    def open_at(t):
        return InventoryEngine(tmp_path,t,[spec('T086_N5H5_60')],stop_after_failure=True)
    e = open_at(NOW)
    try:
        a = martin(e)
        e._gap(NOW)
        assert not e.controls
        settle_position(e,a,NOW,won=False)
        e.tick(None,{},{},{},{},NOW+11*SECOND)
        b = e.controls[a['id']]
        assert (a['step'],b['step'])==(0,1)
        assert a['pnl']==b['pnl']=='-1'
        for i in range(10):
            for path in (a,b):
                settle_position(e,path,NOW+(12+i)*SECOND,won=False)
        assert b['stopped'] and not a['stopped']
        e.close()
        e = open_at(NOW+22*SECOND)
        assert len(e.accounts)==2 and len(e.controls)==1
        assert e.controls[martin(e)['id']]['failureStopped']
        assert e.state()['accounts'][1]['gapPair']['state']=='reset_only'
        settle_position(e,martin(e),NOW+23*SECOND,won=False)
        assert e.state()['accounts'][1]['gapPair']['state']=='both_stop'
    finally:
        e.close()


def test_candle_interruption_during_holding_recovers_both(tmp_path):
    e = CandleEngine(tmp_path,NOW)
    try:
        warm(e)
        tick(e,1)
        tick(e,1.3)
        tick(e,15)
        uid='T121_S73_H4'
        assert uid in e.held and uid+'|keep' in e.held
        e.close()
        e=CandleEngine(tmp_path,NOW+16*SECOND)
        tick(e,360,labels={'example':dict(winner='DOWN',receivedUs=NOW+360*SECOND)})
        assert e.accounts[uid]['step']==0 and e.paths[uid+'|keep']['step']==1
        assert len(e.accounts)==937 and not e.held
        manager=SimpleNamespace(candle=e,errors={})
        assert query(manager,dict(pair='both',funds='keep'))[0]['versions']==937
        assert e.summary[uid]['gapPair']['keep']['losses']==1
    finally:
        e.close()


def test_background_recheck_isolated_from_normal_cache(tmp_path):
    collect(tmp_path,list(trades([False,True])))
    inv=InventoryEngine(tmp_path/'old',NOW,[spec('T086_N5H5_60')],stop_after_failure=True)
    lab=Lab(tmp_path)
    try:
        a=martin(inv)
        a.update(stopped=True,gapRounds=1,stopReason='余额不足')
        inv.public_state=inv.state()
        f=Funnel(lab,inv)
        assert f.listing(dict(pool='recheck'))['groups']==1
        f.tick()
        lab.thread.join(3)
        assert not lab.errors and not lab.active
        assert lab.checkpoints()[0]=={}
        report=lab.rechecks['inventory:'+a['rule']]
        assert len(report['paths'])==2
        f.tick()
        assert not f.listing(dict(pool='reconsider'))['groups']
        assert a['stopped'] and a['gapRounds']==1
    finally:
        lab.stop()
        inv.close()


def test_reconsider_requires_matching_reset_and_complete_evidence():
    row=dict(error=None,started=NOW,wins=2,trades=8,gaps=1,pnl=-18,broken=0,stopped=True,noFills=0,drawdown=20)
    reset=dict(wins=2,losses=6,gapRounds=1,pnl='-18',capLossCycles=0,stopReason='余额不足',noFills=0,maxDrawdown='20',open=False)
    report=dict(done=5,total=5,missed=0,interrupted=False,first=NOW,paths=[reset,dict(reset,stopReason=None)])
    assert recheck_status(row,report)=='重新入选待复核'
    assert '不足' in recheck_status(row,dict(report,missed=1))
    assert '未对齐' in recheck_status(dict(row,pnl=0),report)
