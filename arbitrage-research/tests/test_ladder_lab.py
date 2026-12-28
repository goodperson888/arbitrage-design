from decimal import Decimal as D
from types import SimpleNamespace
import sqlite3

import pytest

from arb_research.live.candidates.candle_signals import catalogue
from arb_research.live.candidates.inventory import FINGERPRINT, REGISTRY
from arb_research.live.ladder_lab.archive import Archive, decode, encode
from arb_research.live.ladder_lab.replay import Replay, PLANS
from arb_research.live.ladder_lab.service import Lab
from arb_research.live.entry_motion import AskTrail
from tests.test_t121_paper import NOW, SECOND, ROUND, FEED

RULE = REGISTRY['strategies'][0]
ARGS = dict(source='inventory',rule=RULE['id'])


def frame(i, offset, *, side='UP', size='5000', price='.49', delta=100, signal=False, won=None):
    start = NOW+i*ROUND
    at = start+int(offset*SECOND)
    m = dict(marketId=str(i),startUs=start,endUs=start+ROUND)
    probes = [[RULE['id'],side,True]] if signal else []
    label = {} if won is None else {str(i-1):dict(winner='UP' if won else 'DOWN',receivedUs=at)}
    move = {f'delta{s}':delta for s in (1,3,5)}
    move.update({f'move{s}':'小幅上涨' if delta>0 else '回落' for s in (1,3,5)})
    return dict(inventory=FINGERPRINT,t=at,m=m,books={side:dict(asks=[[price,size]],sourceUs=at,receivedUs=at)},
                moves={side:move},synced=True,grid=offset==int(offset),probes=probes,gap=False,missed=0,labels=label)


def trades(results):
    for i, win in enumerate(results):
        yield frame(i,80,signal=True,delta=-100 if i==0 else 100)
        yield frame(i,80.3)
        yield frame(i+1,60,won=win)


def test_paths_keep_unfinished_rounds_and_rebuild_from_checkpoint():
    rows = list(trades([False]*3+[True,False]))
    full = Replay(RULE,'inventory',FINGERPRINT)
    full.block(rows)
    split = Replay(RULE,'inventory',FINGERPRINT)
    split.block(rows[:7])  # outstanding order at checkpoint
    resumed = Replay(RULE,'inventory',FINGERPRINT,decode(encode(split.state)))
    resumed.block(rows[7:])
    assert full.result() == resumed.result()
    result = full.result()
    base, _, repeat, _, _, conditional, _, covered, first, fifth, *_ = result['policies']
    assert covered['pnl']==base['pnl']
    assert base['fills']==5 and base['maxLossStreak']==3 and D(base['cyclePnl']) < 0
    assert repeat['negativeWinCycles']==1 and D(repeat['completedPnl'])<0
    assert conditional['pnl']==base['pnl'] and conditional['pnl']!=repeat['pnl']
    assert first['filtered']==1 and first['fills']==4 and fifth['fills']==5
    assert result['groups']['5|全部|回落'][:4]==[1,1,1,0]
    assert result['capacity']['1024']==[5,5]
    for a in result['policies']:
        assert D(a['pnl']) == sum(D(a[k]) for k in ('completedPnl','cyclePnl','gapPnl','failurePnl','stopPnl'))


def test_delayed_depth_and_missing_motion_no_retry_or_step():
    r = Replay(RULE,'inventory',FINGERPRINT)
    first = frame(0,80,signal=True)
    first['moves'] = {}
    r.block([first,frame(0,80.3,size='1'),frame(0,82,signal=True),frame(0,82.3)])
    assert r.paths[0].a['noFills']==1 and not r.paths[0].a['fills']
    assert r.paths[len(PLANS)].a['missing']==1
    assert all(not p.a['step'] and not p.a['position'] for p in r.paths)
    assert r.result()['capacity']['1']==[1,0]
    assert r.paths[0].a['trace']['count']==0


def test_base_attribution_uses_decision_delta_and_only_settled_fills():
    rows = list(trades([False]*4+[True,False]))
    rows[12]['moves']['UP'].update(delta1=99,delta3=None,delta5=100)
    r = Replay(RULE,'inventory',FINGERPRINT)
    r.block(rows[:14])
    assert r.paths[0].a['trace']['count']==4
    r = Replay(RULE,'inventory',FINGERPRINT,decode(encode(r.state)))
    r.block(rows[14:])
    trace = r.result()['policies'][0]['trace']
    assert trace['count']==6 and 'current' not in trace and 'fill' not in trace
    assert trace['filters']['1:1']==dict(checked=6,losses=1,wins=1,missing=0)
    assert trace['filters']['1:5']==dict(checked=1,losses=0,wins=1,missing=0)
    assert trace['filters']['3:5']==dict(checked=1,losses=0,wins=0,missing=1)
    assert trace['filters']['5:5']==dict(checked=1,losses=0,wins=0,missing=0)
    assert not trace['filters']['1:8']['checked']
    assert [x['level'] for x in trace['longest']]==[1,2,3,4]
    assert trace['longest'][0]['deltas']==[-100]*3
    assert trace['longest'][0]['at']==rows[1]['t']


def test_old_checkpoint_with_position_and_cross_gap_trace():
    rows = list(trades([False]*14))
    spec = dict(RULE,gapReset=True)  # otherwise the 11th loss stops this path
    r = Replay(spec,'inventory',FINGERPRINT)
    r.block(rows[:5])
    for a in r.state['accounts']:
        a.pop('trace',None)
        if a['position']:
            a['position'].pop('deltas',None)
    rows[15]['gap']=True
    r = Replay(spec,'inventory',FINGERPRINT,decode(encode(r.state)))
    r.block(rows[5:])
    base = r.result()['policies'][0]
    assert base['losses']==base['maxLossStreak']==14 and base['maxSegmentLossStreak']==9
    assert base['trace']['count']==12
    example = base['trace']['longest']
    assert len(example)==11 and example[0]['market']=='3' and example[-1]['market']=='13'
    assert example[0]['segment']!=example[-1]['segment']


def test_candle_next_eligible_depth_not_inventory_resize():
    _, specs, digest = catalogue()
    spec = next(s for s in specs.values() if s['action']=='顺' and s['horizon']==3)
    r = Replay(spec,'candle',digest)
    rows = [frame(0,5),frame(0,5.3),frame(1,60,won=False),frame(1,61,size='3'),frame(1,62),frame(1,62.3)]
    rows[0]['hits'] = {spec['group']:1}
    rows[2]['books'] = {}
    r.block([dict(x,candle=digest) for x in rows])
    a = r.paths[0].a
    assert a['fills']==2 and a['position']['decisionUs']==rows[4]['t']
    assert a['position']['budget']=='2'
    assert r.paths[1].a['position']['decisionUs']==rows[3]['t']  # 700ms late is allowed
    assert r.result()['gapTest']['paths'][0]['pnl'] == r.result()['gapTest']['paths'][1]['pnl']


def test_window_gap_keeps_only_sizing_and_settles_held_trade_on_both_paths():
    from tests.test_candidate_inventory import bars_before
    spec = next(s for s in REGISTRY['strategies'] if s['id']=='T086_N6H5_60')
    def signal(i):
        bars = bars_before(['UP']*6+['DOWN'], start=NOW+i*ROUND)
        return dict(frame(i,80), five=bars['five'])
    r = Replay(spec,'inventory',FINGERPRINT)
    r.block([signal(0),frame(0,80.3),dict(frame(1,60),gap=True)])
    assert all(p.a['position'] and not p.a['window'] for p in r.pair)
    r.block([frame(1,65,won=False),frame(1,70),frame(1,70.3)])
    assert all(p.a['fills']==1 and not p.a['position'] for p in r.pair)
    assert [p.a['step'] for p in r.pair]==[0,1]
    resumed = Replay(spec,'inventory',FINGERPRINT,decode(encode(r.state)))
    for run in (r,resumed):
        run.block([signal(2),frame(2,80.3)])
        assert [p.a['position']['budget'] for p in run.pair]==['1','2']
        run.block([frame(3,60,won=True)])
    assert resumed.result()==r.result()
    pair = r.result()['gapTest']
    assert pair['gaps']==1 and pair['first']==signal(0)['t']
    reset,keep = pair['paths']
    assert reset['gapRounds']==1 and keep['gapRounds']==0
    assert reset['pnl']==r.result()['policies'][0]['pnl']!=keep['pnl']
    assert 'trace' not in keep and spec['gapReset']


def test_gap_comparison_upgrades_old_checkpoint_without_inheriting_positions():
    _, specs, digest = catalogue()
    spec = next(s for s in specs.values() if s['action']=='顺' and s['horizon']==3)
    def signal(i):
        return dict(frame(i,80),candle=digest,hits={spec['group']:1})
    r = Replay(spec,'candle',digest)
    r.block([signal(0),dict(frame(0,80.3),candle=digest)])
    old = decode(encode(r.state))
    old.pop('gapTest')
    upgraded = Replay(spec,'candle',digest,old)
    upgraded.block([dict(frame(0,81),candle=digest)])
    assert upgraded.result()['gapTest']['first'] is None
    upgraded.block([dict(frame(1,60,won=False),candle=digest),signal(1),
                    dict(frame(1,80.3),candle=digest,gap=True)])
    pair = upgraded.result()['gapTest']
    assert pair['first']==frame(1,60)['t'] and pair['gaps']==1
    assert all(p['noFills']==1 and not p['fills'] and not p['losses'] for p in pair['paths'])
    assert upgraded.paths[0].a['losses']==1
    assert Replay(RULE,'inventory',FINGERPRINT).result()['gapTest'] is None


def test_gap_keep_path_can_fail_independently_of_reset_path():
    _, specs, digest = catalogue()
    spec = next(s for s in specs.values() if s['action']=='顺' and s['horizon']==3)
    r = Replay(spec,'candle',digest)
    for i in range(12):
        r.block([dict(frame(i,80),candle=digest,hits={spec['group']:1}),
                 dict(frame(i,80.3),candle=digest),
                 dict(frame(i+1,60,won=False),books={},candle=digest,gap=True)])
    reset,keep = r.result()['gapTest']['paths']
    assert reset['losses']==12 and reset['capLossCycles']==0 and reset['gapRounds']==12
    assert keep['losses']==11 and keep['capLossCycles']==1 and keep['stopReason']
    assert keep['failurePnl']==keep['pnl'] and D(keep['maxBudget'])==1024
    assert r.paths[0].a['losses']==12 and not r.paths[0].a['stopped']


def test_late_execution_and_gap_cannot_invent_fills():
    r = Replay(RULE,'inventory',FINGERPRINT)
    r.block([frame(0,80,signal=True),frame(0,81.31)])
    assert r.paths[0].a['noFills']==1 and r.paths[0].a['step']==0
    r.block([frame(1,80,signal=True),dict(frame(1,80.3),gap=True)])
    assert r.paths[0].a['noFills']==2 and r.paths[0].a['fills']==0


def test_loss_stop_and_late_official_label():
    r = Replay(RULE,'inventory',FINGERPRINT)
    rows = list(trades([False]*12))
    r.block(rows[:2])
    assert r.paths[0].a['position'] and not r.paths[0].a['losses']
    r.block(rows[2:])
    assert r.paths[0].a['failureStopped'] and r.paths[0].a['losses']==11
    assert r.paths[0].a['failurePnl']==r.paths[0].a['pnl']


def test_motion_measured_in_own_side_price_not_btc():
    trail = AskTrail()
    for t,price in [(0,'.29'),(5,'.30')]:
        x = frame(0,t,price=price)
        moves = trail.update(x['m'],x['books'],FEED,x['t'],deltas=True)
    assert moves['UP']['delta5']==100 and moves['UP']['move5']=='低位上穿'
    assert 'delta5' not in moves['DOWN'] and 'delta1' not in moves['UP']


def collect(directory,rows):
    archive = Archive(directory)
    for row in rows:
        probes = {f'{k}|{s}':dict(atUs=row['t'],side=s,allowed=ok) for k,s,ok in row['probes']}
        inventory = SimpleNamespace(probes=probes,fingerprint=FINGERPRINT,diagnostic_context={'motion':row['moves']})
        archive.observe(row['m'],row['books'],row['books'],FEED,{},row['labels'],row['t'],inventory,None)
    archive.close()
    assert archive.error is None and not archive.dropped
    return archive


def test_archive_local_incremental_restart_and_correction(tmp_path):
    rows = list(trades([True]))
    lab = Lab(tmp_path)
    assert 'message' in lab.request(ARGS)
    with pytest.raises(ValueError):
        lab.request(dict(ARGS,rule='../file'),run=True)
    archive = collect(tmp_path,rows[:2])
    assert '手动' in lab.request(ARGS,run=True,incremental=True)['message'] and lab.thread is None
    assert not lab.request(ARGS)['result'] and lab.thread is None
    lab.request(ARGS,run=True)
    lab.thread.join(3)
    assert lab.request(ARGS)['result']['policies'][0]['open']
    lab.stop()
    collect(tmp_path,rows[2:])
    lab = Lab(tmp_path)
    assert lab.request(ARGS)['done']==1
    lab.request(ARGS,run=True)
    lab.thread.join(3)
    assert lab.request(ARGS)['result']['policies'][0]['wins']==1
    with sqlite3.connect(archive.path) as db:
        frames = decode(db.execute('SELECT payload FROM blocks WHERE id=1').fetchone()[0])
        assert len(frames)==2 and not frames[1]['grid']
    collect(tmp_path,[frame(1,65,won=False)])
    assert '冲突' in lab.request(ARGS)['message'] and 'result' not in lab.request(ARGS)


def test_activation_matches_real_candle_account_and_original_probes(tmp_path):
    from arb_research.live.candidates.candle_engine import CandleEngine
    from arb_research.live.candidates.inventory import InventoryEngine
    from tests.test_t121_paper import warm
    original = InventoryEngine(tmp_path/'original', NOW, stop_after_failure=True, record_observations=False)
    candle = CandleEngine(tmp_path/'candle', NOW)
    archive = Archive(tmp_path)
    warm(candle)
    candle_id = 'T121_S73_H4'
    try:
        for offset in (0,1,1.3,31,31.3,301,360):
            now = NOW+int(offset*SECOND)
            market = dict(marketId='sample',startUs=NOW,endUs=NOW+ROUND) if offset<300 else None
            data = {'rows':{'1:14:3':[dict(barEndUs=NOW,timeframe=1,receivedUs=NOW,flip='UP',
                                         direction='UP',atr=1)]}}
            books = {side:dict(asks=[['.4','3000']],sourceUs=now,receivedUs=now) for side in ['UP','DOWN']}
            labels = {'sample':dict(winner='UP',receivedUs=now)} if offset==301 else {}
            original.tick(market,books,FEED,data,labels,now)
            candle.tick(market,books,FEED,labels,now)
            archive.observe(market,books,books,FEED,data,labels,now,original,candle)
        archive.close()
        assert not archive.error and not archive.dropped
        for spec,owner,engine,account in [
            (RULE,'inventory',original,original.accounts[f'{original.account_namespace}:{RULE["id"]}:martin11']),
            (candle.specs[candle_id],'candle',candle,candle.accounts[candle_id])]:
            runner = Replay(spec,owner,engine.fingerprint)
            with sqlite3.connect(archive.path) as db:
                for payload, in db.execute('SELECT payload FROM blocks ORDER BY id'):
                    runner.block(decode(payload))
            assert account['wins']==1
            for key in ('pnl','fees','wins','losses','cash','step','fills','completedPnl'):
                assert account[key]==runner.paths[0].a[key]
    finally:
        archive.close()
        original.close()
        candle.close()
