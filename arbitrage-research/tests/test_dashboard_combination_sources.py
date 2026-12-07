"""Each observation batch gets its own read-only combination index."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from arb_research.live.dashboard import DashboardServer


def _journal(path, fingerprint, cost, winner):
    events = []
    for offset, (rule, side) in enumerate((("A", "UP"), ("B", "DOWN"))):
        account = dict(rule=rule, sizing="martin11", pnl="0",
                       position=dict(executionUs=10 + offset, market=dict(endUs=20)))
        order = dict(type="FILLED", atUs=10 + offset, fingerprint=fingerprint,
                     accountId=f"{rule}:martin11", account=account, marketId="same-market",
                     side=side, cost=str(cost), fee="0", quantity=str(cost * 2))
        events.append(order)
        pnl = cost if side == winner else -cost
        events.append(dict(order, type="SETTLED", atUs=30,
                           account=dict(account, position=None, pnl=str(pnl)),
                           winner=winner, won=side == winner, pnl=str(pnl)))
    events.sort(key=lambda event: event["atUs"])
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")


def test_combination_sources_keep_batches_and_delays_separate(tmp_path):
    definitions = [dict(id=key, name=f"新策略{key}") for key in ("A", "B", "C")]
    configs = []
    for delay, cost in ((300, 1), (1000, 4)):
        source = f"new-methods-20261206-d{delay}"
        path = tmp_path / f"{source}.ndjson"
        _journal(path, source, cost, "UP")
        configs.append(dict(source=source, journal=path, definitions=definitions,
                            fingerprint=source, label=f"新方法 · {delay}毫秒", executionDelayMs=delay))
    original = tmp_path / "absent-original.ndjson"
    before = {config["journal"]: config["journal"].read_bytes() for config in configs}
    server = DashboardServer(lambda: {}, port=0, inventory_journal=original, combination_sources=configs)
    assert server.combinations is server.combination_observers["inventory"]
    for observer in server.combination_observers.values():
        observer.refresh()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        server.start()
        base = f"http://127.0.0.1:{server.port}/api/combinations"
        with opener.open(base + "?mode=all&limit=1", timeout=3) as response:
            old = json.load(response)
        assert old["source"] == old["meta"]["source"] == "inventory"
        assert old["total"] == 3240 and old["meta"]["events"] == 0
        assert len(old["sources"]) == 3
        for delay, cost in ((300, 1), (1000, 4)):
            source = f"new-methods-20261206-d{delay}"
            with opener.open(base + f"?source={source}&mode=all&pair=A~B", timeout=3) as response:
                result = json.load(response)
            assert result["source"] == result["meta"]["scope"] == source
            assert result["executionDelayMs"] == result["meta"]["executionDelayMs"] == delay
            assert result["meta"]["totalPairs"] == 3
            assert result["meta"]["events"] == 4
            assert result["meta"]["fingerprint"] == source
            assert result["pair"]["oppositeMarkets"] == 1
            assert result["pair"]["aLostBWon"] == 0
            assert result["pair"]["aWonBLost"] == 1
            assert result["pair"]["offsetAmount"] == cost
            assert result["detail"]["perLeg"][0]["metrics"]["rule"] == "A"
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open(base + "?source=../../another-ledger", timeout=3)
        assert error.value.code == 400
        assert "未配置该组合观察批次" in json.load(error.value)["error"]
    finally:
        server.stop()
    assert not original.exists()
    assert all(path.read_bytes() == data for path, data in before.items())
    assert all(observer.thread is not None and not observer.thread.is_alive()
               for observer in server.combination_observers.values())


def test_missing_original_does_not_fall_back_to_another_batch(tmp_path):
    server = DashboardServer(lambda: {}, port=0, combination_sources=[dict(
        source="new-methods-20261206-d300", journal=tmp_path / "new.ndjson",
        definitions=[dict(id="A", name="甲"), dict(id="B", name="乙")],
        fingerprint="new", label="新方法", executionDelayMs=300)])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        server.start()
        with opener.open(f"http://127.0.0.1:{server.port}/api/combinations", timeout=3) as response:
            result = json.load(response)
        assert result["meta"]["status"] == "disabled" and result["total"] == 0
        assert result["source"] == "inventory"
        assert result["sources"][0]["source"] == "new-methods-20261206-d300"
    finally:
        server.stop()


@pytest.mark.parametrize("sources", [["inventory"], ["new", "new"], [""], [None]])
def test_combination_source_configuration_cannot_override_a_batch(tmp_path, sources):
    configs = [dict(source=source, journal=tmp_path / "new.ndjson", definitions=[],
                    fingerprint="new") for source in sources]
    with pytest.raises(ValueError, match="不能覆盖原有策略"):
        DashboardServer(lambda: {}, combination_sources=configs)
