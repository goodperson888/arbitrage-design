"""Execution diagnostics must describe evidence without influencing money."""
from copy import deepcopy
from decimal import Decimal as D
import json
import sqlite3

import pytest

from arb_research.execution_telemetry import ExecutionTelemetry
from arb_research.execution_telemetry import storage
from arb_research.execution_telemetry.contract import compact_book, markout

NOW = 1_800_000_122_000_000


def evidence(**changes):
    return dict(dict(kind='filled', source='inventory', mode='paper', accountId='a',
        strategyId='test', definitionHash='hash', marketId='m', side='UP',
        firstUs=NOW, decisionUs=NOW, atUs=NOW, endUs=NOW+100_000_000,
        referenceAsk='.40', referenceMid='.39', budget='1', quantity='2.5',
        cost='1.02', fee='.02', vwap='.40', anchorUs=NOW,
        timeBasis='simulated_fill', clockSynced=True), **changes)


def book(at=NOW, **changes):
    return dict(dict(asks=[['.41', '100']], bids=[['.39', '1'], ['.38', '99']],
                     sourceUs=at, receivedUs=at), **changes)


def test_retries_one_opportunity_multiple_attempts_idempotent_and_net_fee(tmp_path):
    path = tmp_path/'diagnostics.sqlite3'
    db = storage.connect(path)
    storage.record(db, evidence(kind='no_fill', quantity=None, cost=None, anchorUs=None))
    storage.record(db, evidence(kind='unknown', decisionUs=NOW+1))
    filled = evidence(decisionUs=NOW+2)
    storage.record(db, filled)
    storage.record(db, filled)
    # A late lower-ranked message cannot erase confirmed quantity/cost.
    storage.record(db, evidence(kind='no_fill', decisionUs=NOW+2, quantity='0', cost='0', atUs=NOW+3))
    storage.settle(db, 'm', 'UP', NOW+101_000_000)
    storage.settle(db, 'm', 'UP', NOW+101_000_000)
    db.commit()
    db.close()
    data = storage.query(path, source='inventory', account='a')
    c = data['groups'][0]['counts']
    assert data['total'] == 3 and c['opportunities'] == 1
    assert c['submittedOpportunities'] == c['noFillOpportunities'] == c['filledOpportunities'] == 1
    assert D(c['netPnl']) == D('1.48') and D(c['unitPnl']) == D('.592')
    assert c['filledSettled'] == c['filledWins'] == 1 and c['unfilledSettled'] == 0
    assert next(i for i in data['items'] if i['decisionUs'] == NOW+2)['quantity'] == '2.5'


def test_unknown_unfilled_signal_is_not_a_zero_fill_or_profit(tmp_path):
    path = tmp_path/'diagnostics.sqlite3'
    db = storage.connect(path)
    storage.settle(db, 'm', 'DOWN', NOW+1)  # Label may arrive before its event.
    storage.record(db, evidence(kind='unknown', quantity=None, cost=None))
    db.commit()
    db.close()
    result = storage.query(path, account='a')
    c = result['groups'][0]['counts']
    assert c['noFillOpportunities'] == c['filledOpportunities'] == 0
    assert c['unfilledSettled'] == 1 and c['unitPnlSamples'] == 0
    assert result['items'][0]['outcome']['unitPnl'] is None


def test_markout_midpoint_baseline_and_entire_position_exit_depth():
    at = NOW+1_000_000
    result = markout(evidence(), compact_book(book(at), at), at, 1)
    assert result['status'] == 'observed'
    assert D(result['midChange']) == D('.01')  # .40 midpoint minus .39 baseline.
    assert D(result['midMinusVwap']) == 0
    assert D(result['exitVwap']) == D('.384')
    assert D(result['grossExitPnl']) == D('-.060')
    assert result['exitFeeIncluded'] is False
    shallow = compact_book(book(at, bids=[['.39', '1']]), at)
    result = markout(evidence(), shallow, at, 1)
    assert result['exitVwap'] is None and result['grossExitPnl'] is None
    assert result['exitDepthStatus'] == 'insufficient_recorded_depth'


@pytest.mark.parametrize('change,flag', [
    ({'sourceUs': NOW-3_000_000}, 'stale_or_future'),
    ({'sourceUs': NOW+3_000_000}, 'stale_or_future'),
    ({'bids': []}, 'two_sided_book_missing'),
    ({'bidSourceUs': NOW-3_000_000, 'bidReceivedUs': NOW}, 'bid_stale_or_missing'),
    ({'bids': [['.50', '5']]}, 'crossed_book'),
])
def test_invalid_books_never_supply_false_zero_markouts(change, flag):
    compact = compact_book(book(**change), NOW)
    assert flag in compact['flags']
    result = markout(evidence(), compact, NOW+1_000_000, 1)
    assert result['status'] == 'missing' and result['midChange'] is None


@pytest.mark.parametrize('changes,at,flag', [
    ({'clockSynced': False}, NOW+1_000_000, 'clock_unsynced_at_entry'),
    ({'endUs': NOW+500_000}, NOW+1_000_000, 'market_ended'),
    ({}, NOW+2_000_000, 'sampling_gap'),
])
def test_clock_close_and_sampling_gaps_are_explicit(changes, at, flag):
    result = markout(evidence(**changes), compact_book(book(at), at), at, 1)
    assert flag in result['flags'] and result['midChange'] is None


def test_forward_sampler_restart_dedup_and_snapshot_not_persisted(tmp_path):
    observer = ExecutionTelemetry(tmp_path)
    row = evidence()
    observer.record(dict(row, PRIVATE_KEY='never-store'))
    market = dict(marketId='m')
    feed = dict(timeSync=dict(status='synced'))
    for seconds in (1, 3):
        at = NOW+seconds*1_000_000
        observer.snapshot(market, {'UP': book(at), 'DOWN': book(at)}, feed, at)
    assert observer.flush()
    observer.close()
    again = ExecutionTelemetry(tmp_path)
    assert again.flush()
    result = again.query(account='a')
    item = result['items'][0]
    assert len(item['markouts']) == 4
    assert [p['status'] for p in item['markouts']] == ['observed', 'observed', 'missing', 'missing']
    assert 'process_restarted' in item['markouts'][-1]['flags']
    again.record(row)
    assert again.flush() and again.query(account='a')['total'] == 1
    again.close()
    raw = json.dumps(result)
    assert 'never-store' not in raw
    with sqlite3.connect(tmp_path/'diagnostics.sqlite3') as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='books'").fetchone() is None


def test_queue_overflow_and_writer_failure_are_isolated_and_visible(tmp_path, monkeypatch):
    observer = ExecutionTelemetry(tmp_path/'bounded', capacity=1, start=False)
    assert observer.record(evidence())
    assert not observer.record(evidence(atUs=NOW+1))
    assert observer.status()['dropped'] == 1 and not observer.status()['complete']
    observer.close()
    broken = ExecutionTelemetry(tmp_path/'broken', start=False)
    monkeypatch.setattr(storage, 'record', lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError('disk test')))
    broken.record(evidence())
    broken.closed = True
    broken._run()
    assert broken.status()['status'] == 'error'
    health = json.loads((tmp_path/'broken/health.json').read_text())
    assert health['errors'] == 1 and health['complete'] is False
    assert not broken.record(evidence())


def test_nonfinite_input_and_clock_generation_changes_remain_incomplete(tmp_path):
    observer = ExecutionTelemetry(tmp_path)
    assert not observer.record(evidence(vwap=float('nan')))
    observer.record(evidence(clockGeneration=1))
    at = NOW+1_000_000
    observer.snapshot(dict(marketId='m'), {'UP': book(at), 'DOWN': book(at)},
                      dict(timeSync=dict(status='synced', generation=2)), at)
    assert observer.flush()
    result = observer.query(account='a')
    assert not result['runtimeHealth']['complete']
    assert 'clock_generation_changed' in result['items'][0]['markouts'][0]['flags']
    observer.close()


def test_pending_book_memory_is_bounded_even_when_writer_is_stalled(tmp_path):
    observer = ExecutionTelemetry(tmp_path, start=False)
    for i in range(80):
        at = NOW+i*250_000
        observer.snapshot(dict(marketId='m'), {'UP': book(at), 'DOWN': book(at)},
                          dict(timeSync=dict(status='synced')), at)
    assert observer.messages.qsize() == 64
    assert observer.status()['dropped'] == 16
    observer.close()


def test_diagnostic_constructor_failure_cannot_pause_inventory(tmp_path, monkeypatch):
    from arb_research.live import execution_diagnostics
    from arb_research.live.strategy_monitor import ResearchPaperMonitor, LiveMonitorConfig
    def fail(_):
        raise OSError('synthetic diagnostic failure')
    monkeypatch.setattr(execution_diagnostics, 'PaperExecutionDiagnostics', fail)
    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path, candidates_enabled=True))
    try:
        assert monitor.execution_diagnostics_error
        assert monitor.inventory_error is None and monitor.inventory_engine is not None
        assert monitor.paper_batches is not None
    finally:
        monitor.close()


def test_attached_paper_diagnostics_do_not_change_accounts_or_original_events(tmp_path):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('venue_fixture', Path(__file__).with_name('test_venue_paper.py'))
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    engine_at, market, inputs, at = fixture.engine_at, fixture.market, fixture.inputs, fixture.NOW
    from arb_research.live.execution_diagnostics import PaperExecutionDiagnostics
    plain, observed = engine_at(tmp_path/'plain'), engine_at(tmp_path/'observed')
    diagnostics = PaperExecutionDiagnostics(tmp_path/'diagnostics')
    diagnostics.attach(observed, 'test')
    try:
        for moment in (at, at+300_000):
            books, feed, data = inputs(moment)
            for value in books.values():
                value['bids'] = [['.39', '10000']]
            diagnostics.context([observed], market(), books, feed, moment)
            diagnostics.snapshot(market(), books, feed, {}, moment)
            for engine in (plain, observed):
                engine.tick(market(), deepcopy(books), deepcopy(feed), deepcopy(data), {}, moment)
        assert plain.accounts == observed.accounts
        assert diagnostics.observer.flush()
        result = diagnostics.observer.query(source='test', account=next(iter(observed.accounts)))
        assert result['total'] == 1 and result['items'][0]['status'] == 'filled'
    finally:
        plain.close()
        observed.close()
        diagnostics.close()
