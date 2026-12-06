import asyncio
from decimal import Decimal as D
import json

import pytest

from arb_research.live import strategy_monitor as module
from arb_research.live.strategy_monitor import LiveMarket, LiveMonitorConfig, ResearchPaperMonitor


@pytest.fixture
def monitor(tmp_path):
    value = ResearchPaperMonitor(LiveMonitorConfig(data_dir=tmp_path))
    yield value
    value.close()


def market():
    return LiveMarket("m", "condition", 1_800_000_000_000_000,
                      1_800_000_300_000_000, {"UP": "u", "DOWN": "d"}, "test")


def snapshot(timestamp, token="u", price=".40"):
    return dict(event_type="book", asset_id=token, timestamp=str(timestamp),
                bids=[dict(price=".39", size="100")], asks=[dict(price=price, size="100")])


def test_old_snapshot_cannot_refresh_quote_cache_history_or_execution_clock(monitor, monkeypatch):
    exits = []
    monkeypatch.setattr(monitor, "_try_paper_exits", lambda *args: exits.append(args))
    monitor._process_ws_event(market(), {"u": "UP"}, snapshot(2000), 2_010_000)
    levels, history = monitor._levels("u", "ASK"), list(monitor.price_history["u"])
    updated = monitor.book_updated_us["u"]
    stable = monitor.book_executable_since_us.copy()
    monitor._process_ws_event(market(), {"u": "UP"}, snapshot(1999, price=".30"), 2_020_000)
    assert monitor._levels("u", "ASK") is levels
    assert monitor.book_updated_us["u"] == updated
    assert list(monitor.price_history["u"]) == history
    assert monitor.book_executable_since_us == stable
    assert len(exits) == 1
    assert monitor.counters["outOfOrderBookUpdates"] == 1


def test_equal_timestamp_distinct_changes_and_per_token_watermarks(monitor):
    monitor._process_ws_event(market(), {"u": "UP", "d": "DOWN"}, snapshot(2000), 2_010_000)
    monitor._process_ws_event(market(), {"u": "UP", "d": "DOWN"}, snapshot(1000, token="d"), 2_010_000)
    changes = [dict(asset_id="u", side="SELL", price=".40", size="0"),
               dict(asset_id="u", side="SELL", price=".41", size="20")]
    monitor._process_ws_event(market(), {}, dict(event_type="price_change", timestamp="2000", price_changes=changes), 2_020_000)
    assert monitor._levels("u", "ASK")[0].price == D(".41")
    # One timestamp can be stale for UP while being new for DOWN.
    mixed = [dict(asset_id=token, side="SELL", price=".35", size="10") for token in ("u", "d")]
    monitor._process_ws_event(market(), {}, dict(event_type="price_change", timestamp="1500", price_changes=mixed), 2_030_000)
    assert monitor._levels("u", "ASK")[0].price == D(".41")
    assert monitor._levels("d", "ASK")[0].price == D(".35")
    assert monitor.book_source_us == {"u": 2_000_000, "d": 1_500_000}


def test_timestampless_event_does_not_erase_regression_watermark(monitor):
    monitor._process_ws_event(market(), {}, snapshot(2000), 2_010_000)
    missing = snapshot(2000, price=".42")
    del missing["timestamp"]
    monitor._process_ws_event(market(), {}, missing, 2_020_000)
    monitor._process_ws_event(market(), {}, snapshot(1999, price=".30"), 2_030_000)
    assert monitor._levels("u", "ASK")[0].price == D(".42")


def test_reconnect_resets_watermark_and_accepts_new_full_snapshot(monitor, monkeypatch):
    monitor._process_ws_event(market(), {}, snapshot(2000), 2_010_000)
    class Socket:
        count = 0
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def send(self, value):
            pass
        async def recv(self):
            self.count += 1
            if self.count > 1:
                raise asyncio.CancelledError()
            return json.dumps([snapshot(1000, price=".35")])
    monkeypatch.setattr(module.websockets, "connect", lambda *args, **kwargs: Socket())
    monkeypatch.setattr(module, "now_us", lambda: market().start_us+1_000_000)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(monitor._monitor_market_ws(market()))
    assert monitor._levels("u", "ASK")[0].price == D(".35")
    assert monitor._book_source_high_water_us["u"] == 1_000_000


def test_rejected_frame_preserves_separate_evidence_even_without_raw_sampling(monitor):
    monitor._process_ws_event(market(), {}, snapshot(2000), 2_010_000)
    monitor._process_ws_event(market(), {}, snapshot(1500, price=".30"), 2_020_000)
    monitor._process_ws_event(market(), {}, snapshot(2001), 2_050_000)
    evidence = monitor._execution_evidence("u", 2_060_000)
    assert evidence["instrumentationVersion"] == 1
    assert evidence["bookSourceAgeUs"] == 59000
    assert evidence["quality"]["lastRejectTimeUs"] == "2020000"
    monitor.quality.close(2_060_000)
    paths = list((monitor.config.data_dir / "quality").glob("date=*/*.ndjson"))
    records = [json.loads(line) for path in paths for line in path.read_text().splitlines()]
    rejected = next(row for row in records if row["eventType"] == "BOOK_UPDATE_REJECTED")
    recovered = next(row for row in records if row["eventType"] == "BOOK_INCIDENT_RECOVERED")
    assert rejected["regressionUs"] == 500000
    assert rejected["previousAcceptedTimeUs"] == "2010000"
    assert rejected["sincePreviousAcceptedUs"] == 10000
    assert recovered["durationUs"] == 30000


def test_missing_or_bad_timestamp_is_visible_without_changing_acceptance(monitor):
    update = snapshot(2000)
    update["timestamp"] = "bad"
    monitor._process_ws_event(market(), {}, update, 5_000_000)
    evidence = monitor._execution_evidence("u", 5_010_000)
    assert "source_timestamp_missing" in evidence["flags"]
    assert evidence["bookReceiveAgeUs"] == 10000
    assert evidence["bookSourceAgeUs"] is None
    assert monitor.get_state()["dataQuality"]["journal"]["coverage"] == "anomalies_and_clock_calibration"


def test_many_old_changes_for_one_token_have_one_rejection_fact(monitor):
    monitor._process_ws_event(market(), {}, snapshot(2000), 2_010_000)
    update = dict(event_type="price_change", timestamp="1000", price_changes=[
        dict(asset_id="u", side="SELL", price=str(D(".1") + D(index) / 1000), size="1")
        for index in range(100)])
    monitor._process_ws_event(market(), {}, update, 2_020_000)
    assert monitor.counters["outOfOrderBookUpdates"] == 1
    assert monitor.quality.snapshot()["rejectedUpdates"] == 1
