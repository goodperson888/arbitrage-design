from datetime import datetime
import sqlite3

import pytest

from arb_research.live.entry_records import BEIJING, SECOND, _continuity, query_entries
from arb_research.live.execution_diagnostics import PaperExecutionDiagnostics
from .test_retry_paper import make_engine, inputs, market, NOW, START, account


@pytest.fixture
def paper(tmp_path, monkeypatch):
    engine = make_engine(tmp_path/'accounts')
    trace = PaperExecutionDiagnostics(tmp_path/'diagnostics')
    trace.attach(engine, 'retry')
    monkeypatch.setattr('arb_research.live.entry_records.time.time_ns', lambda: (START+301*SECOND)*1000)
    try:
        yield engine, trace
    finally:
        engine.close()
        trace.close()


def tick(paper, at=NOW, **kwargs):
    engine, trace = paper
    books, feed, data = inputs(at, **kwargs)
    trace.context([engine], market(), books, feed, at)
    engine.tick(market(), books, feed, data, {}, at)


def read(paper, **params):
    engine, trace = paper
    engine.entry_trace.save()
    assert trace.observer.flush() and not trace.observer.health['invalid']
    filters = dict(source='retry', account=account(engine)['id'],
                   date=datetime.fromtimestamp(START/SECOND, BEIJING).date().isoformat())
    return query_entries(trace.path, **{**filters, **params})


def test_retry_and_first_rejection_count_once_with_price_and_execution_depth(paper):
    engine, trace = paper
    account(engine)['step'] = 1
    tick(paper, size='.01')
    tick(paper, NOW+SECOND)
    tick(paper, NOW+1_300_000, size='.01')
    tick(paper, NOW+2*SECOND)
    tick(paper, NOW+2_300_000)
    trace.snapshot(None, {}, {}, {market()['marketId']:dict(winner='UP')}, START+301*SECOND)
    result = read(paper)
    assert result['counts'] == {'filled': 1}
    assert result['continuity']['filledMarkets'] == 1
    assert result['breakdown'] == {'filled': dict(total=1, known=1, wins=1)}
    item, = result['items']
    assert item['step'] == 1 and item['budget'] == '2'
    assert item['reason'] == '重试后成交' and 'depth' in item['checks']
    assert [a['status'] for a in item['attempts']] == ['no_fill', 'filled']
    assert item['attempts'][0]['depthAtCapShares'] == '0.01'
    assert item['attempts'][1]['actualDelayMs'] == 300
    assert read(paper, status='unfilled')['total'] == 0
    assert read(paper, source='other')['total'] == 0
    assert read(paper, account='other')['total'] == 0


def test_no_submit_direction_counts_only_after_label_and_uses_beijing_minutes(paper):
    engine, trace = paper
    for i in range(75):
        tick(paper, NOW+i*SECOND, size='.01')
    first = read(paper, group='depth')
    assert first['counts'] == {'unfilled': 1}
    assert first['breakdown']['depth'] == dict(total=1, known=0, wins=0)
    trace.snapshot(None, {}, {}, {market()['marketId']:dict(winner='UP')}, START+301*SECOND)
    result = read(paper, minute=datetime.fromtimestamp(NOW/SECOND, BEIJING).strftime('%H:%M'))
    assert result['breakdown']['depth']['wins'] == 1
    item, = result['items']
    assert item['status'] == 'rejected' and not item['attempts'] and item['won']
    assert account(engine)['step'] == account(engine)['losses'] == 0
    assert read(paper, minute=datetime.fromtimestamp(START/SECOND+300, BEIJING).strftime('%H:%M'))['total'] == 0
    with sqlite3.connect(trace.path) as db:
        assert db.execute("SELECT count(*) FROM meta WHERE key LIKE 'entry1:%'").fetchone()[0] == 1


def test_idle_is_searchable_and_never_credited_as_unfilled_trade(paper):
    paper[0].last_tick = NOW-SECOND
    tick(paper, flip=None)
    assert read(paper)['total'] == 0
    item, = read(paper, status='all')['items']
    assert item['status'] == 'idle' and '翻转' in item['reason']
    assert read(paper)['breakdown'] == {}
    assert read(paper, minute=datetime.fromtimestamp(NOW/SECOND, BEIJING).strftime('%H:%M'))['total'] == 1
    for bad in (dict(status='other'), dict(group='incorrect'), dict(minute='24:00'), dict(page=0)):
        with pytest.raises(ValueError):
            read(paper, **bad)


def test_missing_ticks_are_visible_even_if_later_checks_have_no_signal(paper):
    tick(paper, flip=None)
    item, = read(paper)['items']
    assert item['status'] == 'anomaly' and item['reason'] == '数据断档'
    assert 'strategy' in item['checks']


def test_restart_pending_rejection_keeps_original_decision_and_one_attempt(paper, tmp_path):
    engine, trace = paper
    tick(paper)
    engine.close()
    trace.close()
    restarted = make_engine(tmp_path/'accounts')
    diagnostics = PaperExecutionDiagnostics(tmp_path/'diagnostics')
    diagnostics.attach(restarted, 'retry')
    try:
        tick((restarted, diagnostics), NOW+300_000, size='.01')
        item, = read((restarted, diagnostics))['items']
        assert item['status'] == 'no_fill'
        attempt, = item['attempts']
        assert attempt['decisionUs'] == NOW and attempt['ask'] == '0.4'
        assert attempt['depthAtCapShares'] == '0.01'
    finally:
        restarted.close()
        diagnostics.close()



def test_continuity_report_separates_adjacent_fills_from_ladder_carry_and_missing_evidence():
    start = 1_800_000_000 * SECOND
    rows = [
        dict(startUs=start, attempts=[dict(status='filled')], step=0),
        dict(startUs=start + 300 * SECOND,
             stages=dict(directions={'UP': 0, 'DOWN': 0}, directionBlocks={'等待ATR距离阈值': 12}),
             attempts=[]),
        dict(startUs=start + 600 * SECOND,
             stages=dict(directions={'UP': 4, 'DOWN': 0}, firstProbe={}, probeBlocks={'盘口来源超过2秒': 4}),
             attempts=[]),
        dict(startUs=start + 900 * SECOND,
             attempts=[dict(status='no_fill', reason='执行时盘口缺失或超过2秒')], step=1),
        # One unindexed 5-minute market exists between this fill and the first.
        dict(startUs=start + 1_500 * SECOND, attempts=[dict(status='filled')], step=1),
    ]
    report = _continuity(rows)
    assert report['filledMarkets'] == 2
    assert report['adjacentFillPairs'] == 0
    assert report['gappedFillPairs'] == 1
    assert report['longestConsecutiveRun'] == 1
    assert report['skippedMarkets'] == 4
    assert report['knownSkippedMarkets'] == 3
    assert report['missingEvidenceMarkets'] == 1
    assert report['causes']['book'] == 2
    assert report['causes']['strategy'] == 1
    assert report['evidence']['missing'] == 1
    assert report['carriedLevelAfterGap'] == 1
    assert rows[-1]['fillContinuity'].startswith('跨4场后成交')


def test_v036_candidate_evidence_is_bounded_and_survives_telemetry_roundtrip(tmp_path):
    engine = make_engine(tmp_path / 'accounts')
    diagnostics = PaperExecutionDiagnostics(tmp_path / 'diagnostics')
    diagnostics.attach(engine, 'retry')
    try:
        tick((engine, diagnostics))
        engine.entry_trace.save()
        assert diagnostics.observer.flush()
        from arb_research.execution_telemetry.storage import query
        item = query(diagnostics.path, source='retry', account=account(engine)['id'])['items'][0]
        context = item['comparisonContext']
        assert context['policyVersion'] == 2
        assert context['evidence']['mode'] == 'candidate_window'
        assert context['evidence']['windowBeforeUs'] == 3_000_000
        assert context['evidence']['windowAfterUs'] == 3_000_001
        assert context['evidence']['networkRequestsAdded'] is False
        assert item['decisionTrace']['mode'] == 'paper'
        assert item['bookSummary']['state'] == 'in_range'
        assert item['bookSummary']['availableShares'] == '100000'
        assert item['wouldSend'] is True
        assert 'afterWindow' in item['comparisonContext']['evidence']['missing']
        assert item['decisionTrace']['window']['after'] == []
        assert 'asks' not in item['bookSummary'] and 'bids' not in item['bookSummary']
    finally:
        engine.close()
        diagnostics.close()


def test_v036_candidate_evidence_extends_after_window_without_new_orders(tmp_path):
    engine = make_engine(tmp_path / 'accounts')
    diagnostics = PaperExecutionDiagnostics(tmp_path / 'diagnostics')
    diagnostics.attach(engine, 'retry')
    try:
        tick((engine, diagnostics), NOW)
        # A later tick supplies only a bounded diagnostic frame. It must not
        # create another attempt or alter the original decision timestamp.
        tick((engine, diagnostics), NOW + SECOND)
        engine.entry_trace.save()
        assert diagnostics.observer.flush()
        from arb_research.execution_telemetry.storage import query
        item = query(diagnostics.path, source='retry', account=account(engine)['id'])['items'][0]
        # query_entries exposes the latest summary; inspect the immutable
        # decision-keyed detail to ensure the original candidate was extended.
        detail = engine.entry_trace.rows[account(engine)['id']]['details']['signal']
        after = detail['decisionTrace']['window']['after']
        assert after and all(NOW < frame['atUs'] <= NOW + 3 * SECOND for frame in after)
        assert 'afterWindow' not in detail['comparisonContext']['evidence']['missing']
        assert 'afterWindow' in detail['comparisonContext']['evidence']['present']
        assert detail['decisionTrace']['atUs'] == NOW
        assert item.get('attempts', []) == []
    finally:
        engine.close()
        diagnostics.close()
