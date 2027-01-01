"""Bounded, read-only views. No full journal scan, even on a cold start."""
from contextlib import closing
import json
import sqlite3

from ...portable_strategy import t121_bundle
from .candle_signals import BATCH, RULES, fingerprint
from ..paper_analytics import filter_rows


def live_compatible(engine, uid):
    # Never advertise a different rule under the same ID. Recheck the whole
    # fingerprint only on explicit export, not on five-second summary polls.
    if engine.fingerprint != t121_bundle.FINGERPRINT:
        return False
    try:
        expected = t121_bundle.definition(uid)
        spec = engine.specs[uid]
        group = engine.groups[spec['group']]
        return (all(spec[k] == expected[k] for k in ('id', 'signal', 'group', 'action', 'horizon',
                                                      'minRemaining', 'gapReset')) and
                group['params'] == expected['params'] and group['name'] == expected['name'])
    except (ValueError, KeyError, TypeError):
        return False


def export_live(manager, uid, sizing):
    engine = _enabled(manager)
    if sizing != 'martin11':
        raise ValueError('爆量与锥形只支持11档倍投，不能导出固定金额版本')
    if uid not in engine.specs:
        raise LookupError('未找到该爆量与锥形版本')
    if not live_compatible(engine, uid) or fingerprint(engine.groups, engine.specs) != engine.fingerprint:
        raise ValueError('T121 规则与冻结指纹不一致，已拒绝导出')
    return t121_bundle.build_bundle(uid), f'{BATCH}-{uid}-martin11.strategy.json'


def listing(engine, args):
    page = max(1,int(args.get('page',1)))
    size = int(args.get('size',30))
    search = args.get('q','').strip().lower()
    order = args.get('sort','signal')
    if size not in (30,50,100) or order not in ('signal','pnl','fills','maxDrawdown','maxLossStreak'):
        raise ValueError('分页或排序无效')
    snapshot = engine.summary
    rows = []
    for k,s in engine.specs.items():
        group = engine.groups[s['group']]
        if search and search not in f"{group['name']} {k} {s['action']}".lower():
            continue
        if args.get('pool') and args['pool']!=s['pool'] or args.get('action') and args['action']!=s['action']:
            continue
        if args.get('h') and args['h']!=str(s['horizon']):
            continue
        account = snapshot[k]
        pair = account.get('gapPair',{})
        if args.get('pair') and pair.get('state') != args['pair']:
            continue
        if args.get('funds')=='keep' and pair.get('keep'):
            b = pair['keep']
            account = dict(account,**b)
            account.update(pnl=float(b['pnl']),maxDrawdown=float(b['maxDrawdown']),
                roiPct=float(b['pnl'])/20.47,maxDrawdownPct=float(b['maxDrawdown'])/20.47,
                settledTrades=b['wins']+b['losses'],failures=b['capLossCycles'],
                balanceStatus='failure_stopped' if b['capLossCycles'] else 'insufficient_balance' if b['stopped'] else 'active',
                status=b['stopReason'] or ('等待结算' if b['position'] else '待执行' if b['pending'] else '等待信号'))
        rows.append(dict(s,**account,observationDays=(engine.last_tick-engine.started)/86400000000))
    rows = filter_rows(rows,args.get('filters','[]'))
    rows.sort(key=lambda r:r[order],reverse=order in ('pnl','fills'))
    groups = {}
    for r in rows:
        group = engine.groups[r['group']]
        if group['id'] not in groups:
            groups[group['id']] = dict(id=group['id'],name=group['name'],total=len(group['versions']),
                                       best=r,matched=[])
        groups[group['id']]['matched'].append(r['id'])
    pages = max(1,(len(groups)+size-1)//size)
    page = min(page,pages)
    visible = list(groups.values())[(page-1)*size:page*size]
    for group in visible:
        group['revision'] = max(snapshot[k]['detailRevision'] for k in engine.groups[group['id']]['versions'])
        row = group['best']
        row['liveCompatible'] = live_compatible(engine, row['id'])
    return dict(rows=visible,page=page,totalPages=pages,
                total=len(groups),versions=len(rows),bars=engine.ready_bars,start=engine.started,
                tick=engine.last_tick,revision=engine.revision,session=engine.session,market=engine.market_id,
                ready=bool(engine.market_id and engine.market_id==engine.processed))


def detail(engine, uid, args):
    spec = engine.specs[uid]
    group = engine.groups[spec['group']]
    tab = args.get('tab','summary')
    if tab not in ('summary','trades','losses','issues','levels'):
        raise ValueError('未知详情')
    page = max(1,min(1000000,int(args.get('page',1))))
    # Independent WAL read transaction. No locks on the order worker.
    with closing(sqlite3.connect(engine.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        a = json.loads(db.execute('SELECT body FROM balances WHERE rule=?',(uid,)).fetchone()[0])
        events = []
        limit = 200 if tab=='summary' else 30
        if tab!='levels':
            kind = {'issues':'ISSUE','losses':'LOSS'}.get(tab,'SETTLED')
            events = [json.loads(v) for v, in db.execute(
                'SELECT body FROM events WHERE rule=? AND kind=? ORDER BY seq DESC LIMIT ? OFFSET ?',
                (uid,kind,limit+1,(page-1)*limit))]
    summary = engine.summary
    return dict(account={k:a[k] for k in ('cash','pnl','wins','losses','maxDrawdown','maxLossStreak',
        'maxSegmentLossStreak','noFills','completedPnl','completedRounds','cyclePnl','gapPnl','stopPnl',
        'failurePnl','negativeWinCycles','bestRound','levels','maxBudget','step','fees','stopped')},
        comparisonBatch=BATCH, runtimeFamily='t121',
        versions=[dict(engine.specs[k],liveCompatible=live_compatible(engine,k),**summary[k]) for k in group['versions']],
        name=group['name'],events=events[:limit],more=len(events)>limit,params=group['params'])


def _enabled(manager):
    engine = getattr(manager,'candle',None)
    error = getattr(manager,'errors',{}).get(BATCH)
    if not engine or error or engine.failure or engine.closed:
        raise ValueError(error or getattr(engine,'failure',None) or '爆量与锥形批次未启用')
    return engine


def query(manager,args):
    engine = _enabled(manager)
    uid = args.get('id')
    if uid is None:
        return listing(engine,args), None
    if uid not in engine.specs:
        raise ValueError('该策略版本不在入选清单中')
    if args.get('export')=='1':
        spec = engine.specs[uid]
        group = engine.groups[spec['group']]
        definition = dict(zip(('family','volume','shape','direction','color','condition'),group['params']))
        return dict(schemaVersion=1,packageType='arbitrage.paper.t121',paperOnly=True,
                    catalog=BATCH,registryFingerprint=engine.fingerprint,execution=RULES,
                    strategy=dict(**spec,**definition,name=group['name'])), uid+'.paper.json'
    return detail(engine,uid,args), None
