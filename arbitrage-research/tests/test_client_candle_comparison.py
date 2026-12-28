"""Synthetic T121 client/ledger evidence. No live database or production feeds."""
from types import SimpleNamespace

import pytest

from arb_research.live.candidates.candle_engine import CandleEngine, encode
from arb_research.live.reconciliation.client_view import ClientComparison
from arb_research.portable_strategy import t121, t121_bundle
from .test_client_comparison import (CONFIG, DEVICE, FID, IID, LIVE, OID, PAPER, PID, ROUND, SECOND,
                                     SECRET, SLUG, START, journal, packet, raw)

UID = 'T121_S351_H2'
DELAY = 313_209


def customer():
    p = packet()
    b = t121_bundle.build_bundle(UID)
    p['bundles'] = {b['contentHash']:b}
    p['instances'][IID].update(strategyId=UID,contentHash=b['contentHash'])
    trace = p['observations'][0]['decisionTrace']
    for key in ('score','probeAtUs','probeAllowed'):
        trace.pop(key)
    for obj in (trace,p['orders'][OID]['comparisonEvidence']):
        obj.update(strategyId=UID,definitionHash=b['definitionHash'],sourceHash=b['runtime']['sourceHash'])
    return p


def paper(engine, *, side='DOWN', step=2, stage='settled'):
    # Use real paper events, including the production compact settlement shape.
    a = engine.accounts[UID]
    a['step'] = step
    t121.open_window(a,side,2,START)
    engine.active.add(UID)
    market = dict(marketId=SLUG,startUs=START,endUs=START+ROUND)
    book = dict(asks=[['.41','200'],['.42','300']],sourceUs=PAPER,receivedUs=PAPER)
    feed = dict(timeSync=dict(status='synced'))
    engine.tick(market,{side:book},feed,{},PAPER)
    assert a['pending']
    if stage == 'pending':
        return
    engine.tick(market,{} if stage == 'issue' else {side:book},feed,{},PAPER+DELAY)
    if stage == 'issue':
        assert a['noFills'] == 1
        return
    pos = a['position']
    if stage == 'settled':
        at = START+ROUND+60*SECOND
        engine.tick(None,{},feed,{SLUG:dict(receivedUs=at,winner=side)},at)
        assert not a['position'] and a['wins']==1
    return pos


@pytest.fixture
def engine(tmp_path):
    e = CandleEngine(tmp_path/'t121',PAPER)
    try:
        yield e
    finally:
        e.close()


def service_at(path,engine):
    return ClientComparison(path,{'inventory':journal(path/'journal')},candle_manager=SimpleNamespace(candle=engine))


def test_old_library_reopens_and_matches_real_compact_ledger_with_redacted_download(tmp_path,engine):
    pos = paper(engine)
    old = ClientComparison(tmp_path)
    assert old.library.ingest(raw(customer()),'不应导出')['added'] == 1
    assert old.read(DEVICE,IID)['summary']['liveOnly'] == 1
    offline,_ = old.read(DEVICE,IID,export=True)
    assert not offline['offline']['candle']['available']
    assert offline['records'][0]['diagnostics'][0]['decisionWindow']['seconds'][3]['live'][0]['atUs'] == LIVE
    before = engine.db.total_changes
    service = service_at(tmp_path,engine)
    assert not service.library.catalog()['clients'][0]['instances'][0]['warning']
    data = service.read(DEVICE,IID)
    assert data['summary']['matched'] == data['differences']['paired'] == data['differences']['differentPrice'] == 1
    assert data['summary']['settledComparable'] == 1 and data['differences']['same'] == 0
    assert data['summary']['paperAllSettledPnl'] == engine.accounts[UID]['pnl']
    assert data['rounds'][0]['source']=='t121-v1'
    row, = data['rows']
    assert row['match']['confidence']=='candidate'
    assert row['paper']['step']==2 and row['paper']['initialCapital']=='2047'
    assert row['paper']['decisionDerived'] and row['paper']['quantityDerived']
    assert row['paper']['decisionUs']==PAPER and row['paper']['executionUs']==PAPER+DELAY
    assert row['paper']['quantity']==pos['quantity'] and row['paper']['actualDelayMs']==313.209
    assert row['delta']['decisionMs']==-21.622
    report,name=service.read(DEVICE,IID,export=True,ids=[row['id']],revision=data['offline']['revision'])
    assert name=='paper-client-comparison-20261226-0110.json'
    assert report['summary']==data['summary'] and report['differences']==data['differences']
    rec, = report['records']
    assert rec['comparison']['strategyId']==UID and rec['comparison']['sizing']=='martin11'
    assert rec['comparison']['delta']['pnl']==data['summary']['pnlDelta']
    assert rec['comparison']['paper']['decisionDerived'] and rec['comparison']['paper']['quantityDerived']
    d, = rec['diagnostics']
    c=d['decisionWindow']['seconds'][3]
    assert c['paper']['source']=='candle_ledger' and c['paper']['decisionDerived']
    assert c['paperMinusLiveUs']==PAPER-LIVE and c['live'][0]['book']['bestAsk']=='.48'
    assert 'stage' not in c['paper'] and 'book' not in c['paper']
    assert not any(v in str(report) for v in (SECRET,DEVICE,IID,OID,FID,PID,CONFIG,str(tmp_path),'不应导出'))
    assert engine.db.total_changes==before
    assert service.read(DEVICE,IID,date_from='2026-12-27')['total']==0


@pytest.mark.parametrize('stage', ['pending','filled','issue'])
def test_pending_position_and_no_fill_without_direction_are_not_settlements(tmp_path,engine,stage):
    paper(engine,stage=stage)
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(customer()))
    data=svc.read(DEVICE,IID)
    row,=data['rows']
    assert not data['summary']['settledComparable']
    if stage=='issue':
        assert not row['paper'] and row['paperIssues'][0]['kind']=='NO_FILL'
        assert row['paperIssues'][0]['reason']=='执行时盘口缺失或超过2秒'
        assert not data['differences']['execution']
        report,_=svc.read(DEVICE,IID,export=True)
        assert report['records'][0]['comparison']['paperIssues']==row['paperIssues']
    else:
        assert row['paper']['decisionUs']==PAPER and row['paper']['status']==stage
        assert not row['paper'].get('decisionDerived')


def test_mismatch_and_live_rejection_do_not_mix_returns(tmp_path,engine):
    paper(engine,step=0)
    p=customer()
    p['orders'][OID]['comparisonEvidence'].pop('acknowledgedUs')
    p['orders'][OID].update(status='REJECTED',rejectStage='SEND_GATE_REJECTED',reason='深度不足 '+SECRET)
    p.update(fills={},positions={})
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(p))
    data=svc.read(DEVICE,IID,status='step_mismatch')
    row,=data['rows']
    assert row['paper']['budget']=='1' and row['live']['budget']=='4'
    assert {'step_mismatch','budget_mismatch','live_pre_send_blocked'} <= set(row['match']['classifications'])
    assert data['differences']['execution']==data['differences']['funds']==1
    assert data['summary']['pnlDelta'] is None


def test_opposite_orders_remain_separate_and_require_enabled_interval(tmp_path,engine):
    paper(engine,side='UP')
    p=customer()
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(p))
    data=svc.read(DEVICE,IID)
    assert data['differences']['oppositeMarkets']==1 and data['total']==2
    assert all(r['oppositeOrder'] and not r['match']['executionComparable'] for r in data['rows'])
    assert data['summary']['paperOnly']==data['summary']['liveOnly']==1
    assert svc.read(DEVICE,IID,export=True,status='paper_only')[0]['records'][0]['comparison']['side']=='UP'
    p['deviceId']='a'*32
    p['events']=p['events'][1:]
    svc.library.ingest(raw(p))
    assert svc.read(p['deviceId'],IID)['total']==1


def test_t121_all_937_ids_and_sizing_validated_against_local_runtime():
    from arb_research.live.reconciliation.client_store import supported
    from arb_research.live.candidates.candle_signals import catalogue
    for uid in catalogue()[1]:
        assert not supported(dict(bundle=t121_bundle.build_bundle(uid)))


@pytest.mark.parametrize('key', ['accountId','registryFingerprint','sourceHash','definitionHash','strategyId','sizing'])
def test_unverified_t121_only_exports_customer_orders(tmp_path,engine,key):
    p=customer()
    b=next(iter(p['bundles'].values()))
    if key in ('registryFingerprint','accountId'):
        b['provenance'][key]='unknown'
    elif key in ('definitionHash','sourceHash'):
        (b['runtime'] if key=='sourceHash' else b)[key]='f'*64
        p['orders'][OID]['comparisonEvidence'][key]=p['observations'][0]['decisionTrace'][key]='f'*64
    else:
        v='fixed' if key=='sizing' else 'T121_S999999_H3'
        if key=='sizing':
            b['sizing']['mode']=v
        else:
            b['strategy']['id']=v
        b['provenance']['accountId']=f"paper-batch-v1:t121-v1:{b['strategy']['id']}:{b['sizing']['mode']}"
        p['instances'][IID][key]=p['orders'][OID]['comparisonEvidence'][key]=p['observations'][0]['decisionTrace'][key]=v
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(p))
    view=svc.read(DEVICE,IID)
    assert view['offline']['warning'] and not view['offline']['candle']['available']
    assert view['summary']['liveOnly']==1 and not view['rows'][0]['paper']
    assert not svc.read(DEVICE,IID,export=True)[0]['records'][0]['diagnostics']


def test_two_halves_of_same_market_cannot_bridge_missing_client_time(tmp_path,engine):
    paper(engine)
    svc=service_at(tmp_path,engine)
    before=customer()
    before['endUs']=LIVE+1
    svc.library.ingest(raw(before))
    after=customer()
    after.update(startUs=PAPER,observations=[],events=after['events'][:1],orders={},fills={},positions={})
    svc.library.ingest(raw(after))
    view=svc.read(DEVICE,IID)
    assert len(view['offline']['spans'])==2 and view['differences']['paired']==0
    assert view['summary']['liveOnly']==view['summary']['paperOnly']==1
    assert view['summary']['settledComparable']==0


def test_malformed_old_settlement_does_not_use_settlement_as_decision(tmp_path,engine):
    body=dict(marketId=SLUG,side='DOWN',level=3,budget='4',at=PAPER+DELAY,vwap='.4',cost='3.9',fee='.1')
    engine.events.append((UID,'SETTLED',START+ROUND+60*SECOND,encode(body)))
    engine._commit()
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(customer()))
    view=svc.read(DEVICE,IID)
    assert not view['rows'][0]['paper'] and view['offline']['candle']['skipped']==1
    assert view['differences']['liveFilled']==1 and not view['differences']['execution']


def test_no_guessing_quantity_when_decimal_values_do_not_reproduce_share_grid(tmp_path,engine):
    body=dict(marketId=SLUG,side='DOWN',level=3,budget='4',at=PAPER+DELAY,delay=313.209,
              vwap='.41',cost='3.9',fee='.1',pnl='1')
    engine.events.append((UID,'SETTLED',START+ROUND+60*SECOND,encode(body)))
    engine._commit()
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(customer()))
    view=svc.read(DEVICE,IID)
    row,=view['rows']
    assert row['paper']['decisionDerived'] and not row['paper']['quantityDerived']
    assert row['paper']['quantity'] is None and not row['match']['settledComparable']
    assert view['summary']['pnlDelta'] is None


def test_bad_checkpoint_is_not_replaced_and_live_audit_survives(tmp_path,engine):
    paper(engine)
    svc=service_at(tmp_path,engine)
    p=customer()
    p['orders'][OID]['comparisonEvidence']['amountMode']='principal'
    svc.library.ingest(raw(p))
    with engine.db:
        engine.db.execute('UPDATE checkpoint SET body=?',(encode(dict(digest=SECRET)),))
    report,_=svc.read(DEVICE,IID,export=True)
    assert not report['offline']['candle']['available'] and not report['records'][0]['comparison']['paper']
    assert report['differences']['principalOrders']==1 and report['differences']['liveAlone']==1
    assert SECRET not in str(report) and SECRET in engine.db.execute('SELECT body FROM checkpoint').fetchone()[0]


def test_ledger_started_after_customer_interval_is_not_a_zero_fill(tmp_path):
    e=CandleEngine(tmp_path/'later',START+ROUND)
    try:
        svc=service_at(tmp_path,e)
        svc.library.ingest(raw(customer()))
        data=svc.read(DEVICE,IID)
        assert data['offline']['candle']['available'] and not data['offline']['candle']['overlap']
        assert '没有交集' in str(data['meta']['warnings'])
        assert data['differences']['execution']==0 and data['summary']['liveOnly']==1
    finally:
        e.close()


def test_reconnect_after_market_end_is_not_a_missing_order_or_same_market_block(tmp_path,engine):
    paper(engine)
    p=customer()
    p['endUs']=p['exportedAtUs']
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(p))
    view=svc.read(DEVICE,IID)
    assert view['offline']['candle']['unattributedIssues']==1
    assert view['offline']['candle']['skipped']==0 and '达到限额' not in str(view['meta']['warnings'])
    assert view['summary']['matched']==1 and not view['rows'][0]['paperIssues']
