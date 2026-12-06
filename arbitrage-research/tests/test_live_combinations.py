"""Loss compensation, sparse participation, exact settlement timing and replay."""
from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arb_research.live.combinations import CombinationIndex, CombinationObserver


DEFINITIONS = [dict(id=key, name=f"策略{key}") for key in ("A", "B", "C")]


def fill(rule, market, *, side="UP", cost="1", quantity="2", at=10, sizing="martin11"):
    position = dict(executionUs=at, market=dict(endUs=at + 5))
    account = dict(rule=rule, sizing=sizing, position=position, pnl="0")
    return dict(type="FILLED", atUs=at, fingerprint="fixture", accountId=f"{rule}:{sizing}",
                account=account, marketId=market, side=side, cost=cost, fee=".01", quantity=quantity)


def settle(order, *, winner="UP", at=30):
    won = order["side"] == winner
    pnl = (D(order["quantity"]) if won else D(0)) - D(order["cost"])
    account = dict(order["account"], position=None, pnl=str(pnl))
    return {**order, "account": account, "type": "SETTLED", "atUs": at,
            "winner": winner, "won": won, "pnl": str(pnl)}


def pair(index, name="A~B", sizing="martin11"):
    return next(r for r in index.rows() if r["id"] == name and r["sizing"] == sizing)


def test_actual_dollar_compensation_not_just_one_win_one_loss():
    index = CombinationIndex(DEFINITIONS)
    a = fill("A", "m", side="DOWN", cost="8", quantity="16")
    b = fill("B", "m", side="UP", cost="2", quantity="4", at=11)
    for row in (a, b, settle(a), settle(b)):
        index.consume(row)
    r = pair(index)
    assert r["pnl"] == -6 and r["aOffset"] == 2 and r["offsetRate"] == .25
    assert r["oppositeMarkets"] == r["aLostBWon"] == 1
    assert r["pairedNetPnl"] == 0 and r["matchedQuantity"] == 4
    assert r["maxLockedCost"] == 10
    assert r["maxMarketLoss"] == r["maxNetLoss"] == r["currentDrawdown"] == 6
    assert r["returnRate"] == pytest.approx(-6 / 4094)


def test_only_b_is_opportunity_complement_not_opposite_hedge():
    index = CombinationIndex(DEFINITIONS)
    b = fill("B", "m", cost=".8", quantity="2")
    index.consume(b)
    r = pair(index)
    assert r["pendingMarkets"] == r["onlyBMarkets"] == 1
    assert r["onlyBPnl"] == 0 and r["offsetRate"] is None
    index.consume(settle(b))
    r = pair(index)
    assert r["onlyBPnl"] == pytest.approx(1.2)
    assert r["exclusivePnl"] == pytest.approx(1.2)
    assert r["oppositeMarkets"] == r["legAMarkets"] == r["pendingMarkets"] == 0


def test_second_fill_reclassifies_exclusive_without_double_counting():
    index = CombinationIndex(DEFINITIONS)
    a, b = fill("A", "m"), fill("B", "m", at=12, side="DOWN")
    index.consume(a)
    assert pair(index)["onlyAMarkets"] == 1
    index.consume(b)
    r = pair(index)
    assert r["markets"] == r["bothMarkets"] == r["oppositeMarkets"] == 1
    assert r["onlyAMarkets"] == r["onlyBMarkets"] == 0
    index.consume(settle(a))
    r = pair(index)
    assert r["pendingMarkets"] == 1 and r["aWonBLost"] == 0
    index.consume(settle(b))
    assert pair(index)["aWonBLost"] == 1


def test_same_side_both_lose_is_not_compensation():
    index = CombinationIndex(DEFINITIONS)
    a, b = fill("A", "m"), fill("B", "m", cost="4", quantity="8")
    for row in (a, b, settle(a, winner="DOWN"), settle(b, winner="DOWN")):
        index.consume(row)
    r = pair(index)
    assert r["sameSideMarkets"] == r["bothLost"] == 1
    assert r["oppositeMarkets"] == r["offsetAmount"] == 0
    assert r["pnl"] == -5


def test_same_market_without_time_overlap_is_separate():
    index = CombinationIndex(DEFINITIONS)
    a = fill("A", "m", at=10)
    b = fill("B", "m", side="DOWN", at=40)
    for row in (a, settle(a, at=30), b, settle(b, at=50)):
        index.consume(row)
    r = pair(index)
    assert r["bothMarkets"] == r["nonOverlapMarkets"] == 1
    assert r["oppositeMarkets"] == r["offsetAmount"] == 0


@pytest.mark.parametrize("split_read", [False, True])
def test_simultaneous_settlement_cannot_invent_drawdown(split_read):
    index = CombinationIndex(DEFINITIONS)
    a, b = fill("A", "m", cost="8", quantity="16"), fill("B", "m", side="DOWN", cost="8", quantity="16")
    index.consume(a)
    index.consume(b)
    index.consume(settle(a, winner="DOWN", at=30))
    if split_read:
        index.rows()
    index.consume(settle(b, winner="DOWN", at=30))
    assert pair(index)["pnl"] == pair(index)["maxDrawdown"] == 0
    assert pair(index)["maxNetLoss"] == pair(index)["maxMarketLoss"] == pair(index)["currentDrawdown"] == 0
    detail = index.detail("martin11", "A", "B")
    assert detail["maxDrawdown"] == 0 and len(detail["curve"]) == 1
    assert detail["maxNetLoss"] == detail["maxMarketLoss"] == detail["currentDrawdown"] == 0


def test_separate_settlement_times_do_count_temporary_drawdown():
    index = CombinationIndex(DEFINITIONS)
    a, b = fill("A", "m", cost="8", quantity="16"), fill("B", "m", side="DOWN", cost="8", quantity="16")
    for row in (a, b, settle(a, winner="DOWN", at=30), settle(b, winner="DOWN", at=40)):
        index.consume(row)
    assert pair(index)["maxDrawdown"] == 8
    detail = index.detail("martin11", "A", "B")
    assert detail["maxDrawdown"] == detail["maxNetLoss"] == 8
    assert detail["maxMarketLoss"] == detail["currentDrawdown"] == 0
    assert pair(index)["maxNetLoss"] == 8
    assert pair(index)["maxMarketLoss"] == pair(index)["currentDrawdown"] == 0


@pytest.mark.parametrize("outcomes,expected", [
    ([10, -7], dict(pnl=3, currentDrawdown=7, maxDrawdown=7, maxNetLoss=0, maxMarketLoss=7)),
    ([-5, 15, -7], dict(pnl=3, currentDrawdown=7, maxDrawdown=7, maxNetLoss=5, maxMarketLoss=7)),
    ([-5, 15, -7, 9], dict(pnl=12, currentDrawdown=0, maxDrawdown=7, maxNetLoss=5, maxMarketLoss=7)),
])
def test_realized_return_drawdown_and_losses_are_distinct(outcomes, expected):
    index = CombinationIndex(DEFINITIONS)
    for i, amount in enumerate(outcomes):
        cost = D(-amount if amount < 0 else 1)
        quantity = 2 * cost if amount < 0 else cost + amount
        a = fill("A", f"m{i}", cost=str(cost), quantity=str(quantity), at=10 + i * 30)
        index.consume(a)
        index.consume(settle(a, winner="DOWN" if amount < 0 else "UP", at=30 + i * 30))
    for result in (pair(index), index.detail("martin11", "A", "B")):
        for key, value in expected.items():
            assert result[key] == value
        assert result["capital"] == 4094
        assert result["returnRate"] == pytest.approx(expected["pnl"] / 4094)


def test_pending_peer_is_not_a_final_market_loss_and_late_fill_removes_old_maximum():
    index = CombinationIndex(DEFINITIONS)
    # Equal-sized losses need counts: removing one must preserve the other.
    orders = [fill("A", f"m{i}", cost="8", quantity="16", at=10 + i * 40) for i in range(2)]
    for a in orders:
        index.consume(a)
        index.consume(settle(a, winner="DOWN", at=a["atUs"] + 20))
    assert pair(index)["maxMarketLoss"] == 8
    for i in range(2):
        b = fill("B", f"m{i}", side="DOWN", cost="8", quantity="16", at=90 + i * 40)
        index.consume(b)
        expected = 8 if i == 0 else 0
        assert pair(index)["maxMarketLoss"] == expected
        assert index.detail("martin11", "A", "B")["maxMarketLoss"] == expected
        index.consume(settle(b, winner="DOWN", at=b["atUs"] + 20))
    r = pair(index)
    assert r["maxMarketLoss"] == 0 and r["maxNetLoss"] == 16
    assert r["pnl"] == r["currentDrawdown"] == r["returnRate"] == 0


def test_loss_metrics_use_all_markets_and_since_range_has_its_own_peak_and_trough():
    index = CombinationIndex(DEFINITIONS)
    for i in range(70):
        a = fill("A", f"m{i}", cost="10" if i == 0 else "1", at=10 + i * 30)
        index.consume(a)
        index.consume(settle(a, winner="DOWN" if i == 0 else "UP", at=30 + i * 30))
    all_data = index.detail("martin11", "A", "B")
    new_data = index.detail("martin11", "A", "B", since=40)
    assert len(all_data["markets"]) == 50 and all_data["marketCount"] == 70
    assert all_data["maxMarketLoss"] == all_data["maxNetLoss"] == all_data["maxDrawdown"] == 10
    assert all_data["currentDrawdown"] == 0 and all_data["pnl"] == 59
    assert new_data["maxMarketLoss"] == new_data["maxNetLoss"] == new_data["maxDrawdown"] == 0
    assert new_data["currentDrawdown"] == 0 and new_data["pnl"] == 69
    assert new_data["returnRate"] == pytest.approx(69 / 4094)
    assert new_data["capital"] == 4094


def test_fixed_and_martingale_are_isolated_and_all_pairs_exist():
    definitions = [dict(id=f"S{i}", name=f"策略{i}") for i in range(81)]
    index = CombinationIndex(definitions)
    assert len(index.pairs) == 6480
    index = CombinationIndex(DEFINITIONS)
    f = fill("A", "m", sizing="fixed")
    for row in (f, settle(f)):
        index.consume(row)
    assert pair(index, sizing="fixed")["pnl"] == 1
    assert pair(index)["pnl"] == 0
    assert pair(index, "A~C", "fixed")["pnl"] == 1
    assert pair(index, "B~C", "fixed")["pnl"] == 0


def test_since_filters_new_entries_not_later_settlements_of_old_holdings():
    index = CombinationIndex(DEFINITIONS)
    a, b = fill("A", "old", at=10), fill("B", "new", at=40)
    for row in (a, settle(a, at=50), b, settle(b, at=60)):
        index.consume(row)
    d = index.detail("martin11", "A", "B", since=30)
    assert d["marketCount"] == 1 and d["markets"][0]["marketId"] == "new"
    assert d["pnl"] == 1


def test_repeated_fill_and_settlement_are_idempotent():
    index = CombinationIndex(DEFINITIONS)
    a = fill("A", "m")
    closed = settle(a)
    for row in (a, deepcopy(a), closed, deepcopy(closed)):
        index.consume(row)
    assert pair(index)["markets"] == 1 and pair(index)["pnl"] == 1
    assert index.fills == index.settlements == 1
    with pytest.raises(ValueError, match="重复成交"):
        index.consume({**a, "quantity": "3"})


def test_reject_bad_outcome_amount_and_fingerprint():
    index = CombinationIndex(DEFINITIONS)
    a = fill("A", "m")
    index.consume(a)
    with pytest.raises(ValueError, match="金额"):
        index.consume({**settle(a), "pnl": "999"})
    with pytest.raises(ValueError, match="指纹"):
        index.consume({**settle(a), "fingerprint": "other"})


def test_expected_rule_fingerprint_is_checked_before_replay():
    index = CombinationIndex(DEFINITIONS, expected_fingerprint="expected")
    with pytest.raises(ValueError, match="指纹"):
        index.consume(fill("A", "m"))
    assert index.events == index.fills == 0


def test_loss_denominator_includes_losses_without_a_hedge():
    index = CombinationIndex(DEFINITIONS)
    a = fill("A", "hedged", side="DOWN", cost="8", quantity="16")
    b = fill("B", "hedged", side="UP", cost="2", quantity="4")
    unhedged = fill("A", "alone", side="DOWN", cost="4", quantity="8", at=40)
    for row in (a, b, settle(a), settle(b), unhedged, settle(unhedged, at=60)):
        index.consume(row)
    r = pair(index)
    assert r["offsetAmount"] == 2 and r["aLoss"] == 12
    assert r["offsetRate"] == pytest.approx(2 / 12)


def test_event_rebuilds_only_pairs_containing_its_strategy():
    index = CombinationIndex(DEFINITIONS)
    before = {r["id"]: r for r in index.rows() if r["sizing"] == "martin11"}
    index.consume(fill("C", "m"))
    after = {r["id"]: r for r in index.rows() if r["sizing"] == "martin11"}
    assert before["A~B"] is after["A~B"]
    assert before["A~C"] is not after["A~C"]


def test_reader_handles_partial_append_replays_and_never_writes_source(tmp_path):
    journal = tmp_path / "accounts.ndjson"
    a = fill("A", "m")
    first = (json.dumps(a) + "\n").encode()
    second = (json.dumps(settle(a)) + "\n").encode()
    journal.write_bytes(first + second[:20])
    observer = CombinationObserver(journal, DEFINITIONS)
    observer.refresh()
    assert observer.offset == len(first) and observer.index.settlements == 0
    with journal.open("ab") as stream:
        stream.write(second[20:])
    original = journal.read_bytes()
    observer.refresh()
    observer.refresh()
    assert observer.index.settlements == 1
    assert observer.query(mode="all")["total"] == 3
    restarted = CombinationObserver(journal, DEFINITIONS)
    restarted.refresh()
    assert observer.query(mode="all")["rows"] == restarted.query(mode="all")["rows"]
    assert journal.read_bytes() == original


def test_query_filters_sorts_favorites_paginates_and_protects_unknown_pairs(tmp_path):
    journal = tmp_path / "accounts.ndjson"
    a, b = fill("A", "m"), fill("B", "m", side="DOWN")
    c = fill("C", "other", cost="3", quantity="6", at=20)
    rows = (a, b, c, settle(a), settle(b), settle(c))
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows))
    observer = CombinationObserver(journal, DEFINITIONS)
    observer.refresh()
    assert observer.query(mode="reverse")["total"] == 1
    assert observer.query(mode="exclusive")["total"] == 2
    assert observer.query(mode="all", rule="A", peer="C")["rows"][0]["id"] == "A~C"
    assert observer.query(mode="all", rule="A", peer="A")["total"] == 0
    assert observer.query(mode="all", favorites=set())["total"] == 0
    assert observer.query(mode="all", favorites={"A~B"})["total"] == 1
    assert len(observer.query(mode="all", limit=1, offset=1)["rows"]) == 1
    assert observer.query(mode="all", search="策略C")["total"] == 2
    assert observer.query(pair="B~A")["pair"]["id"] == "A~B"
    for sort in ("currentDrawdown", "maxDrawdown", "maxMarketLoss", "maxNetLoss"):
        values = [r[sort] for r in observer.query(mode="all", sort=sort)["rows"]]
        assert values == sorted(values)
    for kwargs in (dict(pair="unknown"), dict(sort="unknown"), dict(sizing="other")):
        with pytest.raises(ValueError):
            observer.query(**kwargs)


def test_truncated_source_is_reported_without_replacing_old_totals(tmp_path):
    journal = tmp_path / "accounts.ndjson"
    a = fill("A", "m")
    journal.write_text(json.dumps(a) + "\n")
    observer = CombinationObserver(journal, DEFINITIONS)
    observer.refresh()
    old = observer.query(mode="all")["rows"]
    journal.write_text("")
    observer.refresh()
    assert observer.query(mode="all")["meta"]["status"] == "error"
    assert observer.query(mode="all")["rows"] == old


def test_numeric_and_filters_apply_to_entire_population_before_jump_pagination(tmp_path):
    observer = CombinationObserver(tmp_path / "absent.ndjson", DEFINITIONS)
    for i, row in enumerate(row for row in observer.snapshot if row["sizing"] == "martin11"):
        row.update(pnl=i + 1, maxDrawdown=i, roiPct=i / 10)
    filters = [dict(field="pnl", op="gte", value=2), dict(field="maxDrawdown", op="lte", value=2)]
    first = observer.query(mode="all", filters=filters, page=1, page_size=1, sort="pnl")
    second = observer.query(mode="all", filters=filters, page=2, page_size=1, sort="pnl")
    assert first["total"] == second["total"] == 2
    assert first["totalPages"] == second["totalPages"] == 2
    assert first["rows"][0]["pnl"] == 3 and second["rows"][0]["pnl"] == 2
    assert observer.query(mode="all", filters=filters, page=99, page_size=1)["page"] == 2


def test_pair_loss_runs_and_leg_failure_details_use_full_ledger_not_recent_market_page():
    index = CombinationIndex(DEFINITIONS)
    for i in range(65):
        a = fill("A", f"m{i}", at=10 + i * 30)
        index.consume(a)
        if i == 30:
            index.consume(dict(type="DATA_GAP", atUs=a["atUs"] + 1, fingerprint="fixture", account=a["account"]))
        closed = settle(a, winner="DOWN", at=a["atUs"] + 10)
        if i == 64:
            closed["account"].update(capLossCycles=1, failureStopped=True,
                failureStoppedAtUs=closed["atUs"], stopReason="11档失败")
        index.consume(closed)
    result = index.detail("martin11", "A", "B", market_page=2, market_page_size=10, curve_limit=20)
    assert result["marketCount"] == result["marketsPage"]["total"] == 65
    assert len(result["markets"]) == 10 and result["marketsPage"]["page"] == 2
    assert result["lossRuns"][0]["length"] == 65
    assert result["lossRuns"][0]["crossesGap"] and result["lossRuns"][0]["open"]
    assert result["netMaxLossStreak"] == 65
    assert result["perLeg"][0]["lossRunSummary"]["maxLength"] == 65
    assert result["perLeg"][0]["failureEvents"][0]["atUs"] == closed["atUs"]
    assert result["perLeg"][0]["metrics"]["balanceStatus"] == "failure_stopped"
    assert result["maxDrawdown"] == 65
    assert len(result["curve"]) <= 20


def test_zero_net_settlement_remains_the_peak_time_for_later_drawdown():
    index = CombinationIndex(DEFINITIONS)
    a, b = fill("A", "first"), fill("B", "first", side="DOWN", at=11)
    later = fill("A", "second", at=40)
    for row in (a, b, settle(a, at=30), settle(b, at=30), later, settle(later, winner="DOWN", at=60)):
        index.consume(row)
    detail = index.detail("martin11", "A", "B")
    assert detail["maxDrawdownEvent"] == dict(startTs=30, endTs=60, lossU=1)
