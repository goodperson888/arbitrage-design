"""Client markets, v0.3.7 optional evidence and paper T121, synthetic data only."""
import sqlite3
import zlib

import pytest

from arb_research.live.reconciliation.client_contract import decode
from arb_research.live.reconciliation.client_view import ClientComparison
from arb_research.live.reconciliation.follow import follow
from arb_research.live.reconciliation.market_analysis import analyze
from arb_research.live.ladder_lab.archive import DB, FOLDER
from arb_research.portable_strategy import t121_bundle
from .test_client_candle_comparison import customer, engine, paper, rechecked, service_at
from .test_client_comparison import (DEVICE, IID, OID, PID, OTHER, CONFIG, SECRET, START, ROUND, SECOND, SLUG,
                                     LIVE, PAPER, packet, raw, journal)


SPAN = [dict(fromUs=START,toUs=START+40*ROUND)]


def row(i,live='settled',paper='settled',l=0,p=0):
    start = START+i*ROUND
    def record(state,step):
        if state:
            return dict(status=state,decisionUs=start+SECOND,step=step,pnl='-1.0260000000000001000328')
    return dict(startUs=start,side='UP',live=record(live,l),paper=record(paper,p))


def test_27_markets_are_not_27_same_direction_fills():
    rows = [row(i) for i in range(8)] + [row(i,l=1) for i in range(8,14)]
    rows += [row(i,paper=None) for i in range(14,21)]
    rows += [dict(row(21,live=None),blocking=dict(stage='risk'))]
    for i in range(22,27):
        rows.append(dict(row(i,'rejected','settled' if i < 25 else None),statusDetail='budget_mismatch',
                         match=dict(classifications=['budget_mismatch','live_fok_zero_fill']),
                         paperIssues=[] if i<25 else [dict(kind='NO_FILL')]))
    result=analyze(reversed(rows),SPAN,SPAN)
    assert result['counts']==dict(same=8,different=6,live=7,paper=4,neither=2)
    assert sum('fok_zero' in r['flags'] for r in result['markets'])==5
    assert result['live']['settled']==21 and result['paper']['settled']==18
    assert result['live']['pnl']=='-21.5460000000000021006888'
    assert result['markets'][9]['forkUs']==START+8*ROUND and result['markets'][9]['distance']==1
    assert result['markets'][9]['levelDelta']==1
    assert 'paper_missing' in result['markets'][14]['flags']


def test_market_boundaries_unknowns_no_false_fills_or_false_continuity():
    rows=[row(0,l=1),row(1,l=1),row(2),row(4,l=2),row(5,'unknown'),row(6,'partial_filled'),
          row(7,'rejected',None),dict(row(8),status='ambiguous'),row(9,l=None),row(10,paper=None),
          dict(row(10,live=None),side='DOWN')]
    result=analyze(rows,SPAN,SPAN)
    seq=result['markets']
    assert [r['group'] for r in seq]==['different','different','same','different','pending','same','missing','conflict','no_level','opposite']
    assert seq[2]['realigned'] and seq[3]['forkUs']==START+4*ROUND and seq[3]['breakBefore']
    assert result['live']['longestLoss']==3 and result['live']['fills']==7
    assert 'pnl' not in seq[5]['live'] and seq[5]['live']['filled']
    half=[dict(fromUs=START,toUs=START+ROUND-1),dict(fromUs=START+ROUND,toUs=START+3*ROUND)]
    assert analyze(rows[:2],SPAN,half)['markets'][1]['breakBefore']
    assert analyze(rows,SPAN,SPAN,starts={START,START+2*ROUND})['live']['longestLoss']==1
    assert analyze([row(i) for i in range(289)],SPAN,SPAN)['markets']==[]
    assert analyze([row(0)],SPAN,SPAN,trusted=False)['counts']=={'conflict':1}


def info():
    return dict(version=1, windowStartUs=START-ROUND,windowEndUs=START+ROUND,roundIndex=2,horizon=2,
                availableUs=START+60*SECOND,previousMarketStartUs=START-ROUND,previousOutcome='filled',
                previousResolvedUs=START+61*SECOND,previousAvailableUs=START+60*SECOND,
                waits=dict(positionUs=3*SECOND,settlementUs=SECOND,walletUs=0,sampledUs=8*SECOND,segments=2))


def test_follow_validates_time_and_does_not_infer_missing_history():
    bad=dict(info(),previousMarketStartUs=START-2*ROUND,roundIndex=True,waits={'sampledUs':126*SECOND})
    assert follow(bad,START,LIVE)==dict(version=1,availableUs=START+60*SECOND)
    assert 'previousOutcome' not in follow(info(),START,LIVE,START)
    assert 'previousResolvedUs' not in follow(dict(info(),previousResolvedUs=LIVE+1),START,LIVE)
    assert 'waits' not in follow(dict(info(),waits=dict(positionUs=True)),START,LIVE)
    assert not follow(dict(version=2,roundIndex=2),START,LIVE)


def test_037_t121_top_level_trace_position_projection_reimport_and_grid(tmp_path,engine):
    p=customer()
    p.update(version='0.3.7',startUs=START-ROUND,comparisonPolicy=dict(version=2,allowDifferentRuntimeConfig=True))
    p['instances'][IID]['createdUs']=START-ROUND
    svc=service_at(tmp_path,engine)
    paper(engine)
    svc.library.ingest(raw(p))
    f=info()
    ctx=dict(policyVersion=2,follow=dict(f,private=SECRET),runtime=dict(mode='live',step=2,sizing='martin11'),
             strategyBundle=dict(configHash=CONFIG),evidence=dict(present={'entryMotion':True,SECRET:True},missing=['book',SECRET]))
    p['orders'][OID]['comparisonContext']=ctx
    p['observations'][0]['decisionTrace']['follow']=f
    p['orders'][OID]['comparisonEvidence']['entryMotion']=dict(version=1,side='DOWN',atUs=LIVE,group='弱逆势',bestAsk=.48,
        windows={s:dict(btcDelta=0,askDelta=-.03,depthDelta=None) for s in ('1','3','5','10')})
    times=dict(resolvedUs=START+ROUND+62*SECOND,availableUs=START+ROUND+60*SECOND,labelReceivedUs=START+ROUND+5*SECOND)
    p['positions'][PID].update(times)
    # New motion is not a projection-only enrichment. Same timestamp cannot amend it.
    with pytest.raises(ValueError,match='冲突'):
        svc.library.ingest(raw(p))
    motion=p['orders'][OID]['comparisonEvidence'].pop('entryMotion')
    assert svc.library.ingest(raw(p))['updated']==1
    p['exportedAtUs']+=1
    p['orders'][OID]['comparisonEvidence']['entryMotion']=motion
    svc.library.ingest(raw(p))
    assert svc.library.ingest(raw(p))['duplicate']
    spec=t121_bundle.definition(p['instances'][IID]['strategyId'])
    frame=dict(t=PAPER,grid=True,hits={spec['group']:1},candle=t121_bundle.FINGERPRINT,synced=True,gap=False,
               m=dict(marketId=SLUG,startUs=START,endUs=START+ROUND),
               books=dict(DOWN=dict(asks=[['.45','5'],['.50','9']],sourceUs=PAPER-300000,receivedUs=PAPER-1200)))
    (tmp_path/FOLDER).mkdir()
    db=sqlite3.connect(tmp_path/FOLDER/DB)
    db.execute('CREATE TABLE blocks(id INTEGER PRIMARY KEY,first_us INTEGER,last_us INTEGER,payload BLOB)')
    frames=[dict(frame,candle='wrong'),dict(frame,grid=False),frame]
    db.execute('INSERT INTO blocks VALUES(1,?,?,?)',(PAPER,PAPER,zlib.compress(raw(frames))))
    db.commit(); db.close()
    before=engine.db.total_changes
    data=svc.read(DEVICE,IID,page_size=1)
    report,_=svc.read(DEVICE,IID,export=True)
    assert data['marketAnalysis']==report['marketAnalysis']
    market,=report['marketAnalysis']['markets']
    assert market['group']=='same' and market['follow']==f
    assert market['live']['level']==3 and market['follow']['roundIndex']==2
    assert {'position','settlement_wait'} <= set(market['flags'])
    assert market['motion']['windows']['10']['askDelta']==-.03
    assert set(times.items()) <= set(market['live'].items())
    rec,=report['records']
    sec=rec['diagnostics'][0]['decisionWindow']['seconds'][3]
    assert sec['live'][0]['follow']==f and sec['paper']['gridUs']==PAPER
    assert sec['paper']['gridSignalSide']==('UP' if spec['action']=='顺' else 'DOWN')
    assert sec['paper']['gridBook']['availableShares']=='5' and 'stage' not in sec['paper']
    assert rec['comparison']['live']['comparisonContext']['follow']==f
    assert not any(v in str(report) for v in (SECRET,CONFIG,DEVICE,IID,OID,str(tmp_path)))
    assert engine.db.total_changes==before
    p['orders'][OID]['comparisonContext']['runtime']['sizing']='fixed'
    with pytest.raises(ValueError,match='冲突'):
        decode(raw(p))


def test_risk_labels_and_attempt_are_preserved_without_counting_a_trade(tmp_path):
    p=packet(); p.update(orders={},fills={},positions={},startUs=START-ROUND)
    p['instances'][IID]['createdUs']=START-ROUND
    pending=dict(decisionId=OTHER,side='DOWN',decisionUs=LIVE,market=dict(slug=SLUG,startUs=START,endUs=START+ROUND))
    details=dict(instanceId=IID,decisionId=OTHER,mode='live')
    labels=['存在未决订单，先对账','账户存在未纳入V2的外部订单','官方结算查询失败']
    proof=dict(available=True,matched=True,inputCount=4)
    reject=dict(details,riskStatus='blocked',reasonEvidence=proof,reasons=['单笔预算投影'])
    p['events'] += [dict(type='ATTEMPT',seq=3,atUs=LIVE,details=dict(details,account=dict(pending=pending))),
                    dict(type='RISK_REJECTED',seq=4,atUs=LIVE+SECOND,details=reject)]
    svc=ClientComparison(tmp_path,{'inventory':journal(tmp_path/'journal')})
    svc.library.ingest(raw(p))
    pending['comparisonContext']=dict(follow=info())
    reject['reasons'] += labels+[SECRET]
    svc.library.ingest(raw(p))
    report,_=svc.read(DEVICE,IID,export=True)
    market,=report['marketAnalysis']['markets']
    assert market['group']=='paper' and 'risk' in market['flags'] and market['follow']==info()
    assert report['marketAnalysis']['live']['fills']==0
    rec,=report['records']
    block=rec['comparison']['blocking']
    assert block['riskStatus']=='blocked' and block['reasonEvidence']==proof
    assert block['reasons']==['单笔预算投影',*labels]
    assert rec['diagnostics'][0]['decisionWindow']['seconds'][4]['liveBlocks'][0]['reasons']==block['reasons']
    assert SECRET not in str(report)


def test_t121_filtered_veto_cannot_hide_actual_trade(tmp_path,engine):
    paper(engine); p=rechecked(); svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(p))
    data=svc.read(DEVICE,IID,status='live_pre_send_blocked',page_size=1)
    assert data['total']==1 and data['marketAnalysis']['counts']=={'same':1}
    assert data['marketAnalysis']['live']['fills']==1
    assert 'pre_send' in data['marketAnalysis']['markets'][0]['flags']


def test_same_market_disjoint_coverage_or_future_checks_are_never_joined(tmp_path):
    one=row(0,paper=None); two=row(0,live=None); two['paper']['decisionUs']+=5*SECOND
    spans=[dict(fromUs=START,toUs=START+2*SECOND),dict(fromUs=START+3*SECOND,toUs=START+ROUND)]
    assert analyze([one,two],spans,SPAN)['counts']=={'conflict':1}
    t=dict(atUs=START+2*SECOND,mode='live',side='UP',reasonCode='position',follow=info())
    checks=[t,dict(t,mode='observe',atUs=START+SECOND),dict(t,side='DOWN',atUs=START+SECOND)]
    m=analyze([one],SPAN,SPAN,traces={START:checks})['markets'][0]
    assert 'follow' not in m and 'position' not in m['flags']


def test_consecutive_markets_and_observed_trades_have_distinct_denominators():
    batch=[row(0),row(1,live='rejected'),row(2),row(4),row(5,live=None),row(6)]
    totals=analyze(batch,SPAN,SPAN)['live']
    assert totals['longestLoss']==1 and totals['longestTradeLoss']==3
    split=[dict(fromUs=START,toUs=START+3*ROUND),dict(fromUs=START+4*ROUND,toUs=START+7*ROUND)]
    assert analyze(batch,split,SPAN)['live']['longestTradeLoss']==2
    assert analyze(batch,SPAN,SPAN,starts={START,START+2*ROUND})['live']['longestTradeLoss']==1


def test_t121_pending_snapshot_has_window_but_is_not_a_fill(tmp_path,engine):
    paper(engine,stage='pending')
    svc=service_at(tmp_path,engine)
    svc.library.ingest(raw(customer()))
    market,=svc.read(DEVICE,IID)['marketAnalysis']['markets']
    assert market['group']=='pending' and not market['paper']['filled']
    assert market['paper']['level']==3 and market['paper']['follow']['roundIndex']==1
    assert 'follow' not in market


def test_first_selected_market_uses_saved_check_beyond_latest_24_not_next_second(tmp_path):
    p=packet()
    p.update(endUs=START+26*ROUND,exportedAtUs=START+26*ROUND)
    t=p['observations'][0]['decisionTrace']
    t.update(reasonCode='wallet_wait',follow=dict(version=1,roundIndex=1,horizon=0,windowStartUs=START))
    for i in range(1,26):
        start=START+i*ROUND
        at=LIVE+i*ROUND
        trace=dict(t,marketStartUs=start,marketEndUs=start+ROUND,atUs=at,probeAtUs=at,
                   reasonCode='position',follow=dict(version=1,roundIndex=i+1,horizon=0,windowStartUs=START))
        p['observations'].append(dict(atUs=at,decisionTrace=trace))
    svc=ClientComparison(tmp_path,{'inventory':journal(tmp_path/'journal')})
    svc.library.ingest(raw(p))
    data=svc.read(DEVICE,IID,page_size=1)
    assert len(data['rounds'])==24 and not any(g['startUs']==START for g in data['rounds'])
    m,=data['marketAnalysis']['markets']
    assert m['follow']['roundIndex']==1 and 'wallet_wait' in m['flags'] and 'position' not in m['flags']
    assert data['marketAnalysis']==svc.read(DEVICE,IID,export=True)[0]['marketAnalysis']
