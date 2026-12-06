"""Admission changes preserve money, legacy identity and existing file prefixes."""
from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arb_research.live.candidates.batches import PaperBatchManager, load_definitions
from arb_research.live.candidates.engine import CandidateEngine, FINGERPRINT as LEGACY_FINGERPRINT
from arb_research.live.candidates.inventory import FINGERPRINT, InventoryEngine, REGISTRY


SECOND = 1_000_000
START = 1_800_000_000 * SECOND


def spec():
    return deepcopy(next(s for s in REGISTRY["strategies"] if s["id"] == "T070_S1"))


def market(start):
    return dict(marketId=f"btc-updown-5m-{start // SECOND}", conditionId="test",
                startUs=start, endUs=start + 300 * SECOND, tokenByOutcome={"UP": "u", "DOWN": "d"})


def inputs(now, m):
    books = {side: dict(sourceUs=now, receivedUs=now, asks=[[".40", "100000"]]) for side in ("UP", "DOWN")}
    feed = dict(timeSync=dict(status="synced"), spot=dict(price=101, sourceUs=now, receivedUs=now))
    end = now // (60 * SECOND) * 60 * SECOND
    data = dict(rows={"1:14:3": [dict(barEndUs=end, receivedUs=end, close=100, atr=1,
                                    direction="UP", flip="UP", timeframe=1)]}, five={}, ema={})
    return books, feed, data


def run_market(engine, start, winner):
    m = market(start)
    now = start + 122 * SECOND
    for at in (now, now + 300_000):
        books, feed, data = inputs(at, m)
        engine.tick(m, books, feed, data, {}, at)
    at = m["endUs"] + 60 * SECOND
    books, feed, data = inputs(at, m)
    engine.tick(m, books, feed, data, {m["marketId"]: dict(winner=winner, receivedUs=at)}, at)


def account(engine, sizing):
    return next(a for a in engine.accounts.values() if a["sizing"] == sizing)


def test_new_policy_stops_failed_martin_with_remaining_profit_but_keeps_fixed(tmp_path):
    engine = InventoryEngine(tmp_path, START, [spec()], stop_after_failure=True)
    try:
        run_market(engine, START, "UP")
        for i in range(1, 12):
            run_market(engine, START + i * 300 * SECOND, "DOWN")
        a = account(engine, "martin11")
        assert a["capLossCycles"] == 1 and D(a["cash"]) > 1
        assert a["failureStopped"] and a["stopped"] and a["stopReason"] == "11档失败"
        assert not account(engine, "fixed").get("failureStopped", False)
        before = (a["cash"], a["pnl"], a["fills"])
        run_market(engine, START + 12 * 300 * SECOND, "UP")
        assert before == (a["cash"], a["pnl"], a["fills"])
        assert account(engine, "fixed")["fills"] > a["fills"]
        rows = [json.loads(line) for line in engine.journal.read_text().splitlines()]
        assert sum(r["type"] == "FAILURE_STOP" for r in rows) == 1
        assert all(r["fingerprint"] == engine.fingerprint for r in rows)
    finally:
        engine.close()


def test_upgrade_appends_policy_without_rewriting_history_or_resurrecting_account(tmp_path):
    old = InventoryEngine(tmp_path, START, [spec()])
    run_market(old, START, "UP")
    for i in range(1, 12):
        run_market(old, START + i * 300 * SECOND, "DOWN")
    old_money = {a["id"]: (a["cash"], a["pnl"], a["spent"], a["fees"]) for a in old.accounts.values()}
    old.close()
    original = (tmp_path / "accounts.ndjson").read_bytes()
    now = START + 13 * 300 * SECOND
    upgraded = InventoryEngine(tmp_path, now, [spec()], stop_after_failure=True)
    assert (tmp_path / "accounts.ndjson").read_bytes().startswith(original)
    assert {a["id"]: (a["cash"], a["pnl"], a["spent"], a["fees"]) for a in upgraded.accounts.values()} == old_money
    assert account(upgraded, "martin11")["failureStopped"]
    upgraded.close()
    restarted = InventoryEngine(tmp_path, now + SECOND, [spec()], stop_after_failure=False)
    try:
        assert account(restarted, "martin11")["stopped"]
        assert sum(json.loads(line)["type"] == "FAILURE_STOP"
                   for line in restarted.journal.read_text().splitlines()) == 1
    finally:
        restarted.close()


def test_legacy_account_upgrade_retains_position_and_settles_without_new_admission(tmp_path):
    old = CandidateEngine(tmp_path, START)
    a = account(old, "martin11")
    a["capLossCycles"] = 1
    m = market(START)
    a["position"] = dict(market=m, side="UP", quantity="2", cost=".90", executionUs=START)
    old._append("CHECKPOINT", START, a)
    old.close()
    original = (tmp_path / "accounts.ndjson").read_bytes()
    upgraded = CandidateEngine(tmp_path, START + SECOND, stop_after_failure=True)
    try:
        a = upgraded.accounts[a["id"]]
        assert a["failureStopped"] and a["position"]
        upgraded.settle(m["marketId"], "UP", START + 360 * SECOND)
        assert upgraded.accounts[a["id"]]["position"] is None
        assert upgraded.accounts[a["id"]]["pnl"] == "1.10"
        assert (tmp_path / "accounts.ndjson").read_bytes().startswith(original)
        assert all(json.loads(line)["fingerprint"] == LEGACY_FINGERPRINT
                   for line in upgraded.journal.read_text().splitlines())
    finally:
        upgraded.close()


def batch_config(tmp_path, *, parameters=None):
    path = tmp_path / "batches.json"
    definition = dict(id="batch-one", label="第一批", enabled=True, definitionVersion="v1",
                      strategies=[dict(baseStrategyId="T070_S1", id="new-flip", name="新增翻转",
                                       parameters=parameters or {})])
    path.write_text(json.dumps(dict(schemaVersion=1, batches=[definition])), encoding="utf-8")
    return path


def test_new_batch_is_isolated_and_does_not_duplicate_shared_observations(tmp_path):
    config = batch_config(tmp_path)
    manager = PaperBatchManager(tmp_path / "cohorts", config, START)
    try:
        assert not manager.errors and len(manager.engines) == 1
        engine = manager.engines["batch-one"]
        assert len(engine.accounts) == 2
        assert all(a["id"].startswith("paper-batch-v1:batch-one:") for a in engine.accounts.values())
        run_market(engine, START, "UP")
        state = manager.state()["batches"][0]
        assert all(a["batchId"] == "batch-one" and a["feeModelVersion"] == "frozen-0.07" for a in state["accounts"])
        assert not (engine.directory / "observations").exists()
        assert not (tmp_path / "inventory-v1").exists()
        assert FINGERPRINT != engine.fingerprint
    finally:
        manager.close()
    before = (tmp_path / "cohorts/batch-one/accounts.ndjson").read_bytes()
    config = batch_config(tmp_path, parameters={"minRemaining": 60})
    changed = PaperBatchManager(tmp_path / "cohorts", config, START + SECOND)
    assert "batch-one" in changed.errors and not changed.engines
    assert (tmp_path / "cohorts/batch-one/accounts.ndjson").read_bytes() == before


@pytest.mark.parametrize("parameters", [
    {"minRemaining": -1}, {"maxRemaining": 301}, {"timeframe": 60},
    {"factor": 9}, {"madeUpSignal": True}, {"askMin": float("nan")},
    {"horizon": 2}, {"threshold": 3}, {"reverse": False},
])
def test_batch_rejects_unsupported_or_noncausal_parameters(tmp_path, parameters):
    with pytest.raises(ValueError):
        load_definitions(batch_config(tmp_path, parameters=parameters))


def test_disabled_batch_does_not_create_directory(tmp_path):
    config = batch_config(tmp_path)
    payload = json.loads(config.read_text())
    payload["batches"][0]["enabled"] = False
    config.write_text(json.dumps(payload))
    target = tmp_path / "unstarted"
    manager = PaperBatchManager(target, config, START)
    assert manager.state()["batches"] == [] and not target.exists()


def test_window_batch_supports_unlimited_existing_template_but_rejects_ignored_indicators(tmp_path):
    config = batch_config(tmp_path)
    payload = json.loads(config.read_text())
    item = payload["batches"][0]["strategies"][0]
    item["baseStrategyId"] = "T079_R5"
    config.write_text(json.dumps(payload))
    assert load_definitions(config)[0]["strategies"][0]["horizon"] is None
    item["parameters"] = {"emaMinutes": 60}
    config.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="不使用ATR或EMA"):
        load_definitions(config)
