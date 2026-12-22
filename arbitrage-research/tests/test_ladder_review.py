from decimal import Decimal as D
from pathlib import Path
import json
import runpy
import time

import pytest
from arb_research.live.entry_motion import AskTrail
from arb_research.live.paper_analytics import PaperAnalyticsObserver
from arb_research.live.round_review import fee_review
from arb_research.execution_telemetry import storage
from tests.test_execution_telemetry import NOW, evidence, book
from tests.test_paper_analytics import ledger, write_rows


def test_committed_owner_cache_reuses_other_accounts_and_rechecks_own_orders(tmp_path, monkeypatch):
    journal = tmp_path/'accounts.ndjson'
    rows = ledger([-1, -2, 1, 3])
    key = rows[0]['accountId']
    write_rows(journal, rows[:-2])
    reader = PaperAnalyticsObserver(journal, 'inventory')
    reader.isolated = True
    calls = []
    original = reader._committed
    def counted(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(reader, '_committed', counted)
    def get(**opts):
        for _ in range(25):
            data = reader.query(key, compact=True, defer=True, **opts)
            if not data['meta'].get('accountPending'):
                return data
            time.sleep(.005)
        pytest.fail('未返回详情')
    try:
        reader.refresh()
        a = get(overview=True)
        assert not a['trades'] and not a['rounds'] and a['tradesPage']['total']==3
        assert a['metrics']['recovery']['negative']==1 and a['metrics']['recovery']['worst']==-2
        with journal.open('a') as f:
            f.write(json.dumps(dict(rows[0], accountId='other', account=dict(rows[0]['account'],id='other'),atUs=26_000_000))+'\n')
        reader.refresh()
        b = get(overview=True)
        assert len(calls)==1 and b['meta']['sourceBytes']>a['meta']['sourceBytes']
        assert b['metrics']['observationEndUs']==26_000_000
        hit = get(overview=True, known_view=a['meta']['viewId'])
        assert hit['meta']['unchanged'] and 'curve' not in hit
        assert get()['rounds'][0]['before']==-3
        with journal.open('a') as f:
            for row in rows[-2:]:
                f.write(json.dumps(row)+'\n')
        reader.refresh()
        c = get(overview=True, known_view=a['meta']['viewId'])
        assert c['curve'] and c['meta']['viewId'] != a['meta']['viewId']
        assert len(calls)==3 and c['metrics']['pnl']==1 and c['metrics']['recovery']['profitable']==1
    finally:
        reader.stop()
        reader.views.stop()


def test_fee_evidence_not_charged_twice_or_inferred_from_average():
    proof = dict(fill=dict(vwap='.4',worstPrice='.4'), executionOrder={'rules':dict(rate='.05',exponent='1')})
    trade = dict(executionEvidence=proof,quantity='10',cost='4.12',fee='.12')
    result = fee_review(trade)
    assert result['principal']==4 and result['feeMatches'] and result['effective']==.412
    proof['fill']['worstPrice'] = '.41'
    assert 'feeMatches' not in fee_review(trade) and 'referenceFee' not in fee_review(trade)
    assert fee_review(dict(trade,fee=None)) is None
    assert not fee_review(dict(trade,cost='4.25'))['costMatches']


def test_motion_uses_own_ask_and_only_available_past():
    trail = AskTrail()
    def observe(offset, up, down, market='m', gen=1):
        now = NOW+int(offset*1e6)
        return trail.update({'marketId':market}, {s:book(now,asks=[(p,10)]) for s,p in [('UP',up),('DOWN',down)]},
                            {'timeSync':dict(status='synced',generation=gen)}, now)
    observe(0,'.29','.51')
    observe(.5,'.40','.40')
    x=observe(1,'.32','.47')
    assert x['UP']['move1']=='低位上穿' and x['DOWN']['move1']=='高位回落'
    assert x['UP']['move3']=='缺测'
    assert observe(2,'.34','.42')['UP']['move1']=='小幅上涨'
    assert observe(3,'.34','.42',gen=2)['UP']['move1']=='缺测'
    assert observe(4,'.34','.42',market='other',gen=2)['UP']['move1']=='缺测'


def test_first_motion_retry_and_corrected_labels_do_not_double_count(tmp_path):
    path = tmp_path/'diagnostics.sqlite3'
    db = storage.connect(path)
    base = evidence(move1='横盘', move3='小幅上涨', move5='缺测', sizing='martin11',step=2)
    with db:
        storage.record(db,dict(base,kind='attempt'))
        storage.record(db,dict(base,kind='no_fill',executionShallow=True))
        storage.record(db,dict(base,decisionUs=NOW+500000,anchorUs=NOW+800000,move1='大幅回落'))
        storage.settle(db,'m','DOWN',NOW+102_000_000)
        storage.settle(db,'m','UP',NOW+103_000_000)
    db.close()
    g = storage.query(path,source='inventory',account='a')['groups'][0]['entryStudy']
    assert list(g['move1'])==['横盘']
    m = g['level']['4']
    assert m['filledWins']==m['opportunities']==m['hasIntent']==m['executionShallow']==1
    assert m['waitUs']==800000 and D(m['netPnl'])==D('1.48')


def test_ladder_paths_and_limits():
    runner = runpy.run_path(str(Path(__file__).parents[1]/'experiments/binary_methods/T122_LADDER_REVIEW/run.py'))
    def play(wins, reset='赢即重置', ladder='重复4'):
        rows = [dict(decisionUs=i,releaseUs=i+1,officialWon=won,cycleGapAbandoned=False,
                     levels=[(.49,5000)],decisionLevels=[(.49,5000)]) for i,won in enumerate(wins)]
        return runner['replay'](rows,ladder,reset,.07)
    r = play([False]*3+[True,False])
    assert r['最大投入']==4 and r['赢单仍亏轮']==1 and -1.01 < r['未完成'] < -.99
    assert play([False]*3+[True,False],'最多补一次')['最大投入']==8
    assert play([False]*11+[True])['成交']==11
    assert play([False]*12,ladder='标准')['触顶轮']==1
    extended = play([False]*12,ladder='重复4·12笔')
    assert extended['第12笔成交']==1 and extended['最大投入']==1020
    assert -2047 <= extended['截止净额'] < -2046
    assert play([False,True],ladder='动态')['截止净额']>=0
