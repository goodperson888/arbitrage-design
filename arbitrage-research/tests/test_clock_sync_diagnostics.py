import asyncio
from types import SimpleNamespace

import httpx
import pytest

from arb_research import market_clock as clock_module
from arb_research.market_clock import MarketClock


BASE_US = 1_800_000_000_000_000


def clock_client(monkeypatch, *, local_bias_ms=125):
    state = dict(mono=10_000_000_000, local=BASE_US * 1000 + local_bias_ms * 1_000_000,
                 serverShift=0, failed=False, primaryFailed=False, cancelled=False)
    monkeypatch.setattr(clock_module, "time", SimpleNamespace(
        monotonic_ns=lambda: state["mono"], time_ns=lambda: state["local"]))

    async def handle(request):
        if state["cancelled"]:
            raise asyncio.CancelledError()
        before = state["mono"]
        state["mono"] += 20_000_000
        state["local"] += 20_000_000
        if state["failed"] or (state["primaryFailed"] and request.url.host == "api.binance.com"):
            return httpx.Response(503)
        server_ns = BASE_US * 1000 - 10_000_000_000 + before + 10_000_000 + state["serverShift"]
        return httpx.Response(200, json=dict(serverTime=server_ns // 1_000_000))

    return MarketClock(), httpx.AsyncClient(transport=httpx.MockTransport(handle)), state


def test_each_completed_round_is_recorded_even_when_sync_status_does_not_change(monkeypatch):
    async def run():
        clock, client, state = clock_client(monkeypatch)
        events = []
        clock.add_sync_listener(events.append)
        async with client:
            assert await clock.synchronize(client=client)
            state["mono"] += 60_000_000_000
            state["local"] += 60_000_000_000
            assert await clock.synchronize(client=client)
        assert [event["attemptSequence"] for event in events] == [1, 2]
        assert all(event["eventType"] == "CLOCK_SYNC" for event in events)
        first, second = events
        assert first["localAheadMs"] == pytest.approx(125)
        assert first["previousLocalAheadMs"] is None and first["offsetChangeMs"] is None
        assert first["clockAdjustmentMs"] is None
        assert second["offsetChangeMs"] == pytest.approx(0)
        assert second["wallClockStepMs"] == pytest.approx(0)
        assert second["roundDurationMs"] == 60
        assert second["roundTripMs"] == 20 and second["uncertaintyMs"] == 11
        assert sum(attempt["selected"] for attempt in second["attempts"]) == 1
        assert int(second["localTimeUs"]) - int(second["receivedTimeUs"]) == 125_000

    asyncio.run(run())


def test_failure_retains_calibration_age_but_never_claims_old_rtt_as_new_sample(monkeypatch):
    async def run():
        clock, client, state = clock_client(monkeypatch)
        events = []
        clock.add_sync_listener(events.append)
        async with client:
            assert await clock.synchronize(client=client)
            original_received = clock._received_ns
            state["failed"] = True
            assert not await clock.synchronize(client=client)
        row = events[-1]
        assert row["outcome"] == "failure" and row["endpoint"] is None
        assert row["roundTripMs"] is None and row["uncertaintyMs"] is None
        assert row["timeSync"]["roundTripMs"] == 20
        assert row["timeSync"]["consecutiveFailures"] == 1
        assert clock._received_ns == original_received
        assert row["offsetChangeMs"] is None and row["clockAdjustmentMs"] is None
        assert len(row["attempts"]) == 6 and len(row["attemptedEndpoints"]) == 2
        assert all(attempt["status"] == "failed" for attempt in row["attempts"])
        assert "503" in row["error"]

    asyncio.run(run())


def test_wall_clock_jump_is_separate_from_calibration_adjustment(monkeypatch):
    async def run():
        clock, client, state = clock_client(monkeypatch)
        events = []
        clock.add_sync_listener(events.append)
        async with client:
            assert await clock.synchronize(client=client)
            state["mono"] += 60_000_000_000
            state["local"] += 3_660_000_000_000
            assert await clock.synchronize(client=client)
        row = events[-1]
        assert row["wallClockJump"] and row["offsetJump"]
        assert row["wallClockStepMs"] == pytest.approx(3_600_000)
        assert row["offsetChangeMs"] == pytest.approx(3_600_000)
        assert row["clockAdjustmentMs"] == pytest.approx(0)
        assert clock.snapshot()["status"] == "synced"

    asyncio.run(run())


def test_reference_clock_shift_does_not_claim_system_wall_clock_jump(monkeypatch):
    async def run():
        clock, client, state = clock_client(monkeypatch, local_bias_ms=-200)
        events = []
        clock.add_sync_listener(events.append)
        async with client:
            assert await clock.synchronize(client=client)
            state["serverShift"] = 500_000_000
            assert await clock.synchronize(client=client)
        row = events[-1]
        assert row["offsetJump"] and not row["wallClockJump"]
        assert row["localAheadMs"] == pytest.approx(-700)
        assert row["offsetChangeMs"] == pytest.approx(-500)
        assert row["clockAdjustmentMs"] == pytest.approx(500)

    asyncio.run(run())


def test_backup_attempts_are_visible_and_only_one_sample_selected(monkeypatch):
    async def run():
        clock, client, state = clock_client(monkeypatch)
        state["primaryFailed"] = True
        events = []
        clock.add_sync_listener(events.append)
        async with client:
            assert await clock.synchronize(client=client)
        row = events[0]
        assert row["endpoint"] == clock.URLS[1]
        assert len(row["attempts"]) == 6
        assert sum(attempt["selected"] for attempt in row["attempts"]) == 1
        assert [attempt["status"] for attempt in row["attempts"]] == ["failed"] * 3 + ["valid"] * 3

    asyncio.run(run())


def test_listener_failure_and_mutation_do_not_affect_calibration_or_other_listeners(monkeypatch):
    async def run():
        clock, client, _ = clock_client(monkeypatch)
        events = []

        def broken(row):
            row["attempts"].clear()
            raise RuntimeError("diagnostic writer unavailable")

        unsubscribe = clock.add_sync_listener(broken)
        clock.add_sync_listener(events.append)
        async with client:
            assert await clock.synchronize(client=client)
            unsubscribe()
            unsubscribe()
            assert await clock.synchronize(client=client)
        assert all(len(row["attempts"]) == 3 for row in events)
        assert clock.snapshot()["status"] == "synced"
        diagnostics = clock.snapshot()["syncDiagnostics"]
        assert diagnostics["listenerErrors"] == 1 and diagnostics["completedRounds"] == 2
        assert "RuntimeError" in diagnostics["lastListenerError"]

    asyncio.run(run())


def test_cancellation_is_propagated_without_fabricating_a_completed_failure(monkeypatch):
    async def run():
        clock, client, state = clock_client(monkeypatch)
        state["cancelled"] = True
        events = []
        clock.add_sync_listener(events.append)
        async with client:
            with pytest.raises(asyncio.CancelledError):
                await clock.synchronize(client=client)
        assert events == []
        assert clock.snapshot()["consecutiveFailures"] == 0

    asyncio.run(run())
