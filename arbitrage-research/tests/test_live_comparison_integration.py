"""Real V2 persistence + dashboard API, using only temporary synthetic records."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import urllib.request

import pytest

from arb_research.live.dashboard import DashboardServer


ROOT = Path(__file__).resolve().parents[2]
V2_SOURCE = ROOT / "arbitrage-live-v2/src/arbitrage_live_v2"
pytestmark = pytest.mark.skipif(
    not all((V2_SOURCE / name).is_file() for name in ("__init__.py", "common.py", "store.py")),
    reason="独立实盘V2源码不随纸上交易包发布；具有V2本地checkout时再运行真实Store集成验收",
)
START = int(datetime(2026, 12, 6, 12, tzinfo=timezone.utc).timestamp() * 1_000_000)
SECOND = 1_000_000
PAPER_ACCOUNT = "inventory-v1:FIXTURE_P:fixed"
FP = "a" * 64
SENTINEL = "SYNTHETIC_PROVIDER_SECRET_MUST_NOT_LEAK"


def _real_store_class(monkeypatch):
    # Store only needs the standard library. Load under a unique package name so
    # this integration test does not require installing the separate live app.
    directory = V2_SOURCE
    name = "_comparison_integration_v2"
    spec = importlib.util.spec_from_file_location(name, directory / "__init__.py",
                                                submodule_search_locations=[str(directory)])
    package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, package)
    spec.loader.exec_module(package)
    for leaf in ("common", "store"):
        child_name = name + "." + leaf
        child_spec = importlib.util.spec_from_file_location(child_name, directory / (leaf + ".py"))
        child = importlib.util.module_from_spec(child_spec)
        monkeypatch.setitem(sys.modules, child_name, child)
        child_spec.loader.exec_module(child)
    return sys.modules[name + ".store"].Store


def _market(index):
    start = START + index * 300 * SECOND
    return dict(marketId="numeric-id-" + str(index), slug="btc-updown-5m-" + str(start // SECOND),
                conditionId="0x" + str(index + 1).zfill(64), startUs=start, endUs=start + 300 * SECOND,
                tokenByOutcome={"UP": str(10001 + index * 2), "DOWN": str(10002 + index * 2)})


def _paper_rows(index, *, side="UP", capital="2047"):
    m = _market(index)
    m["marketId"] = m["slug"]  # Production paper and V2 use different marketId forms.
    decision = m["startUs"] + 120 * SECOND
    pending = dict(market=m, side=side, budget="1", cap=".5", decisionUs=decision,
                   dueUs=decision + 300000, decisionVwap=".4")
    account = dict(id=PAPER_ACCOUNT, rule="FIXTURE_P", sizing="fixed", step=0, cash=capital,
                   startedUs=START, pending=pending, position=None)
    base = dict(accountId=PAPER_ACCOUNT, fingerprint=FP, marketId=m["slug"], side=side)
    rows = [dict(base, type="ATTEMPT", atUs=decision, budget="1", account=deepcopy(account))]
    account["pending"] = None
    account["position"] = dict(pending, executionUs=decision + 300000,
                               quantity="2", vwap=".4", fee=".04", cost=".84")
    rows.append(dict(base, type="FILLED", atUs=decision + 300000, budget="1", quantity="2",
                     vwap=".4", fee=".04", cost=".84", account=deepcopy(account)))
    account["position"] = None
    rows.append(dict(base, type="SETTLED", atUs=m["endUs"] + 60 * SECOND,
                     winner=side, won=True, pnl="1.16", account=deepcopy(account)))
    return rows


def _seed(store, *, live_capital="2047", legacy=False, recovery=False):
    bundle = dict(contentHash="b" * 64, definitionHash="c" * 64,
                  runtime=dict(sourceHash="d" * 64), sizing=dict(mode="fixed"),
                  strategy=dict(id="FIXTURE_P", name="合成对照策略"),
                  provenance=dict(source="inventory", accountId=PAPER_ACCOUNT, registryFingerprint=FP))
    inst = dict(id="fixture-instance", contentHash=bundle["contentHash"], createdUs=START,
                status="active", configHash="e" * 64, config=dict(allocation=live_capital))
    with store.transaction() as state:
        state["bundles"][bundle["contentHash"]] = bundle
        state["instances"][inst["id"]] = inst
        store.event("PROCESS_STARTED", at_us=START, mode="observe", recovery=True)
        store.event("STRATEGY_ACTIVATED", at_us=START, instanceId=inst["id"], mode="observe")
        store.event("LIVE_ENABLED", at_us=START + 60 * SECOND, instanceId=inst["id"])
        for index, status, budget in ((0, "FILLED", "1"), (1, "UNKNOWN", "1"), (2, "FILLED", "2")):
            m, key = _market(index), f"order-{index}"
            decision = m["startUs"] + 120 * SECOND
            evidence = dict(schemaVersion=1, decisionId=f"live-decision-{index}",
                            definitionHash=bundle["definitionHash"], sourceHash=bundle["runtime"]["sourceHash"],
                            configHash=inst["configHash"], provenance=bundle["provenance"],
                            initialCapital=live_capital, budget=budget, step=0, decisionUs=decision,
                            submittedUs=decision + 1000, acknowledgedUs=decision + 2000,
                            confirmedUs=None if status == "UNKNOWN" else decision + SECOND,
                            exchangeExecutionUs=None, shadowImplemented=False)
            order = dict(id=key, instanceId=inst["id"], market=m, side="UP", tokenId=m["tokenByOutcome"]["UP"],
                         budget=budget, cap=".5", status=status, remoteId=f"remote-{index}", reserve="0",
                         createdUs=decision, updatedUs=decision + SECOND, decisionId=evidence["decisionId"],
                         comparisonEvidence=evidence)
            order["providerPayload"] = {"authorization": SENTINEL}
            if legacy:
                order.pop("decisionId")
                order.pop("comparisonEvidence")
            state["orders"][key] = order
            store.event("ORDER_INTENT", at_us=decision, order=deepcopy(order))
            if status != "UNKNOWN":
                state["fills"][f"fill-{index}"] = dict(id=f"fill-{index}", orderId=key, status="CONFIRMED",
                    quantity="2", price=".41", principal=".82", fee=".03")
                state["positions"][key] = dict(id=key, orderId=key, instanceId=inst["id"], market=m,
                    side="UP", status="RESOLVED", quantity="2", cost=".85", fee=".03", pnl="1.15")
        if recovery:
            store.event("PROCESS_STARTED", at_us=START + 1100 * SECOND, mode="observe", recovery=True)
        else:
            store.event("LIVE_PAUSED", at_us=START + 1100 * SECOND, reason="合成测试暂停")


def _source_hashes(store, journal):
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (store.path, Path(str(store.path) + "-wal"), journal) if path.exists()}


@pytest.fixture
def comparison_api(tmp_path, monkeypatch):
    store = _real_store_class(monkeypatch)(tmp_path / "live")
    paper = tmp_path / "paper"
    paper.mkdir()
    journal = paper / "accounts.ndjson"
    server = None

    def start(*, live_capital="2047", legacy=False, recovery=False):
        nonlocal server
        _seed(store, live_capital=live_capital, legacy=legacy, recovery=recovery)
        account = dict(id=PAPER_ACCOUNT, rule="FIXTURE_P", sizing="fixed", step=0, cash="2047", startedUs=START)
        rows = [dict(type="ACCOUNT_STARTED", atUs=START, accountId=PAPER_ACCOUNT, fingerprint=FP, account=account)]
        for index in range(5):
            rows.extend(_paper_rows(index, side="DOWN" if index >= 3 else "UP"))
        journal.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        before = _source_hashes(store, journal)
        server = DashboardServer(lambda: {}, port=0, data_dir=paper, inventory_journal=journal)
        server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.port}/api/live-comparison"

        def request(suffix="", body=None):
            req = urllib.request.Request(base + suffix,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Content-Type": "application/json"})
            with opener.open(req, timeout=5) as response:
                return json.load(response)

        return store, journal, before, request

    yield start
    if server is not None:
        server.stop()
    store.close()


@pytest.mark.parametrize("recovery", [False, True], ids=["pause", "restart-observe"])
def test_real_store_to_dashboard_compares_conservatively_without_writing_sources(comparison_api, recovery):
    store, journal, before, request = comparison_api(recovery=recovery)
    payload = request("/link", {"path": str(store.directory)})
    assert payload["meta"]["readOnly"] and payload["link"]["linked"]
    assert payload["meta"]["status"] == "ready", payload["meta"]
    assert SENTINEL not in json.dumps(payload)
    rows = {row["live"]["orderId"]: row for row in payload["rows"] if row.get("live")}
    matched, pending, mismatch = (rows[f"order-{i}"] for i in range(3))
    assert matched["status"] == "matched"
    assert matched["match"]["confidence"] == "candidate"  # No fabricated shared paper ID.
    assert matched["match"]["accountComparable"] is True
    assert Decimal(matched["delta"]["pnl"]) == Decimal("-.01")
    assert matched["delta"]["executionMs"] is None
    assert pending["status"] == "pending" and pending["live"]["rawStatus"] == "UNKNOWN"
    assert pending["delta"]["pnl"] is None and not pending["match"]["settledComparable"]
    assert mismatch["status"] == "account_mismatch"
    assert mismatch["match"]["executionComparable"] is False
    assert all(value is None for value in mismatch["delta"].values())
    assert payload["summary"]["settledComparable"] == 1
    assert Decimal(payload["summary"]["pnlDelta"]) == Decimal("-.01")
    paper_only = [row for row in payload["rows"] if row["status"] == "paper_only"]
    assert len(paper_only) == 1 and paper_only[0]["slug"] == _market(3)["slug"]
    assert all(row["slug"] != _market(4)["slug"] for row in payload["rows"])
    page = request("?instanceId=fixture-instance&page=2&pageSize=1")
    assert page["totalPages"] == 4 and len(page["rows"]) == 1 and page["page"] == 2
    assert request("?status=account_mismatch")["total"] == 1
    assert SENTINEL not in json.dumps(request())
    assert request("/unlink", {})["link"]["linked"] is False
    assert _source_hashes(store, journal) == before
    store.verify_events()


def test_different_capital_is_explicit_and_legacy_evidence_is_not_invented(comparison_api):
    store, journal, before, request = comparison_api(live_capital="100", legacy=True)
    payload = request("/link", {"path": str(store.path)})
    row = next(item for item in payload["rows"] if item.get("live") and item["live"]["orderId"] == "order-0")
    assert row["status"] == "insufficient_evidence"
    assert row["live"]["initialCapital"] is None  # Current allocation is not historical evidence.
    assert row["match"]["accountComparable"] is False
    assert row["match"]["executionComparable"] is False
    assert all(value is None for value in row["delta"].values())
    assert payload["summary"]["settledComparable"] == 0
    assert payload["summary"]["pnlDelta"] is None
    assert _source_hashes(store, journal) == before


def test_equal_intent_with_different_capital_keeps_account_environment_warning(comparison_api):
    store, journal, before, request = comparison_api(live_capital="100")
    payload = request("/link", {"path": str(store.directory)})
    row = next(item for item in payload["rows"] if item.get("live") and item["live"]["orderId"] == "order-0")
    assert row["status"] == "matched"
    assert row["match"]["executionComparable"] is True
    assert row["match"]["accountComparable"] is False
    assert any("本金" in note for note in row["notes"])
    assert Decimal(row["delta"]["pnl"]) == Decimal("-.01")
    assert _source_hashes(store, journal) == before
