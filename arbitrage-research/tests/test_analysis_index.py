"""Disposable incremental indexes: atomic commits, lazy trades and exact queries."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
import urllib.request

import pytest

from arb_research.live.analysis_index import AnalysisIndex, AnalysisViews
from arb_research.live.combinations import CombinationIndex, CombinationObserver
from arb_research.live.dashboard import DashboardServer
from arb_research.live.paper_analytics import PaperAnalyticsObserver, PaperLedgerIndex
from tests.test_live_combinations import DEFINITIONS, fill, settle
from tests.test_paper_analytics import ledger, write_rows


def test_selected_account_uses_committed_history_and_lazy_v2_upgrade(tmp_path):
    rows = ledger([-1, 3, -1, -2, 4], gaps=(1,))
    key = rows[0]['accountId']
    journal = tmp_path / 'accounts.ndjson'
    write_rows(journal, rows[:5])
    reader = PaperAnalyticsObserver(journal, 'inventory')
    reader.refresh()
    size = reader.offset
    with reader.checkpoint.connection() as db, db:
        db.execute('DELETE FROM trade_order')  # Existing v2 without sort keys.
    reader.isolated = True
    with journal.open('a') as out:
        out.writelines(json.dumps(row) + '\n' for row in rows[5:])
    reader.status = 'replaying'
    first = reader.query(key, trade_page_size=1)
    assert first['meta']['sourceBytes'] == size and not first['meta']['complete']
    assert first['meta']['metricScope'] == 'indexed_prefix'
    assert first['metrics']['pendingTrades'] == 1 and first['metrics']['pnl'] == -1
    assert first['trades'][0]['marketId'] == 'm1'
    reader.refresh()
    actual = reader.query(key, trade_page=2, trade_page_size=2)
    assert actual.pop('meta')['complete']
    assert reader.execution_query(key, trade_page=2, trade_page_size=2)['trades'] == actual['trades']
    reader.isolated = False
    expected = reader.query(key, trade_page=2, trade_page_size=2)
    expected.pop('meta')
    assert actual == expected


def test_isolated_account_worker_resumes_and_exits_without_combination_worker(tmp_path):
    path = tmp_path / 'accounts.ndjson'
    rows = ledger([-1, 2, -1, -2, 5])
    write_rows(path, rows)
    before = path.read_bytes()
    url = 'paper-analytics?source=inventory&accountId=' + rows[0]['accountId'] + '&async=1'
    config = dict(source='demo', definitions=DEFINITIONS, journal=path, fingerprint='fixture')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def request(endpoint, body=None):
        req = urllib.request.Request(f'http://127.0.0.1:{server.port}/api/' + endpoint,
            data=json.dumps(body).encode() if body else None, headers={'Content-Type': 'application/json'})
        with opener.open(req, timeout=5) as response:
            return json.load(response)
    def ready(endpoint):
        for _ in range(100):
            result = request(endpoint)
            if result['meta'].get('complete'):
                return result
            time.sleep(.04)
        pytest.fail(str(result['meta']))
    for restart in (False, True):
        server = DashboardServer(lambda: {}, port=0, paper_journals={'inventory': path},
            combination_sources=[config], isolate_analysis=True)
        try:
            server.start()
            assert 'combinations' not in request('analysis-status')
            data = ready(url)
            assert data['metrics']['pnl'] == 3
            assert (data['meta']['resumeMode'] == 'indexed') == restart
            assert not hasattr(server, 'combination_process')
            assert server.partners.thread is None
            status = request('analysis-status')
            assert status['accounts']['inventory']['pid'] == server.account_process.process.pid
            assert status['accounts']['inventory']['backlogBytes'] == 0
        finally:
            server.stop()
        assert path.read_bytes() == before
        assert server.account_process.process.returncode == 0


def test_no_fill_does_not_invalidate_unaffected_pairs():
    index = CombinationIndex(DEFINITIONS)
    order = fill('A', 'm1')
    index.consume(order)
    closed = settle(order)
    index.consume(closed)
    index.rows()
    versions = dict(index.account_versions)
    index.consume(dict(closed, type='NO_FILL', atUs=40, marketId='m2'))
    assert not index.changed_rows and dict(index.account_versions) == versions
    index.consume(dict(closed, type='NO_FILL', atUs=41, account=dict(closed['account'], stopped=True)))
    assert len(index.changed_rows) == 2


@pytest.mark.parametrize('release', [4_000_000, 3_000_000, 14_000_000])
def test_incremental_snapshot_retains_old_curve_and_matches_exact_grouping(tmp_path, release):
    path = tmp_path / 'fixture.ndjson'
    rows = ledger([-1, 3])
    key = rows[0]['accountId']
    rows[-1]['atUs'] = release
    write_rows(path, rows[:3])
    reader = PaperAnalyticsObserver(path, 'inventory')
    reader.isolated = True
    reader.refresh()
    old = reader.query(key)
    with path.open('a') as out:
        out.writelines(json.dumps(row) + '\n' for row in rows[3:])
    reader.refresh()
    current = reader.query(key)
    reader.isolated = False
    expected = reader.query(key)
    for field in ('curve', 'metrics', 'lossRuns', 'lossRunSummary', 'trades'):
        assert current[field] == expected[field]
    assert old['curve'][-1]['pnl'] == -1


def test_stale_throughput_does_not_generate_eta(tmp_path, monkeypatch):
    from arb_research.live import analysis_index
    path = tmp_path / 'fixture.ndjson'
    path.write_bytes(b'1' * 2000)
    index = AnalysisIndex(path, 'paper', {})
    clock = [1000]
    monkeypatch.setattr(analysis_index.time, 'monotonic', lambda: clock[0])
    index.note('reading', 0, 0)
    clock[0] += 10
    index.note('reading', 1000, 2)
    assert index.status()['remainingSeconds'] == 10
    clock[0] += 31
    assert index.status()['remainingSeconds'] is None
    clock[0] += 1000
    index.note('reading', 1000, 2)
    clock[0] += 2
    index.note('reading', 1500, 3)
    assert index.status()['remainingSeconds'] == 2


def store_fixture(tmp_path):
    journal = tmp_path / "accounts.ndjson"
    journal.write_bytes(b'{"original":1}\n')
    store = AnalysisIndex(journal, "paper", {"version": 1})
    state = dict(accounts={"A": {"cash": Decimal("123.4567890123456789")}, "B": {"cash": Decimal(2)}},
        versions=Counter(A=1, B=1), active_round={"A": {"step": 1}}, events=2)
    view = SimpleNamespace()
    store.prepare()
    store.attach(view)
    view.trades["A"]["m1"] = {"marker": "trade-on-disk", "amount": Decimal(".1")}
    assert store.save(journal.stat().st_size, state)
    return store, state, view


def test_cursor_state_trades_commit_atomically_and_retry_keeps_pending_delta(tmp_path):
    store, state, view = store_fixture(tmp_path)
    before = store.journal.read_bytes()
    old_offset = len(before)
    with store.journal.open("ab") as out:
        out.write(b'{"original":2}\n')
    state["accounts"]["A"]["cash"] = Decimal(99)
    state["versions"]["A"] += 1
    state["active_round"].clear()
    state["events"] += 1
    view.trades["A"]["m2"] = {"amount": Decimal(".2")}
    with store.connection() as db, db:
        db.execute("CREATE TRIGGER reject_commit BEFORE INSERT ON metadata BEGIN SELECT RAISE(ABORT,'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        store.save(store.journal.stat().st_size, state, accounts={"A"})
    restored = AnalysisIndex(store.journal, "paper", {"version": 1})
    offset, previous = restored.load()
    assert offset == old_offset
    assert previous["accounts"]["A"]["cash"] == Decimal("123.4567890123456789")
    assert previous["active_round"]["A"]["step"] == 1
    disk = SimpleNamespace()
    restored.attach(disk)
    assert "m2" not in disk.trades["A"]
    assert len(store.pending) == 1
    with store.connection() as db, db:
        db.execute("DROP TRIGGER reject_commit")
    store.save(store.journal.stat().st_size, state, accounts={"A"})
    offset, current = AnalysisIndex(store.journal, "paper", {"version": 1}).load()
    assert offset == store.journal.stat().st_size and not current["active_round"]
    assert current["accounts"]["B"] == previous["accounts"]["B"]
    assert current["accounts"]["A"]["cash"] == 99 and not store.pending
    assert store.journal.read_bytes() == before + b'{"original":2}\n'


@pytest.mark.parametrize("damage", ["database", "header", "state", "model", "truncate", "replace", "edit"])
def test_invalid_derived_index_rebuilds_without_modifying_journal(tmp_path, damage):
    store, _, _ = store_fixture(tmp_path)
    model = {"version": 1}
    if damage == "database":
        store.path.write_bytes(b"not a SQLite database")
    elif damage in {"header", "state"}:
        with store.connection() as db, db:
            db.execute("UPDATE " + ("metadata" if damage == "header" else "state") + " SET digest='damaged'")
    elif damage == "model":
        model = {"version": 2}
    elif damage == "truncate":
        store.journal.write_bytes(b"{}\n")
    elif damage == "replace":
        replacement = tmp_path / "replacement.ndjson"
        replacement.write_bytes(store.journal.read_bytes())
        replacement.replace(store.journal)
    else:
        store.journal.write_bytes(b'{"original":9}\n')
    source = store.journal.read_bytes()
    restored = AnalysisIndex(store.journal, "paper", model)
    assert restored.load() is None
    assert restored.error and restored.mode == "full"
    assert store.journal.read_bytes() == source
    with restored.connection() as db:
        assert db.execute("SELECT count(*) FROM trades").fetchone()[0] == 0
    if damage in {"database", "header"}:
        assert list(tmp_path.glob("*.invalid-*"))


def test_restoring_state_does_not_read_or_deserialize_trade_history(tmp_path, monkeypatch):
    store, state, _ = store_fixture(tmp_path)
    import arb_research.live.analysis_index as module
    original = module.checked
    def small_only(body, digest):
        assert "trade-on-disk" not in body, "startup must not unpack trade history"
        return original(body, digest)
    with monkeypatch.context() as scoped:
        scoped.setattr(module, "checked", small_only)
        restored = AnalysisIndex(store.journal, "paper", {"version": 1})
        _, loaded = restored.load()
    assert loaded["accounts"] == state["accounts"] and loaded["trades"] == {}
    view = SimpleNamespace()
    restored.attach(view)
    assert view.trades["A"]["m1"]["amount"] == Decimal(".1")
    assert dict(view.trades["B"].items()) == {}


def test_append_only_writes_touched_accounts_and_new_trades(tmp_path):
    store, state, view = store_fixture(tmp_path)
    with store.connection() as db:
        db.executescript("""
            CREATE TABLE writes(section TEXT, key TEXT);
            CREATE TRIGGER state_writes AFTER INSERT ON state BEGIN INSERT INTO writes VALUES(new.section,new.key); END;
            CREATE TRIGGER trade_writes AFTER INSERT ON trades BEGIN INSERT INTO writes VALUES('trades',new.market); END;
        """)
    with store.journal.open("ab") as out:
        out.write(b'{"original":2}\n')
    state["versions"]["A"] += 1
    view.trades["A"]["m2"] = {"amount": Decimal(2)}
    store.save(store.journal.stat().st_size, state, accounts={"A"})
    with store.connection() as db:
        writes = db.execute("SELECT section,key FROM writes").fetchall()
    assert ("trades", "m2") in writes and ("trades", "m1") not in writes
    assert not any(key == '"B"' for _, key in writes)


@pytest.mark.parametrize("sort", ["pnl", "maxDrawdown", "offsetRate", "maxLossStreak", "balance", "observationDays", "roiPct"])
@pytest.mark.parametrize("options", [dict(mode="all"), dict(mode="reverse"), dict(mode="exclusive"),
    dict(mode="all", rule="A", peer="B"), dict(mode="all", search="策略a"),
    dict(mode="all", favorites={"A~B", "A~C"}), dict(mode="all", favorites=set()),
    dict(mode="all", filters=[dict(field="drawdownU", op="<=", value=5), dict(field="roiPct", op=">=", value=-1)]),
    dict(mode="all", filters=[dict(field="offsetRate", op="!=", value=0)]),
    dict(mode="all", filters=[dict(field="observationDays", op=">=", value=0)])])
def test_sql_filter_sort_pagination_matches_complete_memory_model(tmp_path, sort, options):
    a, b = fill("A", "m", side="UP"), fill("B", "m", side="DOWN", cost="2", quantity="4")
    rows = [a, b, settle(a), settle(b)]
    journal = tmp_path / "combinations.ndjson"
    write_rows(journal, rows)
    observer = CombinationObserver(journal, DEFINITIONS)
    observer.refresh()
    assert observer.status == "ready", observer.error
    query = dict(sort=sort, page=2, page_size=1, **options)
    actual = observer.query(**query)
    header = observer.checkpoint.header
    try:
        observer.checkpoint.header = None
        expected = observer.query(**query)
    finally:
        observer.checkpoint.header = header
    actual.pop("meta")
    expected.pop("meta")
    assert actual == expected


def test_cached_lists_are_queryable_before_background_restore(tmp_path, monkeypatch):
    journal = tmp_path / "accounts.ndjson"
    a = fill("A", "m")
    write_rows(journal, [a, settle(a)])
    first = CombinationObserver(journal, DEFINITIONS)
    first.refresh()
    expected = first.query(mode="all")["rows"]
    restarted = CombinationObserver(journal, DEFINITIONS)
    assert not restarted.checkpoint.attempted
    monkeypatch.setattr(CombinationIndex, "consume", lambda *_: pytest.fail("HTTP list must not replay history"))
    assert restarted.query(mode="all")["rows"] == expected
    assert restarted.query(pair="A~B", defer=True)["detailPending"]


def test_unrelated_strategy_append_preserves_pair_detail_cache(tmp_path, monkeypatch):
    journal = tmp_path / "accounts.ndjson"
    a = fill("A", "m")
    write_rows(journal, [a, settle(a)])
    observer = CombinationObserver(journal, DEFINITIONS)
    observer.refresh()
    result = observer.query(pair="A~B")
    monkeypatch.setattr(CombinationIndex, "detail", lambda *_args, **_kw: pytest.fail("unrelated C must not rebuild A/B"))
    with journal.open("a") as out:
        out.write(json.dumps(fill("C", "other", at=40)) + "\n")
    observer.refresh()
    assert observer.query(pair="A~B")["detail"]["pnl"] == result["detail"]["pnl"]


def test_deferred_account_calculation_does_not_hold_replay_or_progress_lock(tmp_path, monkeypatch):
    journal = tmp_path / "accounts.ndjson"
    rows = ledger([-1, 3])
    write_rows(journal, rows)
    observer = PaperAnalyticsObserver(journal, "inventory")
    observer.refresh()
    entered, release = threading.Event(), threading.Event()
    calculate = PaperLedgerIndex.derived
    def paused(index, key):
        entered.set()
        assert release.wait(3)
        return calculate(index, key)
    monkeypatch.setattr(PaperLedgerIndex, "derived", paused)
    account = rows[0]["accountId"]
    try:
        assert observer.query(account, defer=True)["meta"]["detailPending"]
        assert entered.wait(1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pool.submit(observer.refresh).result(timeout=1)
            assert pool.submit(observer.progress).result(timeout=1)["readBytes"] == journal.stat().st_size
    finally:
        release.set()
        observer.views.worker.shutdown(wait=True)
    result = observer.query(account, defer=True)
    assert result["metrics"]["pnl"] == 2 and result["meta"]["complete"]


def test_detail_queue_is_bounded_and_duplicate_requests_share_work():
    views = AnalysisViews()
    entered, release = threading.Event(), threading.Event()
    def paused():
        entered.set()
        assert release.wait(3)
        return 42
    try:
        assert views.get("same", paused) == (False, None)
        assert entered.wait(1)
        assert views.get("same", lambda: pytest.fail("duplicate work")) == (False, None)
        for key in range(50):
            views.get(key, lambda: 1)
        assert len(views.views) <= 16
    finally:
        release.set()
        views.worker.shutdown(wait=True)


def test_new_detail_version_replaces_obsolete_queued_versions():
    views = AnalysisViews()
    entered, release = threading.Event(), threading.Event()
    calls = []
    def paused():
        entered.set()
        assert release.wait(3)
        return 0
    try:
        views.get(0, paused, resource="A")
        assert entered.wait(1)
        for version in range(1, 50):
            views.get(version, lambda version=version: calls.append(version), resource="A")
        assert len(views.views) == len(views.resources) == 2
    finally:
        release.set()
        views.worker.shutdown(wait=True)
    assert calls == [49]


def test_http_progress_does_not_wait_for_any_history_lock(tmp_path):
    journal = tmp_path / "absent.ndjson"
    server = DashboardServer(lambda: {}, port=0, inventory_journal=journal)
    server.start()
    try:
        with server.partners.lock, server.paper_analytics["inventory"].lock, server.paper_quality.lock:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{server.port}/api/analysis-status", timeout=1) as response:
                progress = json.load(response)
        assert "combinations" not in progress
        assert progress["accounts"]["inventory"]["indexFormat"] == "sqlite-v2"
        assert progress["quality"]["status"] == "waiting"
    finally:
        server.stop()


def test_frozen_account_response_keeps_its_cursor_and_finances_together(tmp_path, monkeypatch):
    journal = tmp_path / "accounts.ndjson"
    rows = ledger([-1, 3])
    write_rows(journal, rows)
    observer = PaperAnalyticsObserver(journal, "inventory")
    observer.refresh()
    old_size, old_events = observer.offset, observer.index.events
    entered, release = threading.Event(), threading.Event()
    calculate = PaperLedgerIndex.derived
    def paused(index, key):
        entered.set()
        assert release.wait(3)
        return calculate(index, key)
    account = rows[0]["accountId"]
    with monkeypatch.context() as scoped, ThreadPoolExecutor(max_workers=1) as pool:
        scoped.setattr(PaperLedgerIndex, "derived", paused)
        pending = pool.submit(observer.query, account)
        try:
            assert entered.wait(1)
            with journal.open("a") as out:
                out.write("".join(json.dumps(row) + "\n" for row in ledger([-1, 3, -1])[len(rows):]))
            observer.refresh()
        finally:
            release.set()
        frozen = pending.result(timeout=1)
    assert frozen["meta"]["sourceBytes"] == old_size and frozen["meta"]["events"] == old_events
    assert frozen["metrics"]["pnl"] == 2
    current = observer.query(account)
    assert current["metrics"]["pnl"] == 1 and current["meta"]["sourceBytes"] > old_size


@pytest.mark.parametrize('graceful', [False, True])
def test_batched_replay_resumes_from_last_atomic_commit(tmp_path, monkeypatch, graceful):
    from arb_research.live import paper_analytics as module
    rows = ledger([-1, 3, -1, 4], gaps=(1,))
    path = tmp_path / 'accounts.ndjson'
    write_rows(path, rows)
    before = path.read_bytes()
    positions = [sum(map(len, before.splitlines(keepends=True)[:i])) for i in range(1, 5)]
    first = PaperAnalyticsObserver(path, 'inventory')
    with monkeypatch.context() as scoped:
        scoped.setattr(module, 'HISTORY_SLICE_SECONDS', 0)
        scoped.setattr(module, 'CHECKPOINT_BYTES', positions[1])
        scoped.setattr(module, 'CHECKPOINT_SECONDS', 1000)
        first.refresh()
        assert not first.checkpoint.header
        first.refresh()
        first.refresh()
        assert first.offset == positions[2] and first.progress()['committedBytes'] == positions[1]
        if graceful:
            first.stop()
    resumed = PaperAnalyticsObserver(path, 'inventory')
    seen = []
    consume = PaperLedgerIndex.consume
    def trace(index, row):
        seen.append(row)
        consume(index, row)
    monkeypatch.setattr(PaperLedgerIndex, 'consume', trace)
    resumed.refresh()
    assert resumed.checkpoint.mode == 'indexed'
    assert seen == rows[3 if graceful else 2:]
    assert resumed.query(rows[0]['accountId'])['metrics']['pnl'] == 5
    assert resumed.progress()['committedBytes'] == len(before)
    assert path.read_bytes() == before


def test_uncommitted_market_survives_hot_cache_eviction_and_commit(tmp_path):
    store, state, view = store_fixture(tmp_path)
    view.trades['A']['m1'] = {'amount': Decimal('7.5')}
    for i in range(70):
        assert view.trades['B'].get(f'other-{i}') is None
    assert 'm1' not in store.hot
    assert view.trades['B'].get('m1') is None
    assert view.trades['A']['m1']['amount'] == Decimal('7.5')
    store.save(store.journal.stat().st_size, state)
    assert view.trades['A']['m1']['amount'] == Decimal('7.5')


def test_preview_is_shared_bounded_and_excludes_partial_or_foreign_events(tmp_path, monkeypatch):
    from arb_research.live import paper_analytics as module
    path = tmp_path / 'accounts.ndjson'
    rows = ledger([-1, 2, 1, 4])
    rows.insert(-1, dict(rows[-1], accountId='B', pnl='123'))
    write_rows(path, rows)
    with path.open('ab') as stream:
        stream.write(b'{"type":"FILLED",')
    observer = PaperAnalyticsObserver(path, 'inventory')
    key = rows[0]['accountId']
    monkeypatch.setattr(module, 'perf_counter', lambda: 10)
    monkeypatch.setattr(module, 'PREVIEW_BYTES', path.stat().st_size - 10)
    pending = observer.query(key, defer=True)
    assert pending['meta']['accountPending'] and not pending['curve']
    observer.views.worker.shutdown(wait=True)
    preview = observer.query(key, defer=True)
    assert len(preview['recentEvents']) == 5 and not preview['trades']
    assert preview['recentEvents'][0]['pnl'] == '4'
    assert not any(e['pnl'] == '123' or 'account' in e for e in preview['recentEvents'])
    assert observer.query('B', defer=True)['recentEvents'][0]['pnl'] == '123'
    assert observer.offset == 0 and not observer.checkpoint.path.exists()


def test_staggered_warmup_slows_down_when_live_loop_is_behind(tmp_path):
    reader = PaperAnalyticsObserver(tmp_path / 'absent.ndjson', 'inventory')
    called = threading.Event()
    reader.refresh = called.set
    reader.start(lazy=True, warm_after=0, health_provider=lambda: {'runtime': {'eventLoopLagMs': 200}})
    try:
        assert called.wait(2) and reader.progress()['throttled']
    finally:
        reader.stop()


def test_slow_pipe_keeps_last_measured_progress_without_inventing_zero_or_failure(tmp_path, monkeypatch):
    from arb_research.live.analysis_process import AnalysisProcess
    worker = AnalysisProcess()
    journal = tmp_path / 'accounts.ndjson'
    journal.write_bytes(b' ' * 5000)
    worker.register('inventory', journal)
    worker.register('other', journal)
    sample = dict(phase='reading', readBytes=2000, totalBytes=5000, committedBytes=1700,
                  percent=40, bytesPerSecond=100, remainingSeconds=30, pid=42)
    entered, release = threading.Event(), threading.Event()

    def exchange(req):
        if req['op'] == 'query':
            entered.set()
            assert release.wait(5)
            return {'meta': {'progress': dict(sample, readBytes=3000)}, 'metrics': {'pnl': 42}}
        return {'inventory': sample}

    monkeypatch.setattr(worker, '_exchange', exchange)
    try:
        assert worker.progress(warm=True)['inventory'] == sample
        with ThreadPoolExecutor(max_workers=1) as clients:
            query = clients.submit(worker.call, 'query', 'inventory')
            try:
                assert entered.wait(1)
                states = worker.progress(warm=True)
                slow = states['inventory']
                assert slow['progressDelayed'] and slow['workerOperation'] == 'query'
                assert slow['phase'] == 'reading' and not slow.get('error')
                assert (slow['readBytes'], slow['committedBytes'], slow['percent']) == (2000, 1700, 40)
                assert slow['remainingSeconds'] is None and slow['bytesPerSecond'] is None
                assert states['other']['phase'] == 'delayed' and states['other']['totalBytes'] == 5000
                assert 'readBytes' not in states['other'] and states['other']['sampleAgeSeconds'] is None
            finally:
                release.set()
            query.result(2)
        assert worker.last_progress['inventory'][1] == dict(sample, readBytes=3000)
        assert worker.progress(warm=True)['inventory'] == sample  # no sticky warning on recovery
    finally:
        worker.stop()


def test_compact_detail_keeps_finances_and_paged_orders_without_reading_diagnostic_tail(tmp_path, monkeypatch):
    from arb_research.live import analysis_index
    path = tmp_path / 'accounts.ndjson'
    rows = ledger([1, -1, 3, -1, -2, 4], gaps=(1,))
    key = rows[0]['accountId']
    for row in rows:
        if row['type'] == 'FILLED':
            row['executionEvidence'] = {'flags': ['diagnostic-marker'], 'status': 'observed_anomaly'}
    write_rows(path, rows)
    reader = PaperAnalyticsObserver(path, 'inventory')
    reader.isolated = True
    reader.refresh()
    full = reader.query(key, trade_page=2, trade_page_size=2)
    assert full['executionDiagnostics'] and full['trades'][0]['executionEvidence']
    checked = analysis_index.checked

    def no_tail(body, digest):
        assert not (body.startswith('["deque"') and 'diagnostic-marker' in body)
        return checked(body, digest)

    with monkeypatch.context() as scoped:
        scoped.setattr(analysis_index, 'checked', no_tail)
        compact = reader.query(key, trade_page=2, trade_page_size=2, compact=True)
    assert 'diagnostic-marker' not in json.dumps(compact)
    for field in ('metrics', 'curve', 'rounds', 'lossRuns', 'tradesPage', 'executionCounts'):
        assert compact[field] == full[field]
    assert compact['trades'] == [{k: v for k, v in row.items() if k != 'executionEvidence'} for row in full['trades']]
    audit = reader.execution_query(key, trade_page=2, trade_page_size=2)
    assert audit['executionDiagnostics'] == full['executionDiagnostics'] and audit['trades'] == full['trades']


def test_paper_replay_publishes_first_slice_and_skips_unchanged_large_state(tmp_path, monkeypatch):
    from arb_research.live import paper_analytics as module
    path = tmp_path / 'accounts.ndjson'
    rows = ledger([1, -1, 2])
    key = rows[0]['accountId']
    write_rows(path, rows)
    before = path.read_bytes()
    reader = PaperAnalyticsObserver(path, 'inventory')
    reader.isolated = True
    # Simulate one row per isolated slice; first partial cursor, then batch
    # subsequent rows up to a bounded delta, flush on catch-up.
    clock = iter(range(1000))
    with monkeypatch.context() as scoped:
        scoped.setattr(module, 'perf_counter', lambda: next(clock))
        scoped.setattr(module, 'CHECKPOINT_SECONDS', 1000)
        reader.refresh()
        first = reader.progress()['committedBytes']
        assert 0 < first < len(before) and reader.status == 'replaying'
        reader.refresh()
        assert reader.offset > first and reader.progress()['committedBytes'] == first
    while reader.status == 'replaying':
        reader.refresh()
    with reader.checkpoint.connection() as db:
        db.executescript('''CREATE TABLE writes(section TEXT);
            CREATE TRIGGER state_writes AFTER INSERT ON state BEGIN INSERT INTO writes VALUES(new.section); END;''')
    with path.open('a') as out:
        out.write(json.dumps(dict(rows[-1], type='ACCOUNT_STATUS')) + '\n')
    reader.refresh()
    assert reader.status == 'ready'
    with reader.checkpoint.connection() as db:
        writes = {r[0] for r in db.execute('SELECT section FROM writes')}
    assert 'accounts' in writes and not {'rounds', 'execution_diagnostics'} & writes
    restored = PaperAnalyticsObserver(path, 'inventory')
    restored.refresh()
    assert restored.checkpoint.mode == 'indexed'
    assert restored.index.rounds[key] == reader.index.rounds[key]
    assert restored.index.execution_diagnostics[key] == reader.index.execution_diagnostics[key]
    assert restored.query(key)['metrics']['pnl'] == 2


def test_deferred_replay_failure_cannot_be_mistaken_for_partial_or_slow_detail(tmp_path):
    path = tmp_path / 'accounts.ndjson'
    rows = ledger([1])
    write_rows(path, rows)
    with path.open('ab') as out:
        out.write(b'{invalid}\n')
    reader = PaperAnalyticsObserver(path, 'inventory')
    reader.isolated = True
    reader.refresh()
    data = reader.query(rows[0]['accountId'], defer=True, compact=True)
    assert data['meta']['progress']['phase'] == 'error'
    assert 'JSONDecodeError' in data['meta']['error']
    assert not data['meta']['complete'] and 'pnl' not in data['metrics']


def test_restored_bytes_do_not_count_towards_paper_read_speed(tmp_path, monkeypatch):
    from arb_research.live import analysis_index
    now = [100.0]
    monkeypatch.setattr(analysis_index.time, 'monotonic', lambda: now[0])
    path = tmp_path / 'accounts.ndjson'
    path.write_bytes(b' ' * 5000)
    store = AnalysisIndex(path, 'paper', {})
    store.note('restoring_index', 0, 0)
    now[0] += 5
    store.note('reading', 4000, 30)
    now[0] += 2
    store.note('reading', 4200, 32)
    measured = store.status()
    assert measured['bytesPerSecond'] == 100 and measured['remainingSeconds'] == 8
    assert measured['resumedBytes'] == 4000 and measured['elapsedSeconds'] == 2
