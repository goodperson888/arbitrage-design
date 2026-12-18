"""Only matching baseline accounts can be paired."""
from __future__ import annotations

import json
import time
import urllib.request

import pytest

from arb_research.live.dashboard import DashboardServer


def _journal(path, fingerprint, cost, winner):
    events = []
    for offset, (rule, side) in enumerate((("A", "UP"), ("B", "DOWN"))):
        account = dict(rule=rule, startedUs=1, sizing="martin11", pnl="0",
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
    server = DashboardServer(lambda: {}, port=0, data_dir=tmp_path, inventory_journal=original, combination_sources=configs)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        server.start()
        base = f"http://127.0.0.1:{server.port}/api/partners"
        with opener.open(base + '/legacy', timeout=3) as response:
            sources = json.load(response)
        source = 'new-methods-20261206-d300'
        assert set(sources) == {'inventory', source} and sources[source] == ['A', 'B', 'C']
        assert server.partners.thread is None
        url = f'{base}?mode=detail&period=0&a={source}/A&b={source}/B'
        for _ in range(100):
            with opener.open(url, timeout=3) as response:
                result = json.load(response)
            if not result.get('loading'):
                break
            time.sleep(.02)
        assert result['detail']['pnl'] == [1, -1, 0]
        assert result['detail']['counts']['opposite'] == 1
    finally:
        server.stop()
    assert not original.exists()
    assert all(path.read_bytes() == data for path, data in before.items())
    assert not list(tmp_path.glob('*combinations*.sqlite3'))


def test_missing_original_does_not_fall_back_to_another_batch(tmp_path):
    server = DashboardServer(lambda: {}, port=0, combination_sources=[dict(
        source='demo', journal=tmp_path / 'new.ndjson', definitions=[dict(id='A')], fingerprint='new')])
    assert set(server.partners.names) == {'demo/A'}


@pytest.mark.parametrize("sources", [["inventory"], ["t121-v1"], ["new", "new"], [""], [None]])
def test_combination_source_configuration_cannot_override_a_batch(tmp_path, sources):
    configs = [dict(source=source, journal=tmp_path / "new.ndjson", definitions=[],
                    fingerprint="new") for source in sources]
    with pytest.raises(ValueError, match="不能覆盖原有策略"):
        DashboardServer(lambda: {}, combination_sources=configs)
