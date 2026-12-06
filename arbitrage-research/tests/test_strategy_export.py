"""Read-only HTTP export resolves enabled definitions, never arbitrary paths."""
from copy import deepcopy
import hashlib
import json
import urllib.error
import urllib.request

import pytest

from arb_research.live.candidates.inventory import FINGERPRINT, REGISTRY
from arb_research.live.dashboard import DashboardServer
from arb_research.portable_strategy.bundle import load_bundle


@pytest.fixture
def export_server():
    spec = deepcopy(REGISTRY["strategies"][0])
    spec.update(id="fresh", name="新批次规则", minRemaining=60, askMin=.2, baseStrategyId=spec["id"])
    batch = dict(batchId="batch01", enabled=True, definitionVersion="new-v1", definitions=[spec], accounts=[])
    batch["fingerprint"] = hashlib.sha256(json.dumps([spec], sort_keys=True).encode()).hexdigest()
    state = dict(paperBatches=dict(batches=[batch]))
    server = DashboardServer(lambda: state, port=0)
    server.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        yield f"http://127.0.0.1:{server.port}", opener, state
    finally:
        server.stop()


def test_download_freezes_original_or_enabled_batch_with_no_state_writes(export_server):
    base, opener, state = export_server
    before = deepcopy(state)
    for source, key, sizing in (("inventory", "T071_D1", "martin11"), ("batch01", "fresh", "fixed")):
        with opener.open(base + f"/api/strategy-export?source={source}&strategyId={key}&sizing={sizing}") as response:
            assert response.headers.get_content_type() == "application/json"
            assert response.headers["Content-Disposition"] == f'attachment; filename="{source}-{key}-{sizing}.strategy.json"'
            bundle = load_bundle(response.read())
        assert bundle["strategy"]["id"] == key and bundle["sizing"]["mode"] == sizing
        assert bundle["provenance"]["source"] == source
        if source == "inventory":
            assert bundle["provenance"]["registryFingerprint"] == FINGERPRINT
            assert bundle["provenance"]["accountId"] == f"inventory-paper-v1:{key}:{sizing}"
        else:
            assert bundle["strategy"]["definition"]["minRemaining"] == 60
            assert bundle["provenance"]["accountId"] == f"paper-batch-v1:batch01:{key}:{sizing}"
    assert state == before


@pytest.mark.parametrize("query,status", [("", 400), ("strategyId=missing", 404),
    ("source=disabled&strategyId=fresh", 404), ("source=legacy&strategyId=D1", 400),
    ("strategyId=T071_D1&sizing=kelly", 400), ("strategyId=T071_D1&path=/tmp/a", 400),
    ("strategyId=T071_D1&source=inventory&source=batch01", 400)])
def test_invalid_selection_fails_locally_with_clear_json(export_server, query, status):
    base, opener, _ = export_server
    with pytest.raises(urllib.error.HTTPError) as error:
        opener.open(base + "/api/strategy-export?" + query)
    assert error.value.code == status
    assert json.load(error.value)["error"]


def test_disabled_and_changed_batches_are_not_exported(export_server):
    base, opener, state = export_server
    batch = state["paperBatches"]["batches"][0]
    batch["enabled"] = False
    with pytest.raises(urllib.error.HTTPError) as error:
        opener.open(base + "/api/strategy-export?source=batch01&strategyId=fresh")
    assert error.value.code == 404
    batch["enabled"] = True
    batch["definitions"][0]["minRemaining"] = 61
    with pytest.raises(urllib.error.HTTPError) as error:
        opener.open(base + "/api/strategy-export?source=batch01&strategyId=fresh")
    assert error.value.code == 400
    assert "指纹" in json.load(error.value)["error"]


def test_cross_origin_or_foreign_host_cannot_read_strategy_export(export_server):
    base, opener, _ = export_server
    for headers in ({"Host": "evil.invalid"}, {"Origin": "https://evil.invalid"}):
        request = urllib.request.Request(base + "/api/strategy-export?strategyId=T071_D1", headers=headers)
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open(request)
        assert error.value.code == 403
