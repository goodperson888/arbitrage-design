"""Complete-journal analysis, bounded responses and read-only incremental replay."""
from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arb_research.live.paper_analytics import (
    PaperAnalyticsObserver, PaperLedgerIndex, filter_rows, loss_runs, sample_curve,
)


def ledger(outcomes, *, source="inventory", sizing="martin11", capital="2047", gaps=()):
    account = dict(id=f"fixture:A:{sizing}", rule="A", name="测试", sizing=sizing,
        startedUs=1_000_000, initialCapital=capital, cash=capital, pnl="0",
        capLossCycles=0, step=0, position=None)
    rows = []
    def event(kind, at, **details):
        row = dict(type=kind, atUs=at, fingerprint="fixture", accountId=account["id"],
                   account=deepcopy(account), **details)
        rows.append(row)
        return row
    event("ACCOUNT_STARTED", 1_000_000, metadata=dict(batchId=f"existing-{source}"))
    for i, amount in enumerate(outcomes):
        at = 2_000_000 + i * 10_000_000
        cost = D(1) if amount >= 0 else D(str(-amount))
        quantity = cost + D(str(amount)) if amount >= 0 else cost * 2
        account["cash"] = str(D(account["cash"]) - cost)
        account["position"] = dict(executionUs=at, market=dict(endUs=at + 1_000_000),
                                   cost=str(cost), quantity=str(quantity))
        event("FILLED", at, marketId=f"m{i}", side="UP", cost=str(cost), quantity=str(quantity), fee="0")
        if i in gaps:
            event("DATA_GAP", at + 1_000_000)
        account["cash"] = str(D(account["cash"]) + (quantity if amount >= 0 else D(0)))
        account["pnl"] = str(D(account["pnl"]) + D(str(amount)))
        account["position"] = None
        account["step"] = 0 if amount >= 0 or sizing == "fixed" else account["step"] + 1
        event("SETTLED", at + 2_000_000, marketId=f"m{i}", side="UP",
              pnl=str(amount), won=amount >= 0, winner="UP" if amount >= 0 else "DOWN")
    return rows


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_drawdown_breakdown_only_uses_settlements_between_peak_and_low(tmp_path):
    rows = ledger([2, -1, -2, 2.5, -1, -2, -1, -2, -4, -8, -16, 35])
    for row in rows[12:]:
        row['account']['gapRounds'] = 1
    journal = tmp_path / 'accounts.ndjson'
    write_rows(journal, rows)
    key = rows[0]['accountId']
    observer = PaperAnalyticsObserver(journal, 'inventory')
    observer.refresh()
    overview = observer.query(key, compact=True, overview=True)
    assert not overview['trades'] and not overview['rounds']
    risk = overview['risk']
    assert risk == observer.query(key)['risk']
    assert risk['verified'] and risk['maxRoundLoss'] == 31 and risk['roundNet'] == 4
    assert risk['roundTrades'] == 5 and risk['roundLow'] == rows[22]['atUs']
    assert (risk['wins'], risk['losses'], risk['trades']) == (1, 9, 10)
    assert overview['metrics']['maxDrawdown'] == 34.5
    assert risk['breakdown'] == {
        'shortfall': dict(rounds=1, trades=3, pnl=-.5),
        'gap': dict(rounds=1, trades=2, pnl=-3),
        'openAtLow': dict(rounds=1, trades=5, pnl=-31),
    }
    observer.stop()
    restarted = PaperAnalyticsObserver(journal, 'inventory')
    restarted.refresh()
    restarted.isolated = True
    assert restarted.query(key, compact=True, overview=True)['risk'] == risk


def test_drawdown_excludes_earlier_gap_pending_order_and_zero_loss(tmp_path):
    rows = ledger([-1, 3, -1, -2, 4])[:-1]
    for row in rows[3:]:
        row['account']['gapRounds'] = 1
    journal = tmp_path / 'accounts.ndjson'
    write_rows(journal, rows)
    observer = PaperAnalyticsObserver(journal, 'inventory')
    observer.refresh()
    risk = observer.query(rows[0]['accountId'])['risk']
    assert risk['gapPnl'] == -1 and risk['gapRounds'] == 1
    assert risk['openTrades'] == 2 and risk['openPnl'] == -3
    assert risk['breakdown'] == {'openAtLow': dict(rounds=1, trades=2, pnl=-3)}
    from arb_research.live.round_review import risk_review
    empty = dict(startTs=None, endTs=None, lossU=0)
    assert risk_review([], [], empty)['breakdown'] == {}
    assert not risk_review([], [dict(trades=1)], empty)['verified']
    assert not risk_review([dict(pnl=-1, sequence=None)], [dict(trades=1)], empty)['verified']


def test_restart_cache_and_tail_match_full_replay_for_pending_trades_gaps_and_loss_runs(tmp_path):
    rows = ledger([-1, -2, 5, -1, -2, -4, 10, -1], gaps=(1, 4))
    journal = tmp_path / "accounts.ndjson"
    write_rows(journal, rows[:-1])
    first = PaperAnalyticsObserver(journal, "inventory")
    first.refresh()
    first.stop()
    assert first.checkpoint.path.exists()
    write_rows(journal, rows)  # Existing prefix is unchanged, with a new settlement suffix.
    restarted = PaperAnalyticsObserver(journal, "inventory")
    restarted.refresh()
    assert restarted.checkpoint.mode == "indexed"
    full_path = tmp_path / "full/accounts.ndjson"
    full_path.parent.mkdir()
    write_rows(full_path, rows)
    full = PaperAnalyticsObserver(full_path, "inventory")
    full.refresh()
    actual, expected = restarted.query(rows[0]["accountId"]), full.query(rows[0]["accountId"])
    actual.pop("meta")
    expected.pop("meta")
    assert actual == expected
    assert journal.read_bytes() == full_path.read_bytes()


def test_lazy_detail_waits_for_account_history_and_then_returns_exact_metrics(tmp_path):
    rows = ledger([-1, 3])
    journal = tmp_path / "accounts.ndjson"
    observer = PaperAnalyticsObserver(journal, "inventory")
    account_id = rows[0]["accountId"]
    pending = observer.query(account_id)
    assert pending["meta"]["accountPending"] and not pending["meta"]["complete"]
    assert "pnl" not in pending["metrics"] and not pending["trades"]
    assert observer.execution_query(account_id)["meta"]["accountPending"]
    write_rows(journal, rows)
    observer.refresh()
    assert observer.query(account_id)["metrics"]["pnl"] == 2
    assert observer.query(account_id)["meta"]["complete"]
    with pytest.raises(ValueError, match="未知账户"):
        observer.query("unregistered")


@pytest.mark.parametrize("slice_seconds", [None, 0])
def test_complete_ledger_metrics_and_run_pages_do_not_use_recent_forty_or_chart_sample(tmp_path, monkeypatch, slice_seconds):
    if slice_seconds is not None:
        monkeypatch.setattr("arb_research.live.paper_analytics.HISTORY_SLICE_SECONDS", slice_seconds)
    outcomes = [-2, -3, 10] + [-1] * 45 + [50, -4, 8, -5]
    rows = ledger(outcomes, gaps=(12, 30))
    path = tmp_path / "accounts.ndjson"
    write_rows(path, rows)
    before = path.read_bytes()
    observer = PaperAnalyticsObserver(path, "inventory")
    # Refresh is deliberately time-sliced. Complete this finite fixture before
    # comparing whole-ledger results, including when every slice reads one row.
    for _ in range(len(rows) + 1):
        observer.refresh()
        if observer.status != "replaying":
            break
    assert observer.status == "ready", observer.error
    key = rows[0]["accountId"]
    first = observer.query(key, loss_page_size=2, trade_page_size=3, curve_limit=20)
    second = observer.query(key, loss_page=2, loss_page_size=2, trade_page=2, trade_page_size=3, curve_limit=100)
    assert first["metrics"] == second["metrics"]
    assert first["metrics"]["settledTrades"] == len(outcomes) > 40
    assert first["metrics"]["pnl"] == sum(outcomes)
    assert first["metrics"]["maxLossStreak"] == 45
    assert first["lossRunSummary"]["countsByLength"] == {"1": 2, "2": 1, "45": 1}
    assert first["lossRunsPage"]["total"] == 4
    assert first["lossRunsPage"]["totalPages"] == 2
    assert first["lossRuns"][0]["open"]
    long_run = next(run for run in second["lossRuns"] if run["length"] == 45)
    assert long_run["crossesGap"] and long_run["gapCount"] == 2 and long_run["completed"]
    assert first["tradesPage"]["total"] == len(outcomes)
    assert first["trades"][0]["marketId"] != second["trades"][0]["marketId"]
    assert len(first["curve"]) <= 20
    assert first["curveInfo"]["totalPoints"] > len(first["curve"])
    event = first["metrics"]["maxDrawdownEvent"]
    assert {event["startTs"], event["endTs"]} <= {p["ts"] for p in first["curve"]}
    assert path.read_bytes() == before


def test_loss_runs_continue_across_gaps_and_leave_last_run_unfinished():
    trades = [dict(marketId=str(i), executionUs=10 * i, releaseUs=10 * i + 5,
                   pnl=amount, won=amount > 0) for i, amount in enumerate([-1, -2, 4, -3])]
    runs, summary = loss_runs(trades, gaps=(12, 39))
    assert [(r["length"], r["lossU"], r["open"]) for r in runs] == [(2, 3, False), (1, 3, True)]
    assert runs[0]["startTs"] == 5 and runs[0]["endTs"] == 15 and runs[0]["closedByTs"] == 25
    assert all(r["crossesGap"] for r in runs)
    assert summary["total"] == 2 and summary["unfinished"] == 1 and summary["currentLength"] == 1


def test_curve_sampling_preserves_local_maximum_drawdown_even_when_global_extrema_are_elsewhere():
    points = [dict(ts=i, pnl=0) for i in range(2000)]
    points[50]["pnl"] = -100
    points[101]["pnl"] = 90
    points[102]["pnl"] = -80
    points[1500]["pnl"] = 100
    sampled = sample_curve(points, limit=20)
    assert {0, 50, 101, 102, 1500, 1999} <= {p["ts"] for p in sampled}
    assert len(sampled) <= 20


def test_fixed_failure_is_null_and_initial_capital_is_source_specific(tmp_path):
    rows = ledger([-1, 2], source="legacy", sizing="fixed", capital="100")
    path = tmp_path / "accounts.ndjson"
    write_rows(path, rows)
    observer = PaperAnalyticsObserver(path, "legacy")
    observer.refresh()
    data = observer.query(rows[0]["accountId"])
    assert data["metrics"]["failures"] is None
    assert data["metrics"]["failureConcept"] == "none"
    assert data['risk'] is None
    assert data["metrics"]["initialCapital"] == 100
    assert data["metrics"]["roiPct"] == 1
    assert data["metrics"]["maxDrawdownPct"] == 1
    assert observer.query(filters=[dict(field="failures", op="eq", value=0)])["total"] == 0


def test_historical_and_stopped_failure_times_come_from_original_events(tmp_path):
    rows = ledger([-1])
    rows[-1]["account"].update(capLossCycles=1, failureStopped=True,
        failureStoppedAtUs=rows[-1]["atUs"], stopReason="11档失败")
    path = tmp_path / "accounts.ndjson"
    write_rows(path, rows)
    observer = PaperAnalyticsObserver(path, "inventory")
    observer.refresh()
    data = observer.query(rows[0]["accountId"])
    assert data["metrics"]["balanceStatus"] == "failure_stopped"
    assert data["metrics"]["failures"] == 1
    assert data["failures"][0]["atUs"] == rows[-1]["atUs"]
    assert data["rounds"][0]["kind"] == "failure"


def test_incremental_reader_waits_for_complete_record_caches_and_rejects_source_replacement(tmp_path):
    rows = ledger([-1, 2])
    path = tmp_path / "accounts.ndjson"
    initial = "".join(json.dumps(row) + "\n" for row in rows[:-1]).encode()
    final = (json.dumps(rows[-1]) + "\n").encode()
    path.write_bytes(initial + final[:25])
    observer = PaperAnalyticsObserver(path, "inventory")
    observer.refresh()
    assert observer.offset == len(initial)
    key = rows[0]["accountId"]
    one = observer.index.derived(key)
    assert observer.index.derived(key) is one
    with path.open("ab") as stream:
        stream.write(final[25:])
    observer.refresh()
    assert observer.query(key)["metrics"]["settledTrades"] == 2
    assert observer.index.derived(key) is not one
    replacement = tmp_path / "replacement.ndjson"
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    observer.refresh()
    assert observer.status == "error" and "替换" in observer.error
    assert observer.query(key)["metrics"]["pnl"] == 1


@pytest.mark.parametrize("filters", [
    [{"field": "pnl", "op": "gte", "value": "NaN"}],
    [{"field": "unknown", "op": "gte", "value": 0}],
    [{"field": "balanceStatus", "op": "gte", "value": "active"}],
])
def test_rejects_invalid_numeric_or_status_filters(filters):
    with pytest.raises(ValueError):
        filter_rows([], filters)


def test_pending_fill_is_locked_capital_and_never_a_realized_loss():
    rows = ledger([-1])[:-1]
    index = PaperLedgerIndex("inventory")
    for row in rows:
        index.consume(row)
    data = index.derived(rows[0]["accountId"])
    assert data["metrics"]["pnl"] == data["metrics"]["maxDrawdown"] == 0
    assert data["metrics"]["lockedCost"] == 1
    assert data["metrics"]["pendingTrades"] == 1
    assert data["lossRunSummary"]["total"] == 0


def test_legacy_gap_checkpoints_are_uncertain_evidence_and_never_reset_real_loss_runs():
    rows = ledger([-1, -2, -3], source="legacy")
    index = PaperLedgerIndex("legacy")
    for row in rows:
        index.consume(row)
        if row["type"] == "SETTLED" and row["marketId"] == "m0":
            index.consume(dict(type="COVERAGE", atUs=row["atUs"] + 1,
                               coverage=dict(missedDecisionSeconds=0)))
        if row["type"] == "SETTLED" and row["marketId"] == "m1":
            index.consume(dict(type="COVERAGE", atUs=row["atUs"] + 1,
                               coverage=dict(missedDecisionSeconds=15)))
    data = index.derived(rows[0]["accountId"])
    assert data["metrics"]["maxLossStreak"] == 3
    assert not data["metrics"]["gapCoverageComplete"]
    assert not data["lossRuns"][0]["crossesGap"]
    assert data["lossRuns"][0]["possibleGap"]
    assert index.gap_evidence[0]["exact"] is False


def test_http_routes_resolve_only_registered_sources_and_use_current_batch_rules_without_starting_service(tmp_path, monkeypatch):
    from urllib.parse import urlencode
    from arb_research.live import dashboard
    from arb_research.live.candidates.inventory import REGISTRY

    class FakeHTTPServer:
        def __init__(self, address, handler):
            self.server_address = address
            self.handler = handler
        def serve_forever(self):
            pass
        def shutdown(self):
            pass
        def server_close(self):
            pass
    monkeypatch.setattr(dashboard, "LocalHTTPServer", FakeHTTPServer)
    monkeypatch.setattr(dashboard.PaperAnalyticsObserver, "start", lambda self, **kwargs: None)
    monkeypatch.delenv("ARB_WEB_READY_FILE", raising=False)
    rows = ledger([-1, 2], source="legacy", sizing="fixed", capital="100")
    legacy = tmp_path / "legacy.ndjson"
    batch = tmp_path / "batch.ndjson"
    write_rows(legacy, rows)
    write_rows(batch, ledger([3]))
    definition = deepcopy(REGISTRY["strategies"][0])
    definition.update(id="CUSTOM", name="独立批次规则")
    state = dict(candidates=dict(accounts=[dict(id=rows[0]["accountId"], name="旧账户名称",
        batchId="existing-legacy", definitionVersion="legacy-fixture", feeModelVersion="frozen-0.07")]),
        paperBatches=dict(batches=[dict(batchId="batch-a", definitionVersion="custom-v1", fingerprint="batch-fp",
                                      definitions=[definition], accounts=[])]))
    server = dashboard.DashboardServer(lambda: state, port=0, legacy_journal=legacy,
        inventory_journal=tmp_path / "absent.ndjson", paper_journals={"batch-a": batch})
    for reader in server.paper_analytics.values():
        reader.refresh()
    try:
        server.start()
        def get(path):
            handler = server._server.handler.__new__(server._server.handler)
            handler.path = path
            result = {}
            def send(body, content_type, status=200):
                result.update(body=json.loads(body), status=status)
            handler._send = send
            handler.do_GET()
            return result
        response = get("/api/paper-analytics?" + urlencode(dict(source="legacy", accountId=rows[0]["accountId"])))
        assert response["status"] == 200
        assert response["body"]["metrics"]["pnl"] == 1
        assert response["body"]["metrics"]["name"] == "旧账户名称"
        assert response["body"]["metrics"]["definitionVersion"] == "legacy-fixture"
        assert get("/api/paper-analytics?source=batch-a")["body"]["rows"][0]["pnl"] == 3
        assert get("/api/paper-analytics?source=../../etc/passwd")["status"] == 404
        assert get("/api/paper-analytics?source=legacy&page=invalid")["status"] == 400
        book = get("/api/inventory-rules?source=batch-a")["body"]
        assert set(book["rules"]) == {"CUSTOM"}
        assert book["rules"]["CUSTOM"]["name"] == "独立批次规则"
        assert book["fingerprint"] == "batch-fp"
        assert get("/api/inventory-rules?source=missing")["status"] == 404
        assert server.partners.thread is None
    finally:
        server.stop()
