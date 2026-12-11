"""Staged pages and disposable analysis caches must not alter paper accounts."""
from collections import Counter, defaultdict, deque
import asyncio
from decimal import Decimal
import json
import threading
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from arb_research.live.analysis_checkpoint import AnalysisCheckpoint, restore_fields
from arb_research.live.combinations import CombinationObserver
from arb_research.live.dashboard import DashboardServer
from arb_research.live.paper_analytics import PaperAnalyticsObserver
from arb_research.live.paper_quality import PaperQualityObserver
from arb_research.live.runtime_health import RuntimeHealth, memory_usage
from arb_research.live.startup import StartupDashboard
from arb_research.live.state_views import project_state


def get(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=3) as response:
        return response.read()


def test_analysis_checkpoint_retains_decimal_tuple_counter_and_default_factories(tmp_path):
    journal = tmp_path / "accounts.ndjson"
    journal.write_bytes(b'{"original":1}\n')
    state = dict(amount=Decimal(".123456789123456789"),
                 rows=defaultdict(list, {("A", "fixed"): [Decimal("2.5")]}),
                 counts=Counter(a=2), recent=deque([1, 2], maxlen=4), seen={"A"})
    cache = AnalysisCheckpoint(journal, "fixture", {"version": 1})
    assert cache.save(journal.stat().st_size, state, force=True)
    offset, loaded = cache.load()
    assert not cache.due(ready=True)
    target = SimpleNamespace(amount=Decimal(0), rows=defaultdict(list), counts=Counter(),
                             recent=deque(maxlen=4), seen=set())
    restore_fields(target, loaded, tuple(state))
    assert vars(target) == state and offset == journal.stat().st_size
    target.rows["new"].append(3)
    assert target.rows["new"] == [3]
    assert target.recent.maxlen == 4
    with journal.open("ab") as handle:
        handle.write(b'{"original":2}\n')
    assert cache.load()[0] == offset


@pytest.mark.parametrize("change", ["corrupt", "model", "truncate", "replace", "edit"])
def test_invalid_analysis_checkpoint_falls_back_without_writing_source(tmp_path, change):
    journal = tmp_path / "accounts.ndjson"
    original = b'{"original":1}\n'
    journal.write_bytes(original)
    cache = AnalysisCheckpoint(journal, "fixture", {"version": 1})
    assert cache.save(len(original), {"counter": 3}, force=True)
    if change == "corrupt":
        cache.path.write_bytes(b'{"payload":')
    elif change == "model":
        cache = AnalysisCheckpoint(journal, "fixture", {"version": 2})
    elif change == "truncate":
        journal.write_bytes(original[:4])
    elif change == "replace":
        other = tmp_path / "replacement.ndjson"
        other.write_bytes(original)
        other.replace(journal)
    else:
        journal.write_bytes(b'{"original":9}\n')
    before = journal.read_bytes()
    assert cache.load() is None
    assert journal.read_bytes() == before


def test_failed_cache_save_is_throttled_instead_of_repeating_on_every_tick(tmp_path):
    journal = tmp_path / "accounts.ndjson"
    journal.write_bytes(b'{}\n')
    cache = AnalysisCheckpoint(journal, "fixture", {})
    cache.MAX_BYTES = 1
    assert cache.due(ready=True)
    assert not cache.save(3, {"large": [1, 2, 3]}, force=True)
    assert not cache.due(ready=True)


@pytest.mark.parametrize("kind", ["combinations", "analytics", "quality"])
def test_history_readers_remain_idle_until_their_view_is_requested(tmp_path, kind):
    journal = tmp_path / "accounts.ndjson"
    observer = (CombinationObserver(journal, [{"id": "A", "name": "A"}, {"id": "B", "name": "B"}])
                if kind == "combinations" else PaperAnalyticsObserver(journal, "inventory")
                if kind == "analytics" else PaperQualityObserver(tmp_path))
    called = threading.Event()
    observer.refresh = called.set
    observer.start(lazy=True)
    try:
        assert not called.wait(.05)
        observer.query()
        assert called.wait(1)
    finally:
        observer.stop()


def test_overview_excludes_account_payloads_and_selected_view_keeps_peer_comparison():
    state = dict(service={}, candidates={"accounts": [1]}, candidateInventory={"accounts": [2]},
        paperBatches={"batches": [dict(batchId="a", accounts=[3]),
            dict(batchId="b", comparisonAccounts=[4], accounts=[5])]}, candidateFeed={"status": "live"})
    overview = project_state(state)
    assert "candidates" not in overview and "candidateInventory" not in overview
    assert "accounts" not in overview["paperBatches"]["batches"][0]
    selected = project_state(state, "inventory", "a")
    assert selected["paperBatches"]["batches"][0]["accounts"] == [3]
    assert selected["paperBatches"]["batches"][1]["comparisonAccounts"] == [4]
    assert selected["candidateFeed"]["status"] == "live"
    assert state["paperBatches"]["batches"][1]["accounts"] == [5]
    with pytest.raises(ValueError):
        project_state(state, "inventory", "unknown")


def test_selected_batch_exposes_only_small_execution_peer_totals():
    from arb_research.live.candidates.batches import PaperBatchManager
    manager = PaperBatchManager.__new__(PaperBatchManager)
    manager.errors = {}
    manager.engines = {key: SimpleNamespace(public_state=dict(batchId=key, executionGroupId="same", accounts=[
        dict(rule="A", sizing="fixed", fills=2, wins=1, losses=1, pnl=".25", maxDrawdown="1", noFills=3,
             pending={"large": [1, 2, 3]})])) for key in ("d300", "d1000")}
    original = json.dumps(manager.state(), sort_keys=True)
    batches = manager.state(view="inventory", source="d300")["batches"]
    assert "accounts" in batches[0] and "accounts" not in batches[1]
    assert batches[1]["comparisonAccounts"][0]["pnl"] == ".25"
    assert "pending" not in batches[1]["comparisonAccounts"][0]
    assert "comparisonAccounts" not in manager.state(view="overview")["batches"][1]
    assert json.dumps(manager.state(), sort_keys=True) == original


def test_health_endpoint_responds_while_the_state_provider_is_blocked(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def blocked(view, source):
        entered.set()
        assert release.wait(3)
        return dict(service={"status": "live"})
    server = DashboardServer(lambda: pytest.fail("full provider was called"), port=0, data_dir=tmp_path,
        view_provider=blocked, health_provider=lambda: {"runtime": {"responsive": True}})
    server.start()
    url = f"http://127.0.0.1:{server.port}"
    replies = []
    reader = threading.Thread(target=lambda: replies.append(get(url + "/api/state?view=overview")))
    try:
        reader.start()
        assert entered.wait(1)
        assert json.loads(get(url + "/api/health"))["runtime"]["responsive"]
    finally:
        release.set()
        reader.join(timeout=3)
        server.stop()
    assert replies and not reader.is_alive()


def test_early_dashboard_labels_previous_totals_and_never_exposes_executable_old_books(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    previous = dict(generatedAtUs="1000000", paperStats={"totalPnl": "12.30"},
        market={"outcomes": {"UP": {"bestAsk": ".4"}}}, openPositions=[{"cost": "1"}],
        candidates={"accounts": [1]}, gateMonitor={"service": {"status": "live"}})
    (state_dir / "latest.json").write_text(json.dumps(previous))
    runtime = RuntimeHealth(tmp_path)
    startup = StartupDashboard("127.0.0.1", 0, data_dir=tmp_path, runtime=runtime)
    dashboard = None
    url = f"http://127.0.0.1:{startup.port}"
    try:
        state = json.loads(get(url + "/api/state?view=inventory"))
        assert state["startup"]["ready"] is False
        assert state["service"]["runtime"]["accountsReady"] is False
        assert state["previousSnapshotAtUs"] == "1000000"
        assert state["paperStats"]["totalPnl"] == "12.30"
        assert state["market"] is None and state["openPositions"] == []
        assert "gateMonitor" not in state and "candidates" not in state
        assert b"state-poller.js" in get(url)
        assert b"createPoller" in get(url + "/state-poller.js")
        with pytest.raises(urllib.error.HTTPError) as error:
            get(url + "/api/paper-accounts")
        assert error.value.code == 503
        dashboard = DashboardServer(lambda: {"service": {"status": "live"}}, port=startup.port, data_dir=tmp_path)
        dashboard.start(startup=startup)
        assert json.loads(get(url + "/api/startup"))["ready"] is True
        assert json.loads(get(url + "/api/state"))["service"]["status"] == "live"
    finally:
        if dashboard:
            dashboard.stop()
        startup.stop()
    assert json.loads((state_dir / "latest.json").read_bytes()) == previous


def test_runtime_staleness_and_bounded_latest_diagnostic(tmp_path, monkeypatch):
    from arb_research.live import runtime_health as module
    current = [100.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: current[0]))
    runtime = RuntimeHealth(tmp_path)
    assert runtime.snapshot()["accountsReady"] is False
    runtime.update(phase="running", stage="行情已连接")
    runtime.heartbeat(7)
    assert runtime.snapshot()["responsive"] is True
    current[0] += 16
    runtime._write()
    health = json.loads((tmp_path / "state/runtime-health.json").read_bytes())
    assert health["stale"] and health["eventLoopLagMs"] == 7
    dump = tmp_path / "state/last-stall.txt"
    assert 0 < dump.stat().st_size <= 48_000
    saved = dump.stat().st_mtime_ns
    current[0] += 10
    runtime._write()
    assert dump.stat().st_mtime_ns == saved
    runtime.heartbeat()
    assert runtime.snapshot()["stale"] is False


def test_memory_metric_is_labelled_for_platform():
    amount, kind = memory_usage()
    assert kind in {"working_set", "peak_rss", "unavailable"}
    assert amount is None if kind == "unavailable" else amount > 0


def test_state_file_write_does_not_run_on_the_market_event_loop(tmp_path):
    from arb_research.live.strategy_monitor import LiveMonitorConfig, ResearchPaperMonitor
    async def scenario():
        monitor = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
        entered, release = threading.Event(), threading.Event()
        writer_threads = []
        def blocked_write():
            writer_threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
        monitor._write_latest_state = blocked_write
        task = asyncio.create_task(monitor._state_writer_loop())
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            assert writer_threads == [writer_threads[0]]
            assert writer_threads[0] != threading.get_ident()
            # The main loop can still service a heartbeat while the disk worker waits.
            monitor.runtime.heartbeat()
            await asyncio.sleep(0)
            assert monitor.runtime.snapshot()["responsive"]
        finally:
            release.set()
            monitor.stop_event.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            monitor.close()
    asyncio.run(scenario())
