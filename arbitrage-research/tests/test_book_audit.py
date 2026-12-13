from decimal import Decimal as D
import gzip
import hashlib
import json
from pathlib import Path

import pytest

from arb_research.live.book_audit import audit
from arb_research.live.book_audit_io import InputFile, rows
from arb_research.live.candidates.engine import buy_budget, FINGERPRINT


T = 1_800_000_000_000_000


def write_rows(path, records, compress=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = "".join(json.dumps(row)+"\n" for row in records).encode()
    path.write_bytes(gzip.compress(raw) if compress else raw)


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def fixture_logs(root, sampled=False, missing_frame=False, source_price=".45", fingerprint=FINGERPRINT):
    policy = dict(priceChangeIntervalMs=100 if sampled else 0, bookIntervalMs=1000 if sampled else 0)
    write_rows(root/"sessions"/"sessions.ndjson", [dict(receivedTimeUs=str(T), payload=dict(rawPolicy=policy))])
    def book(at, source, price, sequence):
        return dict(receivedTimeUs=str(at), marketId="m", connectionId="c", receiveSequence=sequence,
                    monitorSessionStartedUs=str(T), message=dict(event_type="book", timestamp=str(source//1000),
                    asset_id="u", asks=[dict(price=price, size="100")], bids=[]))
    records = [book(T+1000, T, ".40", 1), book(T+3000, T-1000, source_price, 3 if missing_frame else 2)]
    write_rows(root/"raw"/"part.ndjson.gz", records, compress=True)
    fill = buy_budget([[source_price, "100"]], D(1), D(".50"))
    account = dict(cash=str(D(100)-D(fill["cost"])), pnl="0", fees=fill["fee"], spent=fill["cost"],
                   netCap=False, position=dict(decisionUs=T+2000, dueUs=T+2300, executionUs=T+4000,
                       budget="1", cap=".50", market=dict(marketId="m", tokenByOutcome={"UP": "u"}),
                       executionBook=dict(sourceUs=T-1000, receivedUs=T+3000)))
    actual = dict(type="FILLED", atUs=T+4000, accountId="v1:S1:fixed", fingerprint=fingerprint,
                  marketId="m", side="UP", account=account, **fill)
    write_rows(root/"candidates"/"v1"/"accounts.ndjson", [actual])
    return actual


def hashes(root):
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


def test_complete_raw_replays_actual_fill_and_computes_conditional_execution_cash_delta(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    actual = fixture_logs(root)
    before = hashes(root)
    result = audit(root, out, progress=lambda ignored: None)
    assert before == hashes(root)
    assert result["frozenPrefixesUnchanged"]
    assert result["counters"]["outOfOrderTokenEvents"] == 1
    assert result["intersections"] == 1
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "已验证执行变化"
    assert check["oldReplayMatchesActualFill"]
    assert D(check["observedRawOldExecution"]["fill"]["vwap"]) == D(".45")
    assert D(check["observedRawGuardedExecution"]["fill"]["vwap"]) == D(".40")
    corrected = buy_budget([[".40", "100"]], D(1), D(".50"))
    assert D(check["conditionalAccountDelta"]["cashDelta"]) == D(actual["cost"])-D(corrected["cost"])
    assert "无法判定" in check["strategyReplayStatus"]


@pytest.mark.parametrize("options,reason", [
    ({"sampled": True}, "raw_book_or_price_change_stream_was_sampled"),
    ({"missing_frame": True}, "raw_receive_sequence_gap_or_duplicate"),
    ({"fingerprint": "unknown"}, "unsupported_account_rule_fingerprint"),
])
def test_missing_coverage_or_model_never_claims_no_impact(tmp_path, options, reason):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root, **options)
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"
    assert reason in check["coverageReasons"]
    assert "conditionalAccountDelta" not in check


def test_old_fill_must_match_before_verified_counterfactual(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"candidates"/"v1"/"accounts.ndjson"
    row, = read_rows(path)
    row["cost"] = "0.01"
    write_rows(path, [row])
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"
    assert not check["oldReplayMatchesActualFill"]


def test_plain_partial_tail_is_ignored_and_input_directory_is_unchanged(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"signals"/"active.ndjson"
    path.parent.mkdir()
    path.write_bytes(b'{"unfinished":')
    before = hashes(root)
    result = audit(root, out, progress=lambda ignored: None)
    assert before == hashes(root)
    assert "incomplete_tail" in result["inputReadProblems"]
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"


def test_active_gzip_complete_rows_survive_missing_trailer(tmp_path):
    path = tmp_path/"active.ndjson.gz"
    path.write_bytes(gzip.compress(b'{"a":1}\n{"a":2}\n')[:-8])
    stat = path.stat()
    item = InputFile(path, "raw", stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino)
    problems = []
    result = list(rows(item, problems.append))
    assert [row for line, row in result] == [{"a": 1}, {"a": 2}]
    assert problems[0]["code"] == "incomplete_or_invalid_stream"


def test_output_must_be_new_and_outside_input(tmp_path):
    root = tmp_path/"data"
    fixture_logs(root)
    with pytest.raises(ValueError, match="outside"):
        audit(root, root/"report")
    with pytest.raises(ValueError, match="new directory"):
        audit(root, tmp_path)


def test_untraded_registered_accounts_are_undetermined(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"candidates"/"inventory-v1"/"accounts.ndjson"
    write_rows(path, [dict(type="ACCOUNT_STARTED", atUs=T, accountId="untraded", account={})])
    audit(root, out, progress=lambda ignored: None)
    accounts = {row["strategyId"]: row for row in read_rows(out/"strategies.ndjson")}
    assert accounts["untraded"]["recordedFills"] == 0
    assert "无法判定" in accounts["untraded"]["strategyReplayStatus"]


def test_plain_and_compressed_archive_copies_do_not_duplicate_events_or_fills(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    compressed = root/"raw"/"part.ndjson.gz"
    compressed.with_suffix("").write_bytes(gzip.decompress(compressed.read_bytes()))
    account = root/"candidates"/"v1"/"accounts.ndjson"
    account.with_suffix(".ndjson.gz").write_bytes(gzip.compress(account.read_bytes()))
    result = audit(root, out, progress=lambda ignored: None)
    assert result["counters"]["outOfOrderTokenEvents"] == 1
    assert result["scannedRows"]["deduplicatedRecords"] == 3
    assert len(read_rows(out/"execution_checks.ndjson")) == 1


def test_changed_prefix_invalidates_every_execution_verdict(tmp_path, monkeypatch):
    from arb_research.live import book_audit
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    original = book_audit.check_input
    def changed(item, before):
        value = original(item, before)
        if item.stream == "raw":
            value["status"] = "prefix_changed"
        return value
    monkeypatch.setattr(book_audit, "check_input", changed)
    result = audit(root, out, progress=lambda ignored: None)
    assert not result["verificationValid"]
    assert result["counters"]["verifiedExecutionChanged"] == 0
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"
    assert "conditionalAccountDelta" not in check
    assert "input_prefix_changed_during_audit" in check["coverageReasons"]


def test_snapshot_reader_does_not_consume_concurrent_appends(tmp_path):
    path = tmp_path/"active.ndjson"
    path.write_bytes(b'{"a":1}\n')
    stat = path.stat()
    item = InputFile(path, "raw", stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino)
    with path.open("ab") as target:
        target.write(b'{"a":2}\n')
    problems = []
    assert [row for line, row in rows(item, problems.append)] == [{"a": 1}]
    assert not problems


def test_batch_accounts_discovered_and_manifest_validates_frozen_execution_model(tmp_path):
    from arb_research.live.candidates.governance import EXECUTION_MODEL, FEE_MODEL
    root, out = tmp_path/"data", tmp_path/"report"
    row = fixture_logs(root)
    definition = dict(batchId="batch1", definitionVersion="v1", executionModelVersion=EXECUTION_MODEL,
                      strategies=[dict(id="s", strictCap=False)])
    fingerprint = hashlib.sha256(json.dumps(definition["strategies"], sort_keys=True).encode()).hexdigest()
    row.update(accountId="paper-batch-v1:batch1:s:fixed", fingerprint=fingerprint,
               metadata=dict(executionModelVersion=EXECUTION_MODEL, feeModelVersion=FEE_MODEL))
    folder = root/"candidates"/"batches"/"batch1"
    write_rows(folder/"accounts.ndjson", [row])
    canonical = json.dumps(definition, sort_keys=True, ensure_ascii=False, allow_nan=False)
    (folder/"manifest.json").write_text(json.dumps(dict(definition=definition,
        definitionSha256=hashlib.sha256(canonical.encode()).hexdigest())))
    audit(root, out, progress=lambda ignored: None)
    batch = next(check for check in read_rows(out/"execution_checks.ndjson") if check["family"].startswith("batches/"))
    assert batch["status"] == "已验证执行变化"


def fok_fixture_logs(root, *, corrupt=None, retry=None):
    from arb_research.execution import venue_fok
    row = fixture_logs(root)
    position = row["account"]["position"]
    position["market"].update(conditionId="c")
    metadata = dict(status="ready", marketId="m", conditionId="c", tokenByOutcome={"UP": "u"},
        atUs=T-100_000, rate=".05", exponent="1",
        books=dict(UP=dict(tokenId="u", tickSize=".01", minShares="1")))
    rules = venue_fok.constraints(metadata, position["market"], "UP", position["decisionUs"])
    plan = venue_fok.prepare([[".45", "100"]], "1", ".50", rules)
    fill = venue_fok.fill_fok([[".45", "100"]], plan)
    position.update(strategyCap=".50", executionOrder=plan, executionRules=rules,
        executionMetadata=metadata, executionEvidence=dict(executionMetadataAtUs=T+2500,
            timeSync=dict(status="synced", uncertaintyMs=0)))
    row.update(fill)
    definition = dict(batchId="fok1", definitionVersion="v1", executionProfile=venue_fok.PROFILE,
        executionDelayMs=300, executionModelVersion=f"{venue_fok.PROFILE}-delay300",
        strategies=[dict(id="s", strictCap=False)])
    execution = dict(venue_fok.POLICY, delayMs=300)
    if retry:
        from arb_research.live.candidates.retry_policy import identity
        definition['retryPolicy'] = retry
        execution['retry'] = identity(retry)
    fingerprint = hashlib.sha256(json.dumps(dict(strategies=definition["strategies"],
        execution=execution), sort_keys=True).encode()).hexdigest()
    row.update(accountId="paper-batch-v1:fok1:s:fixed", fingerprint=fingerprint,
        metadata=dict(executionModelVersion=definition["executionModelVersion"],
            executionProfile=venue_fok.PROFILE, executionDelayMs=300, feeModelVersion="market-rate-exponent-v1"))
    if corrupt == "order":
        position.pop("executionOrder")
    elif corrupt == "metadata":
        position.pop("executionMetadata")
    elif corrupt == "shares":
        plan["shares"] = "99"
    elif corrupt == "rules":
        metadata["rate"] = ".07"
    elif corrupt == "future":
        position["executionEvidence"]["executionMetadataAtUs"] = T+5000
    elif corrupt == "manifest":
        definition["executionModelVersion"] = "unsupported"
    folder = root/"candidates"/"batches"/"fok1"
    write_rows(folder/"accounts.ndjson", [row])
    canonical = json.dumps(definition, sort_keys=True, ensure_ascii=False, allow_nan=False)
    (folder/"manifest.json").write_text(json.dumps(dict(definition=definition,
        definitionSha256=hashlib.sha256(canonical.encode()).hexdigest())))
    return row


@pytest.mark.parametrize('retry', [None, 'continuous', 'resume'])
def test_fok_batch_audit_replays_encoded_quantity_and_dynamic_fee_without_changing_originals(tmp_path, retry):
    from arb_research.execution import venue_fok
    root, out = tmp_path/"data", tmp_path/"report"
    actual = fok_fixture_logs(root, retry=retry)
    before = hashes(root)
    audit(root, out, progress=lambda ignored: None)
    assert hashes(root) == before
    check = next(c for c in read_rows(out/"execution_checks.ndjson") if c["family"] == "batches/fok1")
    assert check["status"] == "已验证执行变化" and check["oldReplayMatchesActualFill"]
    plan = actual["account"]["position"]["executionOrder"]
    corrected = venue_fok.fill_fok([[".40", "100"]], plan)
    assert check["observedRawGuardedExecution"]["fill"] == corrected
    assert D(corrected["quantity"]) == D(plan["shares"]) != D(plan["quote"]["quantity"])
    assert D(check["conditionalAccountDelta"]["cashDelta"]) == D(actual["cost"])-D(corrected["cost"])


@pytest.mark.parametrize("corrupt,reason", [
    ("order", "fok_order_or_metadata_evidence_missing"),
    ("metadata", "fok_order_or_metadata_evidence_missing"),
    ("shares", "fok_order_or_metadata_evidence_invalid"),
    ("rules", "fok_order_or_metadata_evidence_invalid"),
    ("future", "fok_order_or_metadata_evidence_invalid"),
    ("manifest", "batch_execution_model_or_manifest_unverified"),
])
def test_fok_batch_audit_missing_or_inconsistent_evidence_never_falls_back_to_fixed_fee(tmp_path, corrupt, reason):
    root, out = tmp_path/"data", tmp_path/"report"
    fok_fixture_logs(root, corrupt=corrupt)
    audit(root, out, progress=lambda ignored: None)
    check = next(c for c in read_rows(out/"execution_checks.ndjson") if c["family"] == "batches/fok1")
    assert check["status"] == "无法判定" and reason in check["coverageReasons"]
    assert "conditionalAccountDelta" not in check


def test_unknown_connection_boundary_remains_undetermined(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    for row in raw:
        del row["connectionId"]
    write_rows(path, raw, compress=True)
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"
    assert "missing_explicit_connection_boundaries" in check["coverageReasons"]


def test_source_timestamp_regression_with_identical_execution_is_scoped_to_that_order(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root, source_price=".40")
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "已验证该单执行一致"
    assert "无法判定" in check["strategyReplayStatus"]
    assert D(check["conditionalAccountDelta"]["cashDelta"]) == 0


def test_counterfactual_insufficient_depth_reverses_only_conditional_buy_cash(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    actual = fixture_logs(root)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    raw[0]["message"]["asks"][0]["size"] = ".01"
    write_rows(path, raw, compress=True)
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "已验证执行变化"
    assert not check["observedRawGuardedExecution"]["fillable"]
    assert D(check["conditionalAccountDelta"]["cashDelta"]) == D(actual["cost"])


def test_connection_start_cannot_be_guessed_from_a_midstream_full_snapshot(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    for row in raw:
        row["receiveSequence"] += 100
    write_rows(path, raw, compress=True)
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"
    assert "connection_start_not_captured" in check["coverageReasons"]


def test_beijing_date_range_keeps_previous_utc_partition_and_warmup(tmp_path):
    from arb_research.live.book_audit import _date_us
    assert _date_us("2026-11-01") == _date_us("2026-10-31T16:00:00Z")
    assert _date_us("2026-11-01", True) == _date_us("2026-11-01T16:00:00Z")
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    # T is 2027-01-15 UTC; derive the user's Beijing date without assuming it.
    from datetime import datetime
    from zoneinfo import ZoneInfo
    date = datetime.fromtimestamp(T/1_000_000, ZoneInfo("Asia/Shanghai")).date().isoformat()
    result = audit(root, out, start=date, end=date, progress=lambda ignored: None)
    assert result["counters"]["outOfOrderTokenEvents"] == 1


def test_symlink_candidate_tree_is_never_followed(tmp_path):
    from arb_research.live.book_audit_io import discover
    root = tmp_path/"data"
    fixture_logs(root)
    linked_root = tmp_path/"linked"
    linked_root.mkdir()
    try:
        (linked_root/"candidates").symlink_to(root/"candidates", target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links unavailable on this platform")
    assert not discover(linked_root)


def test_sequence_gap_discovered_after_fill_invalidates_earlier_execution(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    later = dict(raw[-1], receivedTimeUs=str(T+10_000), receiveSequence=4,
                 message=dict(event_type="last_trade_price", timestamp=str((T+10_000)//1000)))
    raw.append(later)
    write_rows(path, raw, compress=True)
    audit(root, out, progress=lambda ignored: None)
    check, = read_rows(out/"execution_checks.ndjson")
    assert check["status"] == "无法判定"
    assert "raw_receive_sequence_gap_or_duplicate" in check["coverageReasons"]


def test_observed_rejection_episode_reports_before_after_and_exact_timing_statistics(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    second = dict(raw[-1], receivedTimeUs=str(T+6000), receiveSequence=3,
                  message=dict(raw[-1]["message"], timestamp=str((T-2000)//1000)))
    recovered = dict(raw[0], receivedTimeUs=str(T+8000), receiveSequence=4)
    write_rows(path, raw+[second, recovered], compress=True)
    before = hashes(root)
    result = audit(root, out, progress=lambda ignored: None)
    assert hashes(root) == before
    assert result["schemaVersion"] == 2
    assert result["timingStatistics"]["sourceRegressionUs"] == dict(
        count=2, minUs=1000, maxUs=2000, p50Us=1000, p95Us=2000)
    incidents = read_rows(out/"disorder_incidents.ndjson")
    rejection = next(row for row in incidents if row["incidentType"] == "rejected_update_episode")
    assert rejection["count"] == 2
    assert rejection["maxRegressionUs"] == 2000
    assert rejection["startUs"] == T+3000
    assert rejection["lastRejectUs"] == T+6000
    assert rejection["endUs"] == T+8000
    assert rejection["observedDurationUs"] == 5000
    assert rejection["recoveryObserved"] and not rejection["durationIsLowerBound"]
    assert rejection["beforeAcceptedSourceToReceiveUs"] == 1000
    assert rejection["firstSourceToReceiveUs"] == 4000
    assert rejection["recoverySourceToReceiveUs"] == 8000
    assert result["timingStatistics"]["observedRejectRecoveryUs"]["maxUs"] == 5000
    divergence = next(row for row in incidents if row["incidentType"] == "hypothetical_book_divergence")
    assert divergence["closeReason"] == "books_converged"
    assert divergence["observedDurationUs"] == 5000
    fact, _ = read_rows(out/"out_of_order_facts.ndjson")
    assert fact["sourceToReceiveUs"] == 4000
    assert fact["sincePreviousAcceptedReceiveUs"] == 2000


@pytest.mark.parametrize("ending", ["connection_reset", "observation_ended"])
def test_reset_or_unfinished_observation_does_not_invent_recovery(tmp_path, ending):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root, sampled=True)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    if ending == "connection_reset":
        raw.append(dict(raw[0], receivedTimeUs=str(T+10_000), connectionId="new-c", receiveSequence=1))
        write_rows(path, raw, compress=True)
    result = audit(root, out, progress=lambda ignored: None)
    incidents = read_rows(out/"disorder_incidents.ndjson")
    assert len(incidents) == 2
    for row in incidents:
        assert row["endUs"] is None
        assert row["durationIsLowerBound"] and not row["recoveryObserved"]
        assert row["closeReason"] == ("connection_or_market_reset" if ending == "connection_reset" else ending)
        assert "raw_book_or_price_change_stream_was_sampled" in row["coverageReasons"]
    assert "observedRejectRecoveryUs" not in result["timingStatistics"]
    assert "observedBookDivergenceUs" not in result["timingStatistics"]
    assert result["counters"]["censoredDisorderIncidents"] == 2


def test_receive_minus_source_is_signed_and_does_not_claim_network_latency(tmp_path):
    root, out = tmp_path/"data", tmp_path/"report"
    fixture_logs(root)
    path = root/"raw"/"part.ndjson.gz"
    raw = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
    raw[0]["message"]["timestamp"] = str((T+100_000)//1000)
    write_rows(path, raw, compress=True)
    result = audit(root, out, progress=lambda ignored: None)
    assert result["timingStatistics"]["sourceToReceiveUs"]["minUs"] == -99_000
    assert any("时钟偏差" in item for item in result["limitations"])


def test_missing_source_preserves_guard_without_inventing_previous_message_offset(tmp_path):
    from arb_research.live.book_audit_replay import Replay
    replay = Replay()
    initial = dict(event_type="book", asset_id="u", timestamp=str(T//1000), asks=[], bids=[])
    assert replay.apply(initial, T+1000) == []
    assert replay.apply(dict(initial, timestamp=None), T+2000) == []
    fact, = replay.apply(dict(initial, timestamp=str((T-1000)//1000)), T+3000)
    assert fact["highWaterSourceUs"] == T
    assert fact["previousAcceptedSourceUs"] == 0
    assert fact["previousAcceptedReceivedUs"] == T+2000
