from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import pytest

from arb_research.live.candidates.candle_engine import CandleEngine
from arb_research.live.candidates.inventory import InventoryEngine
from arb_research.live.dashboard import DashboardServer
from arb_research.live.ladder_lab.funnel import Funnel
from arb_research.live.ladder_lab.screen import DEFAULTS, settings
from arb_research.live.ladder_lab.service import Lab
from arb_research.market_clock import market_clock
from tests.test_ladder_lab import collect, trades, NOW, RULE, ROUND, SECOND


def inventory():
    a = InventoryEngine._new_account(SimpleNamespace(account_namespace='test'),RULE,'martin11',NOW)
    a.update(name='测试原策略',wins=50,losses=50,pnl='-2',completedPnl='10',maxBudget='128')
    return SimpleNamespace(public_state=dict(accounts=[a,dict(a,sizing='fixed')],observedAtUs=NOW+86400*SECOND))


def test_legacy_observation_is_separate_persistent_and_stops_once(tmp_path,monkeypatch):
    inv=inventory()
    a=inv.public_state['accounts'][0]
    a.update(stopped=True,capLossCycles=1,gapRounds=1,gapPair=dict(state='pending',prior=1))
    before=deepcopy(a)
    rows=list(trades([True]+[False]*13))
    collect(tmp_path,rows[:3])
    monkeypatch.setattr(market_clock,'now_us',lambda:NOW+ROUND+61*SECOND)
    key='inventory:'+a['rule']
    f=Funnel(Lab(tmp_path),inv)
    with pytest.raises(ValueError):
        f.change(dict(key=key,renew=True))  # Not yet reviewed is not insufficient evidence.
    f.lab.rechecks[key]=dict(done=1,total=1,missed=1,paths=[{},{}])
    f.change(dict(key=key,renew=True))
    with pytest.raises(ValueError):
        f.change(dict(key=key,renew=True))
    collect(tmp_path,rows[3:])
    f=Funnel(Lab(tmp_path),inv)
    f.tick()
    f.lab.thread.join(3)
    assert not f.lab.errors
    f.tick()
    status=f.listing(dict(pool='renew'))['rows'][0][0]['renewal']
    assert status['manual'] and status['n']==11 and status['stopped'] and status['first']>NOW+ROUND
    assert status['status']=='再次停止 · 已归档'
    assert f.listing({})['counts']['passed']==0
    assert a==before
    f.lab.stop()
    restored=Funnel(Lab(tmp_path),inv)
    restored.tick()
    assert restored.lab.thread is None
    assert restored.listing(dict(detail=key))['renewal']['stopped']
    assert len(restored.renewals)==1


def test_matched_reset_enrolls_once_without_overwriting_other_observers(tmp_path,monkeypatch):
    inv=inventory()
    a=inv.public_state['accounts'][0]
    a.update(rule='T086_N5H5_60',stopped=True,gapRounds=2,gapPair=dict(state='pending',prior=2))
    key='inventory:'+a['rule']
    collect(tmp_path,list(trades([True])))
    f=Funnel(Lab(tmp_path),inv)
    _,total,_=f.lab.checkpoints()
    reset=dict(wins=50,losses=50,gapRounds=2,pnl='-2',capLossCycles=0,stopReason='余额不足',noFills=0,maxDrawdown='0',open=False)
    report=dict(done=total,total=total,missed=0,interrupted=False,first=NOW,paths=[reset,dict(reset,stopReason=None)])
    f.lab.rechecks[key]=report
    monkeypatch.setattr(f.lab,'checkpoints',lambda:({},total,None))
    f.tick()
    assert not f.renewals[key]['manual'] and not f.watches
    watch=f.renewals[key]
    f.tick()
    assert watch==f.renewals[key] and f.listing(dict(pool='renew'))['groups']==1
    assert not f.lab.thread
    f.change(dict(rules=dict(DEFAULTS,automatic=False)))
    assert f.listing(dict(detail=key))['renewal']['status']=='后台已暂停'


def test_no_manual_retry_on_ordinary_loss_or_double_failure(tmp_path):
    inv=inventory()
    f=Funnel(Lab(tmp_path),inv)
    a=inv.public_state['accounts'][0]
    for pair in (dict(state='pending',prior=0),dict(state='both_stop',prior=1),dict(state='keep_only',prior=1)):
        a.update(stopped=True,gapPair=pair)
        with pytest.raises(ValueError):
            f.change(dict(key='inventory:'+a['rule'],renew=True))
    assert not f.renewals


def test_gates_keep_unfinished_and_gap_failures_separate(tmp_path):
    inv = inventory()
    a = inv.public_state['accounts'][0]
    inv.public_state['accounts'] += [dict(a,rule='new',wins=49, fills=100),
        dict(a,rule='broken',capLossCycles=1,stopped=True), dict(a,rule='funds',stopped=True),
        dict(a,rule='gap',maxLossStreak=11,maxSegmentLossStreak=6), dict(a,rule='low',completedPnl='0')]
    before = deepcopy(inv.public_state)
    f = Funnel(Lab(tmp_path),inv)
    d = f.listing({})
    assert d['counts']['all']==6 and d['counts']['failed']==1 and d['counts']['risk']==1
    assert d['counts']['passed']==1 and d['counts']['growing']==1 and d['counts']['stopped']==1
    assert d['counts']['rescue']==4 and d['counts']['quality']==1
    assert '还差 1 笔' in f.listing({'pool':'growing'})['rows'][0][0]['reason']
    f.change(dict(rules=dict(DEFAULTS,maxLevel=7)))
    assert f.listing({})['counts']['passed']==0
    assert Funnel(Lab(tmp_path),inv).listing({})['rules']['maxLevel']==7
    assert inv.public_state==before


@pytest.mark.parametrize('bad',[dict(slots=0),dict(maxStreak=11),dict(minTrades=True),
                                 dict(minPnl=float('nan')),dict(positiveRounds=1),dict(other=10)])
def test_invalid_config(bad):
    with pytest.raises(ValueError):
        settings({**DEFAULTS,**bad})


def test_real_catalogue_grouping_and_summary_only(tmp_path):
    e = CandleEngine(tmp_path/'t121',NOW)
    try:
        before = e.db.total_changes
        for item in e.summary.values():
            item.update(wins=101,completedPnl='23',pnl=22)
        manager = SimpleNamespace(candle=e, errors={})
        f = Funnel(Lab(tmp_path,manager))
        d = f.listing(dict(page=999))
        assert d['counts']['all']==937 and d['groups']==392 and d['page']==14
        assert len(f.listing(dict(pool='queue'))['rows'])==6
        assert e.db.total_changes==before and not f.file.exists()
        group = next(group for group in f.listing({})['rows'] if len(group)>1)
        for r in group[:2]:
            f.change(dict(key=r['key'],focus='重点研究'))
        pinned = f.listing(dict(pool='focus'))
        assert pinned['groups']==2 and all(len(g)==1 for g in pinned['rows'])
        assert {g[0]['key'] for g in pinned['rows']}=={r['key'] for r in group[:2]}
        assert e.db.total_changes==before
    finally:
        e.close()


def test_background_pauses_and_forward_uses_only_next_markets(tmp_path,monkeypatch):
    inv = inventory()
    rows = list(trades([True,False,True,True]))
    collect(tmp_path,rows[:3])
    lab = Lab(tmp_path)
    f = Funnel(lab,inv,lambda:dict(runtime=dict(eventLoopLagMs=200)))
    f.tick()
    assert lab.thread is None and '繁忙' in f.notice
    f.health = None
    f.tick()
    lab.thread.join(3)
    assert not lab.active and lab.progress['background']
    key = 'inventory:'+RULE['id']
    monkeypatch.setattr(market_clock,'now_us',lambda:NOW+ROUND+61*SECOND)
    f.change(dict(key=key,freeze=1))
    with pytest.raises(ValueError):
        f.change(dict(key=key,freeze=0))
    collect(tmp_path,rows[3:])
    f = Funnel(lab,inv)
    f.tick()
    lab.thread.join(3)
    item = f.listing(dict(detail=key))
    assert item['watch']['name']=='重复1'
    assert [p['n'] for p in item['forward']['paths']]==[2,2]
    assert item['forward']['paths'][1]['wins']==2  # loss in freeze market excluded
    assert not item.get('review')
    f.change(dict(key=key,end=item['watch']['id']))
    f.change(dict(rules=dict(DEFAULTS,automatic=False)))
    f.tick()
    assert '暂停' in f.notice and f.listing(dict(detail=key))['watch']['ended']
    lab.stop()


def test_api_is_local_and_no_trade_history_read(tmp_path):
    server = DashboardServer(lambda: {},port=0,data_dir=tmp_path,inventory_engine=inventory())
    server.start()
    api = f'http://127.0.0.1:{server.port}/api/funnel'
    op = build_opener(ProxyHandler({}))
    try:
        with op.open(api) as res:
            assert json.load(res)['counts']['all']==1
        req = Request(api,json.dumps(dict(rules=dict(DEFAULTS,automatic=False))).encode(),
                      headers={'Content-Type':'application/json'})
        with op.open(req) as res:
            assert json.load(res)['ok']
        req.add_header('Origin','https://invalid.example')
        with pytest.raises(HTTPError) as err:
            op.open(req)
        assert err.value.code==403
    finally:
        server.stop()


def test_motion_control_checkpoint_and_conflict_isolation(tmp_path):
    inv = inventory()
    rows = list(trades([False,True,True]))
    collect(tmp_path, rows)
    lab = Lab(tmp_path)
    Funnel(lab, inv).tick()
    lab.thread.join(3)
    restarted = Funnel(Lab(tmp_path),inv)
    restarted.tick()
    assert restarted.lab.thread is None
    result = restarted.listing(dict(pool='research'))
    assert result['counts']['research']==1
    compare = result['rows'][0][0]['motion']
    assert compare['control']==3 and compare['filtered']==2
    from tests.test_ladder_lab import frame
    collect(tmp_path,[frame(3,62,won=False)])
    restarted.tick()
    assert '冲突' in restarted.error
    assert not restarted.listing({})['counts']['research']


def test_focus_carries_failed_version_across_restart_without_reviving(tmp_path):
    inv = inventory()
    inv.public_state['accounts'][0].update(stopped=True,capLossCycles=1)
    before = deepcopy(inv.public_state)
    rows = list(trades([False, True]))
    collect(tmp_path, rows[:3])
    f = Funnel(Lab(tmp_path),inv)
    key = 'inventory:'+RULE['id']
    f.change(dict(rules=dict(DEFAULTS,automatic=False)))
    f.change(dict(key=key,focus='尝试挽救'))
    f.change(dict(key=key,focus='实盘中'))
    f = Funnel(Lab(tmp_path),inv)
    f.tick()
    f.lab.thread.join(3)
    f.tick()
    d = f.listing(dict(pool='focus'))
    assert d['counts']['focus']==d['counts']['failed']==1 and not d['counts']['passed']
    assert d['rows'][0][0]['focus']=='实盘中' and d['rows'][0][0]['results']
    assert 'trace' not in json.dumps(d)
    with pytest.raises(ValueError):
        f.change(dict(key=key,freeze=0))
    f.change(dict(focusSettings=dict(enabled=False,limit=1)))
    collect(tmp_path,rows[3:])
    f = Funnel(Lab(tmp_path),inv)
    f.tick()
    assert f.lab.thread is None and not f.listing({'focus':'1'})['enabled']
    f.change(dict(focusSettings=dict(enabled=True,limit=1)))
    f.tick()
    f.lab.thread.join(3)
    orphan = Funnel(Lab(tmp_path))
    assert orphan.listing({})['unavailable']==[key]
    orphan.change(dict(key=key,focus=None))
    f = Funnel(Lab(tmp_path),inv)
    assert f.listing({'focus':'1'})['items']=={}
    assert f.listing(dict(detail=key))['lab']['paths'][0]['n']==2
    assert inv.public_state==before


def test_focus_limits_fair_dispatch_and_storage_rollback(tmp_path,monkeypatch):
    inv = inventory()
    a = inv.public_state['accounts'][0]
    inv.public_state['accounts'] += [dict(a,rule='other'),dict(a,rule='third')]
    f = Funnel(Lab(tmp_path),inv)
    key = 'inventory:'+RULE['id']
    f.change(dict(focusSettings=dict(enabled=True,limit=2)))
    f.change(dict(key=key,focus='实盘中'))
    f.change(dict(key='inventory:other',focus='重点研究'))
    for bad in [dict(key='inventory:third',focus='准备实盘'),dict(key='bad',focus='实盘中'),
                dict(key=key,focus=True),dict(focusSettings=dict(enabled=1,limit=10)),
                dict(focusSettings=dict(enabled=True,limit=1)),dict(focusSettings=dict(enabled=True,limit=31))]:
        with pytest.raises(ValueError):
            f.change(bad)
    f.listing({})
    assert [next(f._jobs())[0]['key'] for _ in range(4)]==[key,'inventory:other',key,'inventory:third']
    assert len(list(f._jobs()))==3  # also ranked, not queued twice
    def failed(save):
        raise OSError('cannot write')
    monkeypatch.setattr(f,'_store',failed)
    with pytest.raises(OSError):
        f.change(dict(key=key,focus=None))
    assert f.listing({'focus':'1'})['items'][key]=='实盘中'
