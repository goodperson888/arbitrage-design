"""Offline paper ranking, state isolation and causal diagnostics."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import gzip
import json
from runpy import run_path

import pytest

from arb_research.execution.venue_fok import OrderRejected, prepare
from arb_research.live.candidates.batches import PaperBatchManager
from arb_research.live.candidates.inventory import InventoryEngine
from arb_research.live.candidates.venue_engine import VenueInventoryEngine
from arb_research.live.execution_diagnostics import PaperExecutionDiagnostics
from arb_research.live.state_views import project_state
from .test_venue_paper import NOW, account, inputs, market, spec, tick

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / 'configs/research/paper_batches_v1.json'


def test_projections_are_lazy_isolated_and_keep_failed_sources(tmp_path):
    manager = PaperBatchManager(tmp_path/'batches', CONFIG, NOW)
    original = InventoryEngine(tmp_path/'original', NOW)
    try:
        assert not manager.errors
        def query(source):
            snapshot = dict(candidateInventory=original.public_state, paperBatches=manager.state('inventory', source))
            state = project_state(snapshot, 'inventory', source)
            return [state['candidateInventory'], *state['paperBatches']['batches']]
        for method in ('base', 'fok', 'continuous', 'resume', 'slow', 'principal-fok', 'principal-continuous', 'principal-resume'):
            compact = query(f'rank:{method}:fixed:')
            accounts = [a for b in compact for a in b.get('accounts', [])]
            assert len(accounts) == len({a['rule'] for a in accounts}) == (63 if method == 'slow' else 144)
            assert all(a['sizing'] == 'fixed' and 'byOutcome' not in a for a in accounts)
            assert not any(b.get('comparisonAccounts') for b in compact)
        detailed = query('rank:base:martin11:T070_S1,H092-01')
        assert sum(len(b.get('comparisonAccounts', [])) for b in detailed) == 13
        assert all(a['sizing'] == 'martin11' and a['rule'] in ('T070_S1', 'H092-01') and 'position' not in a
                   for b in detailed for a in b.get('comparisonAccounts', []))
        assert 'byOutcome' in next(a for a in detailed[0]['accounts'] if a['rule'] == 'T070_S1')
        assert len(original.public_state['accounts']) == 162
        key = 'v2-execution-inventory-20261213'
        manager.engines.pop(key).close()
        manager.errors[key] = 'bad manifest'
        failed = next(b for b in query('rank:fok:fixed:') if b.get('batchId') == key)
        assert failed['failure'] == 'bad manifest' and 'accounts' not in failed
        with pytest.raises(ValueError):
            query('rank:unknown:martin11:')
    finally:
        manager.close()
        original.close()


@pytest.mark.parametrize('budget, quantity', [('1', '1.90'), ('2', '3.80')])
def test_book_minimum_is_a_parameter_not_an_assumed_constant(budget, quantity):
    rules = dict(rate='.07', exponent='1', minShares='5', tickSize='.01')
    with pytest.raises(OrderRejected) as exc:
        prepare([['.31', '58.816325']], budget, '.50', rules)
    assert exc.value.code == 'minimum_shares'
    plan = prepare([['.31', '58.816325']], budget, '.50', dict(rules, minShares='1'))
    assert Decimal(plan['shares']) == Decimal(quantity)


def test_minimum_rejection_and_public_snapshots(tmp_path):
    e = VenueInventoryEngine(tmp_path, NOW, [spec()], record_observations=False)
    try:
        tick(e, minimum='5', rate='.07', price='.31')
        old = e.public_state
        assert old['executionMetadata']['limits']['UP'] == dict(tickSize='.01', minShares='5')
        assert old['accounts'][0]['rejectionCounts'] == {'minimum_shares': 1}
        a = account(e)
        assert a['fills'] == 0 and a['cash'] == '2047' and a['step'] == 0
        before = deepcopy(old)
        tick(e, NOW+1_000_000, minimum='5')
        assert e.public_state['accounts'][0]['byOutcome'] is old['accounts'][0]['byOutcome']
        a['byOutcome']['UP']['wins'] += 1
        assert e.state()['accounts'][1]['byOutcome']['UP']['wins'] == 1
        assert old == before
    finally:
        e.close()


def test_late_1313ms_and_stale_book_never_filled(tmp_path):
    e = InventoryEngine(tmp_path/'account', NOW, [spec()], record_observations=False)
    diag = PaperExecutionDiagnostics(tmp_path/'diagnostics')
    diag.attach(e, 'inventory')
    try:
        account(e)['step'] = 1
        for at, age in [(NOW, 1167500), (NOW+1313000, 2385500), (NOW+1600000, 0)]:
            books, feed, data = inputs(at, price='.31', size='58.816325')
            books['UP']['sourceUs'] = at - age
            diag.context([e], market(), books, feed, at)
            e.loop_sample = dict(intervalMs=1313, journalMs=24)
            e.tick(market(), books, feed, data, {}, at)
        a = account(e)
        assert a['noFills'] == 1 and a['fills'] == 0 and a['step'] == 1 and a['cash'] == '2047'
        row = e.entry_trace.rows[a['id']]['details'][str(NOW)]
        assert row['schedulerLatenessMs'] == 1013 and row['plannedDelayMs'] == 300
        assert row['sourceAgeMs'] == 2385.5 and row['loopSample']['journalMs'] == 24
        assert row['barEndUs'] == row['barReceivedUs'] == NOW - 2_000_000
        assert '调度' in e.last_rejections[a['id']]['reason']
    finally:
        e.close()
        diag.close()


def test_offline_one_hour_inspection_observations_and_parameters(tmp_path):
    inspect = run_path(str(ROOT/'scripts/monitor/inspect_paper_market.py'))['inspect_market']
    slug = 'btc-updown-5m-1797492300'
    assert inspect(tmp_path, slug, [81])['公开参数采样'] == []
    now = 1797492381_000000
    observations = tmp_path/'candidates/inventory-v1/observations/2026-12-17/07.part-test.ndjson.gz'
    observations.parent.mkdir(parents=True)
    books, feed, data = inputs(now, minimum='5')
    with gzip.open(observations, 'wt') as stream:
        stream.write(json.dumps(dict(atUs=now, market=dict(marketId=slug), books=books, features=data))+'\n')
    path = tmp_path/'execution_metadata/date=2026-12-17/hour=07/part-001.ndjson'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(feed['executionMetadata'], marketId=slug)))
    result = inspect(tmp_path, slug, [81])
    assert result['指定秒快照'][0]['at'] == '15:26:21.000'
    assert result['缺记录区间_开场后秒_含两端'] == [[0, 80], [82, 299]]
    assert result['公开参数采样'][0]['minShares'] == '5'


def test_monitor_samples_execution_metadata_before_original_tick_and_writes_all_ledgers(tmp_path, monkeypatch):
    import asyncio
    from arb_research.live.strategy_monitor import LiveMonitorConfig, ResearchPaperMonitor

    monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path, candidates_enabled=True,
                                                    paper_batches_path=CONFIG))
    try:
        assert not monitor.inventory_error
        observed = []
        primary, batches = monitor.inventory_engine.tick, monitor.paper_batches.tick

        def metadata(market, now):
            observed.append(('metadata', now))
            return dict(status='waiting', atUs=now)

        def original(*args):
            observed.append(('primary', args[5]))
            return primary(*args)

        def cohorts(*args, **kwargs):
            observed.append(('cohorts', args[2]['executionMetadata']['atUs']))
            batches(*args, **kwargs)
            if len(observed) >= 6:
                monitor.request_stop()

        monkeypatch.setattr(monitor.execution_metadata, 'snapshot', metadata)
        monkeypatch.setattr(monitor.inventory_engine, 'tick', original)
        monkeypatch.setattr(monitor.paper_batches, 'tick', cohorts)
        asyncio.run(asyncio.wait_for(monitor._inventory_loop(), timeout=5))
        assert not monitor.inventory_error and not monitor.paper_batches.errors
        assert [x[0] for x in observed] == ['metadata', 'primary', 'cohorts'] * 2
        for i in [0, 3]:
            assert len({stamp for _, stamp in observed[i:i+3]}) == 1
        monitor._write_latest_state()
        saved = json.loads((tmp_path/'state/latest.json').read_bytes())
        assert saved['inventoryTiming']['last']['intervalMs'] > 0
        assert saved['inventoryTiming']['last']['journalMs'] >= 0
        assert saved['paperBatches'] == monitor.paper_batches.state()
        assert len(saved['candidateInventory']['accounts']) == 162
    finally:
        monitor.close()
