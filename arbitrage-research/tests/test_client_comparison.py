"""Synthetic offline dossiers: no customer data, live store or production journal."""
from copy import deepcopy
from functools import lru_cache
import json
from urllib.parse import quote

import pytest

from arb_research.live.reconciliation.client_contract import MAX_FILE, decode
from arb_research.live.reconciliation.client_view import ClientComparison
from arb_research.live.strategy_export import REGISTRY, export_strategy
from .test_dashboard_live_comparison import comparison_api
from .test_paper_comparison_seconds import (ACCOUNT,FINGERPRINT,LIVE,PAPER,ROUND,RULE,SECOND,SLUG,START,
                                            observations,sample,save_stages)

DEVICE, IID, OID, FID, PID, OTHER = (c*32 for c in '123456')
CONFIG = 'a'*64
SECRET = 'DO_NOT_PERSIST_LOCAL_VALUE'


def raw(obj):
    return json.dumps(obj,ensure_ascii=False).encode()


@lru_cache(maxsize=162)
def exported_bundle(rule, sizing):
    # A real instance retains its original bundle including the export timestamp.
    return export_strategy({}, 'inventory', rule, sizing)[0]


def profile(package, iid, rule=RULE, sizing='martin11'):
    bundle = deepcopy(exported_bundle(rule, sizing))
    content = bundle['contentHash']
    package['bundles'][content] = bundle
    bundle['strategy']['name'] = SECRET
    package['instances'][iid] = dict(id=iid,createdUs=START-SECOND,contentHash=content, strategyId=rule,
                                     sizing=sizing,configHash=CONFIG,baseAmount='1',amountMode='total')
    return bundle


def packet(device=DEVICE, pending=False):
    p = dict(application='arbitrage-live-v2',reportType='clientComparison',schemaVersion=1,version='0.2.42',
             deviceId=device, startUs=START,endUs=START+ROUND,exportedAtUs=START+ROUND+(0 if pending else 65*SECOND),
             instances={},bundles={},orders={},positions={},fills={},events=[],observations=[],path=SECRET)
    bundle = profile(p,IID)
    ident = dict(instanceId=IID, definitionHash=bundle['definitionHash'], sourceHash=bundle['runtime']['sourceHash'],
                 configHash=CONFIG, strategyId=RULE,sizing='martin11',side='DOWN',mode='live')
    m = dict(startUs=START,endUs=START+ROUND,slug=SLUG,marketId='numeric',conditionId=SECRET)
    evidence = dict(ident, budget='4',step=2,initialCapital='2047',decisionUs=LIVE,acknowledgedUs=START+ROUND+1)
    p['orders'][OID] = dict(id=OID,instanceId=IID,market=m,side='DOWN',orderType='FOK',status='UNKNOWN' if pending else 'FILLED',
                            tokenId=SECRET,remoteId=SECRET,comparisonEvidence=evidence)
    if not pending:
        p['positions'][PID] = dict(id=PID,orderId=OID,instanceId=IID,status='RESOLVED',quantity='8',fee='0.1',cost='3.9',pnl='1.1664')
        p['fills'][FID] = dict(id=FID,orderId=OID,status='CONFIRMED',quantity='8',price='.475',principal='3.8',fee='.1')
    tr = dict(ident, schemaVersion=1,marketStartUs=START,marketEndUs=START+ROUND,atUs=LIVE,stage='intent',level=3,
              budget='4',probeAtUs=LIVE,probeAllowed=True,score='-1.11',token=SECRET,
              book=dict(bestAsk='.48',sourceUs=LIVE-5000,receivedUs=LIVE-1000,freshnessSource='market_stream',private=SECRET))
    p['events'] = [dict(type='LIVE_ENABLED',seq=1,atUs=START-100,details={'instanceId':IID}),
                   dict(type='ENTRY_CHECK',seq=2,atUs=LIVE,details=dict(instanceId=IID,decisionTrace=tr))]
    p['observations'] = [dict(atUs=LIVE,decisionTrace=tr)]
    return p


def journal(path, seconds=(PAPER,), budget='4'):
    entries=[]
    account = dict(rule=RULE,sizing='martin11',step=2,id=ACCOUNT,cash='2047')
    base = dict(accountId=ACCOUNT,fingerprint=FINGERPRINT)
    entries.append(dict(base,type='ACCOUNT_STARTED',atUs=START-SECOND,account=account))
    for t in seconds:
        start = t//ROUND*ROUND
        m = dict(marketId=f'btc-updown-5m-{start//SECOND}',startUs=start,endUs=start+ROUND)
        pending = dict(side='DOWN',decisionUs=t,budget=budget,market=m)
        entries.extend([dict(base,type='ATTEMPT',atUs=t,account=dict(account,pending=pending)),
            dict(base,type='FILLED',atUs=t+300000,marketId=m['marketId'],side='DOWN',quantity='8',vwap='.48',
                 fee='.1',cost='3.94',account=dict(account,position=dict(pending,executionUs=t+300000))),
            dict(base,type='SETTLED',atUs=start+ROUND+60000000,marketId=m['marketId'],side='DOWN',pnl='1',
                 winner='DOWN',won=True,account=account)])
    path.write_bytes(b''.join(raw(e)+b'\n' for e in entries))
    return path


def test_multi_device_multi_strategy_independent_revisions_alias_and_export(tmp_path):
    path = journal(tmp_path/'journal')
    stages = save_stages(tmp_path)
    part = observations(tmp_path,[sample(features=True)])
    before = {f:f.read_bytes() for f in (path,stages,part)}
    service = ClientComparison(tmp_path,{'inventory':path})
    assert service.library.catalog() == {'clients':[]} and not service.library.path.exists()
    pack=packet(pending=True)
    assert service.library.ingest(raw(pack),'甲机')['added']==1
    assert service.read(DEVICE,IID)['summary']['pending']==1
    settled=packet()
    profile(settled,OTHER,'T073_A6_NONE','fixed')
    assert service.library.ingest(raw(settled))['updated']==1
    assert service.library.ingest(raw(settled))['duplicate']
    assert service.library.ingest(raw(pack))['duplicate']
    service.library.rename(DEVICE,'新别名')
    # A separate customer can have the same masked order and instance keys.
    service.library.ingest(raw(packet(OTHER,pending=True)),'乙机')
    service=ClientComparison(tmp_path,{'inventory':path})
    clients=service.library.catalog()['clients']
    assert len(clients)==2 and sum(len(c['instances']) for c in clients)==3
    assert service.read(OTHER,IID)['summary']['liveAllSettledPnl'] is None
    assert service.read(DEVICE,OTHER)['total']==0
    data=service.read(DEVICE,IID,date_from='2026-12-26',date_to='2026-12-26')
    assert data['offline']['alias']=='新别名' and data['total']==data['summary']['matched']==1
    assert data['summary']['pnlDelta']=='0.1664' and data['summary']['liveAllSettledPnl']=='1.1664'
    assert data['differences']['same']==1 and data['rounds'][0]['observationSeconds']==1
    assert data['rows'][0]['match']['confidence']=='candidate'
    payload,name=service.read(DEVICE,IID,export=True,ids=[data['rows'][0]['id']],revision=data['offline']['revision'])
    assert name=='paper-client-comparison-20261226-0110.json'
    center=payload['records'][0]['diagnostics'][0]['decisionWindow']['seconds'][3]
    assert center['paperMinusLiveUs']==21622 and len(center['live'])==1
    assert center['paper']['stage']['reason']=='卖一超出上限' and center['live'][0]['book']['bestAsk']=='.48'
    assert all(value not in str(payload) for value in (DEVICE,IID,OID,SECRET,CONFIG,'新别名',str(tmp_path)))
    assert SECRET.encode() not in service.library.path.read_bytes()
    assert all(f.read_bytes()==body for f,body in before.items())
    assert not (tmp_path/'comparison/config.json').exists()
    with pytest.raises(ValueError):
        service.read(OTHER,OTHER)
    with pytest.raises(ValueError):
        service.read(DEVICE,IID,export=True,revision=1)


def test_nonoverlapping_enable_intervals_do_not_fill_holes(tmp_path):
    path=journal(tmp_path/'journal', (PAPER,PAPER+ROUND,PAPER+2*ROUND,PAPER+3*ROUND))
    service=ClientComparison(tmp_path,{'inventory':path})
    for i in (0,2):
        p=packet()
        p.update(startUs=START+i*ROUND,endUs=START+(i+1)*ROUND,exportedAtUs=START+(i+1)*ROUND,
                 events=p['events'][:1],observations=[],orders={},positions={},fills={})
        service.library.ingest(raw(p))
    data=service.read(DEVICE,IID)
    assert data['total']==data['summary']['paperOnly']==2
    assert sorted(r['startUs'] for r in data['rows']) == [START,START+2*ROUND]
    assert len(data['offline']['spans'])==2 and len(data['instances'][0]['activeIntervals'])==2
    assert '空档' in str(data['meta']['warnings'])
    assert service.read(DEVICE,IID,page=2,page_size=1)['rows'][0]['startUs']==START
    payload,_=service.read(DEVICE,IID,export=True,status='paper_only')
    assert all(r['diagnostics'][0]['decisionWindow']['basis']=='paper' for r in payload['records'])


def test_no_enabled_interval_no_paper_only_and_no_order_from_trace(tmp_path):
    service=ClientComparison(tmp_path,{'inventory':journal(tmp_path/'journal')})
    p=packet()
    p.update(orders={},fills={},positions={},events=p['events'][1:])
    service.library.ingest(raw(p))
    data=service.read(DEVICE,IID)
    assert data['total']==0 and data['roundCount']==1 and '启用区间' in str(data['meta']['warnings'])


def test_changed_config_is_a_warning_not_an_identity_change_and_32_place_cost(tmp_path):
    service=ClientComparison(tmp_path,{'inventory':journal(tmp_path/'journal',budget='16')})
    p=packet(pending=True)
    service.library.ingest(raw(p))
    pending = service.read(DEVICE,IID)
    assert pending['differences']['funds'] == 1 and pending['differences']['execution'] == 0
    new=packet()
    new['instances'][IID].update(configHash='b'*64,baseAmount='2')
    cost='1.02600000000000010003281234567890'
    new['fills'].clear()
    new['positions'][PID]['cost']=cost
    service.library.ingest(raw(new))
    data=service.read(DEVICE,IID)
    assert data['offline']['configChanged'] and data['offline']['baseAmount']=='2'
    assert data['differences']['funds']==1 and not data['summary']['settledComparable']
    assert service.read(DEVICE,IID,export=True)[0]['records'][0]['comparison']['live']['cost']==cost
    new['positions'][PID]['cost'] += '1'
    with pytest.raises(ValueError):
        decode(raw(new))


def test_older_different_range_cannot_roll_back_status(tmp_path):
    service=ClientComparison(tmp_path)
    service.library.ingest(raw(packet()))
    old=packet(pending=True)
    old['startUs']+=SECOND
    result=service.library.ingest(raw(old))
    assert result['unchanged']==1
    assert service.read(DEVICE,IID)['summary']['liveAllSettledPnl']=='1.1664'


def test_conflicts_rollback_and_unverifiable_source_is_not_matched(tmp_path):
    service=ClientComparison(tmp_path,{'inventory':journal(tmp_path/'journal')})
    p=packet()
    service.library.ingest(raw(p),'原始别名')
    bad=deepcopy(p)
    next(iter(bad['bundles'].values()))['provenance']['accountId']='unknown'
    with pytest.raises(ValueError,match='冲突'):
        service.library.ingest(raw(bad),'不能覆盖')
    assert service.library.catalog()['clients'][0]['alias']=='原始别名'
    bad['deviceId']=OTHER
    service.library.ingest(raw(bad))
    data=service.read(OTHER,IID)
    assert data['offline']['warning'] and not data['summary']['matched']
    assert service.read(OTHER,IID,export=True)[0]['records'][0]['diagnostics']==[]
    bad=deepcopy(p)
    bad['instances'][IID]['sizing']='fixed'
    with pytest.raises(ValueError,match='冲突'):
        service.library.ingest(raw(bad))
    bad=deepcopy(p)
    bad['observations'][0]['decisionTrace']['strategyId']='T073_A6_NONE'
    with pytest.raises(ValueError,match='冲突'):
        service.library.ingest(raw(bad))


@pytest.mark.parametrize('bad',[b'',b'{}',b'{"type":1,"type":2}',b'not a file',b'{"value":NaN}',b'\xff'])
def test_invalid_client_file_rejected_without_writing(tmp_path,bad):
    lib=ClientComparison(tmp_path).library
    with pytest.raises(ValueError):
        lib.ingest(bad)
    assert not lib.path.exists()


def test_caps_and_contract(tmp_path):
    with pytest.raises(ValueError):
        decode(b' '* (MAX_FILE+1))
    for values in (dict(deviceId='not masked'),dict(schemaVersion=2),dict(reportType='entryHistory'),
                   dict(endUs=START+86400*SECOND+1),dict(instances={})):
        with pytest.raises(ValueError):
            decode(raw(dict(packet(),**values)))


def test_offline_http_separate_from_local_link_and_stale_exports(comparison_api):
    server,request,base=comparison_api
    assert request('/clients')[1]=={'clients':[]}
    assert request('/clients/import',packet(),headers={'Origin':'https://example.invalid'})[0]==403
    assert request('/clients/import',packet(),headers={'Content-Type':'text/plain'})[0]==400
    assert request('/clients/import',packet(),headers={'X-Client-Alias':quote('家庭主机')})[0]==200
    assert request('/clients/import',packet())[1]['duplicate']
    assert request('/clients')[1]['clients'][0]['alias']=='家庭主机'
    key=f'?clientId={DEVICE}&instanceId={IID}'
    code,data=request('/clients/query'+key)
    assert code==200 and data['summary']['liveAllSettledPnl']=='1.1664'
    assert request('/clients/query'+key+'&path=forbidden')[0]==400
    scope=dict(clientId=DEVICE, instanceId=IID, revision=data['offline']['revision'])
    assert request('/clients/export',scope)[1]['records'][0]['diagnostics'][0]['decisionWindow']['anchorUs']==LIVE
    assert request('/clients/export',dict(scope,revision=0))[0]==400
    assert request('/clients/alias',dict(clientId=DEVICE,alias='新设备'))[0]==200
    assert request('/clients')[1]['clients'][0]['alias']=='新设备'
    assert not server.live_comparison.calls


def test_same_market_disjoint_partial_files_and_cross_device_ids(tmp_path):
    service = ClientComparison(tmp_path,{'inventory':journal(tmp_path/'journal',(START+55*SECOND,))})
    first = packet()
    first.update(endUs=START+70*SECOND, orders={},fills={},positions={},events=first['events'][:1],observations=[])
    last = packet()
    last['startUs'] = START+110*SECOND
    for p in (first,last,dict(last,deviceId=OTHER)):
        service.library.ingest(raw(p))
    data = service.read(DEVICE,IID)
    assert data['summary']['paperOnly'] == data['summary']['liveOnly'] == 1
    assert not data['summary']['settledComparable']
    selection = next(row['id'] for row in data['rows'] if row.get('live'))
    with pytest.raises(ValueError,match='重选'):
        service.read(OTHER,IID,export=True,ids=[selection])


def test_different_config_hash_between_event_and_profile_kept_not_exposed(tmp_path):
    service = ClientComparison(tmp_path)
    p = packet()
    p['observations'][0]['decisionTrace']['configHash']='e'*64
    service.library.ingest(raw(p))
    data = service.read(DEVICE,IID)
    assert data['offline']['configChanged'] and '不同配置' in str(data['meta']['warnings'])
    assert 'e'*64 not in str(data) and 'e'*64 not in str(service.read(DEVICE,IID,export=True))
    p['observations'][0]['decisionTrace']['configHash']='malformed'
    with pytest.raises(ValueError):
        service.library.ingest(raw(p))


def test_local_block_and_partial_evidence_are_not_live_fills(tmp_path):
    service=ClientComparison(tmp_path, {'inventory':journal(tmp_path/'journal')})
    p=packet()
    p.update(fills={},positions={},observations=[])
    p['events']=p['events'][:1]
    order=p['orders'][OID]
    order['comparisonEvidence'].pop('acknowledgedUs')
    order.update(status='REJECTED',rejectStage='SEND_GATE_REJECTED',reason='深度不足 '+SECRET)
    service.library.ingest(raw(p))
    data=service.read(DEVICE,IID)
    assert data['summary']['statusDetails']['live_pre_send_blocked']==1
    assert data['differences']['execution'] == 1
    assert data['summary']['liveAllSettledPnl'] is None
    diag=service.read(DEVICE,IID,export=True)[0]['records'][0]
    assert diag['comparison']['live']['fok'] is True and SECRET not in str(diag)
    assert not diag['diagnostics'][0]['decisionWindow']['seconds'][3]['live']


def test_all_inventory_profiles_detected_in_one_package(tmp_path):
    p = packet()
    p.update(instances={}, bundles={}, orders={}, fills={}, positions={}, events=[], observations=[])
    for i, spec in enumerate(REGISTRY['strategies']):
        for j, mode in enumerate(('fixed', 'martin11')):
            profile(p, f'{2*i+j:032x}', spec['id'], mode)
    library = ClientComparison(tmp_path).library
    assert library.ingest(raw(p))['instances'] == 162
    instances = library.catalog()['clients'][0]['instances']
    assert len({(i['strategyId'], i['sizing']) for i in instances if not i['warning']}) == 162


def test_observer_trace_is_replay_only_and_outer_identity_is_checked(tmp_path):
    p = packet()
    p.update(orders={}, fills={}, positions={}, events=p['events'][1:])
    p['observations'][0]['decisionTrace'].update(mode='observe', stage='observe')
    service = ClientComparison(tmp_path, {'inventory':journal(tmp_path/'journal')})
    service.library.ingest(raw(p))
    data = service.read(DEVICE, IID)
    assert data['total'] == 0 and data['rounds'][0]['mode'] == 'observe'
    assert '观察模式' in str(data['rounds'][0])
    p['events'][0]['details']['sizing'] = 'fixed'
    with pytest.raises(ValueError, match='冲突'):
        decode(raw(p))


def test_reused_fill_id_cannot_charge_another_order_and_alias_is_rolled_back(tmp_path):
    p = packet()
    service = ClientComparison(tmp_path)
    service.library.ingest(raw(p), '甲')
    p['orders'][OTHER] = p['orders'].pop(OID)
    p['orders'][OTHER]['id'] = OTHER
    p['fills'][FID]['orderId'] = OTHER
    p['positions'].clear()
    with pytest.raises(ValueError, match='归属冲突'):
        service.library.ingest(raw(p), '乙')
    data = service.read(DEVICE, IID)
    assert data['total'] == 1 and data['offline']['alias'] == '甲'


@pytest.mark.parametrize('digits', ['1', '0260000000000001000328', '1'*28, '1'*32])
def test_decimal_cost_is_kept_as_supplied(digits):
    p = packet()
    p['positions'][PID]['cost'] = '1.' + digits
    assert decode(raw(p))['orders'][OID]['positions'][PID]['cost'] == '1.' + digits


def test_034_partial_trace_codes_survive_reimport_and_stay_on_their_own_second(tmp_path):
    p = packet()
    p['version'] = '0.3.4'
    service = ClientComparison(tmp_path, {'inventory':journal(tmp_path/'journal')})
    service.library.ingest(raw(p))  # What an older importer persisted, without either field.
    event = p['events'][1]['details']
    event['decisionTrace'] = dict(event['decisionTrace'], reasonCode='clock', reasonLabel=SECRET)
    t = p['observations'][0]['decisionTrace']
    t.update(recoveryStage='book_DOWN', recoveryLabel=SECRET)
    for i, code in [(-1,'settlement_wait'), (1,'wallet_wait'), (2,'position')]:
        at = LIVE+i*SECOND
        tr = dict(t, stage='hold', atUs=at, reasonCode=code, recoveryStage=SECRET, book={})
        for k in ('side', 'probeAtUs', 'probeAllowed'):
            tr.pop(k)
        if i < 0:
            p['events'].append(dict(type='ENTRY_CHECK', seq=3, atUs=at, details=dict(instanceId=IID,decisionTrace=tr)))
        else:
            p['observations'].append(dict(atUs=at, decisionTrace=tr))
    assert service.library.ingest(raw(p))['unchanged'] == 1
    assert service.library.ingest(raw(p))['duplicate']
    view = service.read(DEVICE,IID)
    assert view['rounds'][0]['trace']['reasonLabel'] == '等待可靠校时'
    assert view['rounds'][0]['observationSeconds'] == 3
    report,_ = service.read(DEVICE,IID,export=True)
    diag, = report['records'][0]['diagnostics']
    assert [t['reasonCode'] for t in diag['traceTimeline']] == ['settlement_wait','clock','wallet_wait','position']
    seconds = diag['decisionWindow']['seconds']
    assert not seconds[1]['live'] and not seconds[-1]['live']
    before, center, after, end = [s['live'][0] for s in seconds[2:6]]
    assert before['relation'] == 'unknown_side' and '上一笔已结算' in before['reasonLabel']
    assert 'recoveryStage' not in before and center['reasonCode'] == 'clock'
    assert center['recoveryStage'] == 'book_DOWN' and center['recoveryLabel'] == '等待新 DOWN 盘口'
    assert '余额快照' in after['reasonLabel'] and '已有持仓' in end['reasonLabel']
    assert SECRET not in str(report) and SECRET.encode() not in service.library.path.read_bytes()
    # A second nonempty reason isn't an upgrade, even from a more recent export.
    conflict = deepcopy(p)
    conflict['events'][1]['details']['decisionTrace']['reasonCode'] = 'book'
    with pytest.raises(ValueError,match='冲突'):
        service.library.ingest(raw(conflict))
    assert service.read(DEVICE,IID)['offline']['revision'] == view['offline']['revision']
    conflict['observations'][0]['decisionTrace']['reasonCode'] = 'position'
    with pytest.raises(ValueError,match='冲突'):
        decode(raw(conflict))


@pytest.mark.parametrize('bad',[SECRET,'CLOCK', {'code':'clock'}, ['book_UP'], True, None])
def test_034_unknown_optional_diagnostics_never_become_public_text(bad):
    p = packet()
    p['observations'][0]['decisionTrace'].update(reasonCode=bad,recoveryStage=bad,reasonLabel=SECRET)
    trace = decode(raw(p))['traces'][0]['trace']
    assert not {'reasonCode','recoveryStage','reasonLabel','recoveryLabel'} & trace.keys()
    assert trace['stage'] == 'intent' and SECRET not in str(trace)


def test_034_one_verified_risk_event_is_not_a_submission_or_a_trace(tmp_path):
    p = packet()
    p.update(version='0.3.4', orders={},fills={},positions={})
    p['observations'][0]['decisionTrace'].update(stage='risk', reasonCode='risk')
    pending = dict(decisionId=OTHER, side='DOWN', decisionUs=LIVE, market=dict(slug=SLUG,startUs=START,endUs=START+ROUND))
    p['events'].extend([
        dict(type='ATTEMPT',seq=3,atUs=LIVE,details=dict(instanceId=IID,decisionId=OTHER,mode='live',account=dict(pending=pending))),
        dict(type='RISK_REJECTED',seq=4,atUs=LIVE+SECOND,details=dict(instanceId=IID,decisionId=OTHER,reasons=[])),
    ])
    svc = ClientComparison(tmp_path, {'inventory':journal(tmp_path/'journal')})
    svc.library.ingest(raw(p))
    allowed = ['可用余额尚未核对或已过期','自动分档等待重新核对','超过实例可分配资金','全局分配资金投影',
               '单笔预算投影','总风险敞口投影','UTC当日净亏损投影','已实现高点回撤投影']
    p['events'][-1]['details']['reasons'] = [*allowed,SECRET]
    svc.library.ingest(raw(p))
    report,_ = svc.read(DEVICE,IID,export=True)
    row, = report['records']
    assert report['differences']['liveOrders'] == 0 and not row['comparison']['live']
    assert row['comparison']['statusDetail'] == 'live_risk_blocked'
    assert row['comparison']['blocking']['reasons'] == allowed
    seconds = row['diagnostics'][0]['decisionWindow']['seconds']
    assert seconds[3]['live'][0]['reasonCode'] == 'risk' and 'liveBlocks' not in seconds[3]
    assert not seconds[4]['live'] and seconds[4]['liveBlocks'][0]['reasons'] == allowed
    assert seconds[4]['liveBlocks'][0]['rejectStage'] == 'RISK_REJECTED'
    assert all(value not in str(report) for value in (DEVICE, IID, OTHER, SECRET, CONFIG))
    p['events'][-1]['details']['reasons'] = ['已核对可用资金或授权额度不足']
    with pytest.raises(ValueError,match='冲突'):
        svc.library.ingest(raw(p))


def test_v036_comparison_policy_and_runtime_context_are_preserved_without_runtime_guessing():
    p = packet()
    p['comparisonPolicy'] = dict(version=2, allowDifferentRuntimeConfig=True)
    p['orders'][OID]['comparisonEvidence']['comparisonContext'] = {
        'policyVersion': 2,
        'allowDifferentRuntimeConfig': True,
        'runtime': {'mode': 'live', 'sizing': 'martin11', 'amountMode': 'principal',
                    'step': 2, 'initialCapital': '50', 'budget': '4', 'cap': '.50'},
        'strategyBundle': {'contentHash': p['orders'][OID]['comparisonEvidence']['contentHash']
                           if 'contentHash' in p['orders'][OID]['comparisonEvidence'] else exported_bundle(RULE, 'martin11')['contentHash']},
        'evidence': {'mode': 'candidate_window', 'windowBeforeUs': 3_000_000,
                     'windowAfterUs': 3_000_001, 'present': ['decision'], 'missing': ['book'],
                     'networkRequestsAdded': False},
    }
    decoded = decode(raw(p))
    assert decoded['comparisonPolicy'] == {'version': 2, 'allowDifferentRuntimeConfig': True}
    evidence = decoded['orders'][OID]['order']['comparisonEvidence']
    assert evidence['comparisonContext']['runtime']['amountMode'] == 'principal'
    assert evidence['comparisonContext']['evidence']['missing'] == ['book']


def test_v036_reason_evidence_preserves_bounded_match_metadata():
    from arb_research.live.reconciliation.client_contract import _event

    clean = _event('RISK_REJECTED', {
        'reasonEvidence': {
            'available': True,
            'matched': False,
            'inputCount': 3,
            'unexpected': 'not exported',
        },
        'riskStatus': 'blocked',
        'reasons': [],
    })
    assert clean['reasonEvidence'] == {'available': True, 'matched': False, 'inputCount': 3}
    assert clean['riskStatus'] == 'blocked'
