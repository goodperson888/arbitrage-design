from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from arb_research.live.candidates.batches import PaperBatchManager
from arb_research.live.candidates.inventory import FINGERPRINT
from arb_research.live.candidates.new_methods_engine import NewMethodEngine
from arb_research.live.ladder_lab.archive import Archive, decode, encode
from arb_research.live.ladder_lab.funnel import Funnel
from arb_research.live.ladder_lab.methods import MethodCapture, response
from arb_research.live.ladder_lab.replay import Replay
from arb_research.live.ladder_lab.service import Lab
from arb_research.live.ladder_lab.screen import DEFAULTS
from arb_research.market_clock import market_clock
from tests.test_ladder_lab import collect, frame
from tests.test_new_methods_engine import (SECOND, START, account, books, feed, fixture_engine,
                                           market, new_methods, snapshot)
from tests.test_new_methods_runtime import MARKET, pair, setup_distance


def manager_for(engine):
    d = dict(catalog='new-methods-v1', executionDelayMs=300, batchId=engine.batch_id)
    return SimpleNamespace(definitions=[d], engines={engine.batch_id:engine}, errors={}, feature_snapshot={})


def record(archive, engine, m, at, quote, data=None, labels=None):
    data, labels = data or {}, labels or {}
    engine.tick(m,quote,feed(),data,labels,at)
    archive.methods.manager.feature_snapshot = data
    inv = SimpleNamespace(probes={},fingerprint=FINGERPRINT,diagnostic_context={})
    archive.observe(m,quote,quote,feed(),{},labels,at,inv,None)


def frames(archive):
    assert not archive.error and not archive.dropped
    with closing(sqlite3.connect(archive.path)) as db:
        return [r for (blob,) in db.execute('SELECT payload FROM blocks ORDER BY id') for r in decode(blob)]


@pytest.mark.parametrize('family',['T093','T094','T095'])
def test_fixed_checkpoint_parity(tmp_path,monkeypatch,family):
    engine,spec = fixture_engine(tmp_path/'engine',monkeypatch,family=family)
    m = market()
    cp = new_methods.checkpoint_us(spec,m)
    archive = Archive(tmp_path,manager_for(engine))
    try:
        data = snapshot(m,cp-100_000)
        for side,history in data['books'][m['marketId']].items():
            history.insert(0,books(cp-5*SECOND,'.38')[side])
            history.insert(1,books(cp-3*SECOND-750_001,'.36')[side])
            history.append(books(cp+50_000,'.49')[side])
        record(archive,engine,m,cp-6*SECOND,books(cp-6*SECOND))
        record(archive,engine,m,cp+50_000,books(cp+50_000,'.49'),data)
        record(archive,engine,m,cp+300_000,books(cp+300_000,'.45'))
        settled = m['endUs']+60*SECOND
        record(archive,engine,None,settled,{},labels={m['marketId']:dict(winner='UP',receivedUs=settled)})
    finally:
        archive.close()
        engine.close()
    rows = frames(archive)
    replay = Replay(spec,'methods',engine.fingerprint)
    replay.block(rows[:2])
    pending = replay.paths[0].a['pending']
    assert pending['decisionUs']==cp and D(pending['decisionVwap'])==D('.40')
    assert rows[1]['methodEvent']['moves']['UP']['delta5']==200
    assert rows[1]['methodEvent']['moves']['UP']['move3']=='缺测'
    replay = Replay(spec,'methods',engine.fingerprint,decode(encode(replay.state)))
    replay.block(rows[2:])
    a = account(engine,'martin11')
    assert a['fills']==a['wins']==1
    for k in ('wins','fills','fees','pnl','completedPnl','cash','step'):
        assert replay.paths[0].a[k]==a[k]
    assert replay.paths[16].a['wins']==1 and replay.paths[8].a['missing']==1
    if family=='T094':
        for i,value in enumerate((.005,.02,.03)):
            rows[1]['methodEvent']['signals'][spec['id']][2] = response(value)
            r = Replay(spec,'methods',engine.fingerprint)
            r.block(rows)
            assert [p.a['wins'] for p in r.paths[19:]]==[int(j==i) for j in range(3)]


@pytest.mark.parametrize('family',['T092','T093'])
def test_depth_and_order_clock(tmp_path,monkeypatch,family):
    engine,spec = fixture_engine(tmp_path/'engine',monkeypatch,family=family)
    m = market()
    cp = new_methods.checkpoint_us(spec,m)
    archive = Archive(tmp_path,manager_for(engine))
    try:
        record(archive,engine,m,cp,books(cp,size='1'),snapshot(m,cp,size='1'))
        record(archive,engine,m,cp+SECOND,books(cp+SECOND))
        record(archive,engine,m,cp+1_300_000,books(cp+1_300_000))
    finally:
        archive.close()
        engine.close()
    rows = frames(archive)
    r = Replay(spec,'methods',engine.fingerprint)
    r.block(rows)
    assert r.paths[0].a['fills']==account(engine,'martin11')['fills']==int(family=='T092')
    assert r.paths[0].a['noFills']==int(family!='T092')
    if family=='T092':
        for mode in ('busy','future','late','missing'):
            r = Replay(spec,'methods',engine.fingerprint)
            edit = decode(encode(rows))
            if mode=='busy':
                r.paths[0].a['availableUs']=cp+1
            elif mode=='future':
                edit[-1]['books']['UP']['sourceUs']+=1
            elif mode=='late':
                edit[-2]['t']=m['endUs']-60*SECOND-300_000
                edit[-1]['t']=m['endUs']-60*SECOND
                for row in edit[-2:]:
                    row['books']=books(row['t'])
            else:
                edit[-1]['methods']=None
            r.block(edit)
            assert not r.paths[0].a['fills'] and not r.paths[0].a['pending']
    else:
        r = Replay(spec,'methods',engine.fingerprint)
        rows[0]['methodEvent']['signals'][spec['id']][1]='.39'
        rows[0]['methodEvent']['books']=books(cp)
        r.block(rows)
        assert r.paths[0].a['noFills']==1 and not r.paths[0].a['intents']


def test_default_catalogue_and_baseline_only(tmp_path):
    config = Path(__file__).parents[1]/'configs/research/paper_batches_v1.json'
    manager = PaperBatchManager(tmp_path/'batches',config,START)
    try:
        lab = Lab(tmp_path,manager)
        capture = MethodCapture(manager)
        assert not manager.errors and capture.engine is lab.methods
        assert sum(map(len,capture.schedule.values()))==63
        rows = [r for r in Funnel(lab).accounts.read() if r['source']==lab.methods.batch_id]
        assert len(rows)==63
        for r in rows:
            assert r['supported']
            source,spec,digest=lab._rule(Funnel._args(r))
            assert len(Replay(spec,source,digest).paths)==(22 if spec['family']=='T094' else 19)
        for key in manager.engines:
            if key!=lab.methods.batch_id:
                with pytest.raises(ValueError):
                    lab._rule(dict(source=key,rule=rows[0]['rule']))
    finally:
        manager.close()


def lag_sample(directory):
    features,spec,cp = setup_distance('H094-01')
    features.spots.clear()
    features.books.clear()
    for at,price,up in [(cp-5*SECOND,99.99,.36),(cp-SECOND,100.,.38),(cp,100.01,.4)]:
        features.accept_spot(price,at,at)
        features.accept_books(MARKET,pair(at,up,1-up),at)
    batch = 'new-methods-20261206-d300'
    engine = NewMethodEngine(directory/'engine',START,[spec],batch_id=batch,account_namespace=batch,
                             record_observations=False,stop_after_failure=True)
    return manager_for(engine),engine,spec,cp,features.snapshot(cp)


def record_lag(directory,manager,engine,cp,data):
    archive = Archive(directory,manager)
    try:
        record(archive,engine,MARKET,cp-6*SECOND,pair(cp-6*SECOND))
        record(archive,engine,MARKET,cp+50_000,pair(cp+50_000,.48),data)
        record(archive,engine,MARKET,cp+300_000,pair(cp+300_000))
        at = MARKET['endUs']+60*SECOND
        record(archive,engine,None,at,{},labels={MARKET['marketId']:dict(winner='UP',receivedUs=at)})
    finally:
        archive.close()
    assert not archive.error and not archive.dropped


def test_old_archive_real_signal_funnel_resume_and_freeze(tmp_path,monkeypatch):
    old = collect(tmp_path,[frame(0,1)])
    with closing(sqlite3.connect(old.path)) as db:
        db.execute('DROP TABLE method_start')  # fixture: pre-upgrade schema
        original = db.execute('SELECT payload FROM blocks WHERE id=1').fetchone()
    manager,engine,spec,cp,data = lag_sample(tmp_path)
    lab = Lab(tmp_path,manager)
    args = dict(source=engine.batch_id,rule=spec['id'])
    key = args['source']+':'+args['rule']
    try:
        assert '旧账本' in lab.request(args,run=True)['message'] and lab.thread is None
        record_lag(tmp_path,manager,engine,cp,data)
        assert account(engine,'martin11')['wins']==1
        f = Funnel(lab)
        f.change(dict(rules=dict(DEFAULTS,minTrades=1)))
        assert not f.listing(dict(detail=key))['lab']['paths']
        assert not f.listing({})['counts']['research']
        assert '手动' in lab.request(args,run=True,incremental=True)['message']
        f.tick()
        lab.thread.join(3)
        info = lab.request(args)
        assert not info['message'] and info['skipped']==1 and info['total']==info['done']
        assert [p['wins'] for p in info['result']['policies'][19:]]==[0,1,0]
        with closing(sqlite3.connect(old.path)) as db:
            assert db.execute('SELECT payload FROM blocks WHERE id=1').fetchone()==original
        f = Funnel(Lab(tmp_path,manager))
        f.tick()
        assert f.lab.thread is None
        row = f.listing(dict(pool='research'))['rows'][0][0]
        assert row['done']==row['total']==info['total']-1 and row['motion']['filtered']==1
        monkeypatch.setattr(market_clock,'now_us',lambda:info['result']['last'])
        f.change(dict(key=key,freeze=20))
        watch = f.watches[key]
        assert watch['block']==info['total'] and '初步跟随' in watch['name']
        later = decode(encode(frames(old)[1:]))
        replay = Replay(spec,'methods',engine.fingerprint,forward=watch)
        replay.block(later)
        assert not replay.state['first']
        for r in later:
            r['t']+=600*SECOND
            if r['m']:
                for k in ('startUs','endUs'):
                    r['m'][k]+=600*SECOND
            if 'methodEvent' in r:
                r['methodEvent']['at']+=600*SECOND
            for block in (r,r.get('methodEvent',{})):
                for b in block.get('books',{}).values():
                    for k in ('sourceUs','receivedUs'):
                        b[k]+=600*SECOND
            for label in r['labels'].values():
                label['receivedUs']+=600*SECOND
        replay.block(later)
        assert [p.a['wins'] for p in replay.paths]==[1,1]
    finally:
        lab.stop()
        engine.close()
