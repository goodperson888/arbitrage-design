"""Synthetic sources only: comparison must never mutate input ledgers."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import zlib

import pytest

from arb_research.live.reconciliation.matcher import compare
from arb_research.live.reconciliation.service import LiveComparisonObserver, _summary
from arb_research.live.reconciliation.sources import PaperJournalReader, read_v2, resolve_v2_path


AT = 1_796_608_800_000_000
MARKET = dict(marketId="numeric-17", slug="btc-updown-5m-1796608800", conditionId="condition-17",
              startUs=AT, endUs=AT + 300_000_000, tokenByOutcome={"UP": "token-up", "DOWN": "token-down"})


def snapshot():
    return dict(bundles={"bundle": dict(strategy=dict(id="rule", name="测试规则"),
                sizing=dict(mode="fixed"), runtime=dict(sourceHash="source-hash"), definitionHash="definition-hash",
                provenance=dict(source="inventory", accountId="account", registryFingerprint="registry"))},
        instances={"instance": dict(id="instance", contentHash="bundle", createdUs=AT - 10,
                                    config=dict(allocation="2047"))},
        orders={"order": dict(id="order", instanceId="instance", market=deepcopy(MARKET), side="UP", status="FILLED",
                  budget="1", comparisonEvidence=dict(decisionUs=AT + 1_000_000, step=0, initialCapital="2047"))},
        fills={"fill": dict(id="fill", orderId="order", status="CONFIRMED", quantity="2", price="0.49", principal="0.98", fee="0.02")},
        positions={"position": dict(id="position", orderId="order", status="RESOLVED", quantity="2", cost="1", fee="0.02", pnl="1")},
        events=[dict(type="LIVE_ENABLED", atUs=AT - 1, details=dict(instanceId="instance"))],
        coverage=dict(complete=True, warnings=[], counts={}))


def paper_events():
    account = dict(id="account", rule="rule", sizing="fixed", step=0, cash="2047")
    pending = dict(market={**MARKET, "marketId": MARKET["slug"]}, side="UP", budget="1", decisionUs=AT + 1_000_000)
    base = dict(accountId="account", fingerprint="registry", _initialCapital="2047")
    return [dict(base, type="ACCOUNT_STARTED", atUs=AT - 20, account=deepcopy(account)),
            dict(base, type="ATTEMPT", atUs=AT + 1_000_000, account=dict(account, pending=pending)),
            dict(base, type="FILLED", atUs=AT + 1_100_000, marketId=MARKET["slug"], side="UP", quantity="2", vwap="0.49", fee="0.02", cost="1",
                 account=dict(account, position=dict(pending, executionUs=AT + 1_100_000))),
            dict(base, type="SETTLED", atUs=AT + 360_000_000, marketId=MARKET["slug"], side="UP", pnl="1", won=True, winner="UP", account=dict(account, step=0))]


def make_db(directory: Path, data=None):
    directory.mkdir()
    path = directory / "live-v2.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE state(id INTEGER PRIMARY KEY,body TEXT); CREATE TABLE events(seq INTEGER PRIMARY KEY,at_us INTEGER,kind TEXT,body TEXT); CREATE TABLE entities(kind TEXT,id TEXT,body BLOB,at_us INTEGER,PRIMARY KEY(kind,id));")
    db.execute("INSERT INTO state VALUES(1,'{}')")
    source = data or snapshot()
    for kind in ("bundles", "instances", "orders", "fills", "positions"):
        for key, value in source[kind].items():
            db.execute("INSERT INTO entities VALUES(?,?,?,?)", (kind, key, b"Z" + zlib.compress(json.dumps(value).encode()), AT))
    for seq, event in enumerate(source["events"], 1):
        db.execute("INSERT INTO events VALUES(?,?,?,?)", (seq, event["atUs"], event["type"], json.dumps(event["details"])))
    db.commit()
    db.close()
    return path


def test_candidate_pair_is_not_claimed_same_decision_and_actual_time_is_unknown():
    rows, _ = compare(snapshot(), {"inventory": paper_events()})
    row, = rows
    assert row["status"] == "matched"
    assert row["match"]["confidence"] == "candidate"
    assert row["match"]["settledComparable"]
    assert row["delta"]["pnl"] == "0"
    assert row["live"]["executionUs"] is None
    assert row["delta"]["executionMs"] is None


def test_shared_id_is_required_for_same_decision_claim():
    live, paper = snapshot(), paper_events()
    live["orders"]["order"]["decisionId"] = "shared"
    for event in paper[1:3]:
        (event["account"].get("pending") or event["account"].get("position"))["decisionId"] = "shared"
    row = compare(live, {"inventory": paper})[0][0]
    assert row["match"]["confidence"] == "decision_id"


def test_unknown_does_not_inherit_resolved_position_profit_or_become_a_loss():
    live = snapshot()
    live["orders"]["order"]["status"] = "UNKNOWN"
    row = compare(live, {"inventory": paper_events()})[0][0]
    assert row["status"] == "pending"
    assert row["live"]["pnl"] is None
    assert not row["match"]["settledComparable"]


def test_budget_mismatch_is_not_an_execution_error_and_suppresses_deltas():
    live = snapshot()
    live["orders"]["order"]["budget"] = "2"
    row = compare(live, {"inventory": paper_events()})[0][0]
    assert row["status"] == "account_mismatch"
    assert not row["match"]["executionComparable"]
    assert all(value is None for value in row["delta"].values())


def test_capital_environment_mismatch_retains_same_budget_observational_deltas():
    live = snapshot()
    live["orders"]["order"]["comparisonEvidence"]["initialCapital"] = "50"
    row = compare(live, {"inventory": paper_events()})[0][0]
    assert row["status"] == "matched"
    assert not row["match"]["accountComparable"]
    assert row["match"]["settledComparable"]
    assert row["delta"]["pnl"] == "0"


def test_two_live_instances_cannot_reuse_one_paper_trade():
    live = snapshot()
    live["instances"]["second"] = dict(live["instances"]["instance"], id="second")
    live["orders"]["second-order"] = dict(live["orders"]["order"], id="second-order", instanceId="second")
    rows, _ = compare(live, {"inventory": paper_events()})
    assert len(rows) == 3
    assert all(row["status"] == "ambiguous" for row in rows)
    assert all(row["delta"]["pnl"] is None for row in rows)


@pytest.mark.parametrize("field,value", [("conditionId", "different"), ("slug", "btc-different"), ("endUs", AT + 1)])
def test_conflicting_market_evidence_is_never_paired(field, value):
    live = snapshot()
    live["orders"]["order"]["market"][field] = value
    rows, _ = compare(live, {"inventory": paper_events()})
    assert not any(row["paper"] and row["live"] for row in rows)


def test_duplicate_identical_paper_rows_are_idempotent_but_conflicting_fills_are_ambiguous():
    events = paper_events()
    assert compare(snapshot(), {"inventory": events + [deepcopy(events[2])]})[0][0]["status"] == "matched"
    duplicate = deepcopy(events[2])
    duplicate["quantity"] = "4"
    rows, _ = compare(snapshot(), {"inventory": events + [duplicate]})
    assert rows[0]["status"] == "ambiguous"


def test_observe_activation_is_not_live_coverage_and_restart_closes_live_window():
    live = snapshot()
    live["orders"], live["fills"], live["positions"] = {}, {}, {}
    live["events"] = [dict(type="STRATEGY_ACTIVATED", atUs=AT - 1, details=dict(instanceId="instance"))]
    assert compare(live, {"inventory": paper_events()})[0] == []
    live["events"] = [dict(type="LIVE_ENABLED", atUs=AT - 1, details=dict(instanceId="instance")),
                      dict(type="PROCESS_STARTED", atUs=AT, details={})]
    assert compare(live, {"inventory": paper_events()})[0] == []


def test_service_link_filter_page_and_unlink_do_not_modify_source_files(tmp_path):
    path = make_db(tmp_path / "live")
    paper = tmp_path / "paper.ndjson"
    paper.write_text("".join(json.dumps(row) + "\n" for row in paper_events()))
    before = path.read_bytes(), paper.read_bytes()
    observer = LiveComparisonObserver(tmp_path / "paper-data", {"inventory": paper})
    result = observer.link(str(path.parent))
    assert result["meta"]["readOnly"] and result["meta"]["complete"]
    assert result["summary"]["settledComparable"] == 1
    assert result["summary"]["pnlDelta"] == "0"
    assert result["rows"][0]["paper"]["initialCapital"] == "2047"
    assert observer.query(page=999)["page"] == 1
    assert observer.query(date_from="2020-01-01", date_to="2020-01-02")["total"] == 0
    assert observer.unlink()["meta"]["status"] == "unlinked"
    assert LiveComparisonObserver(tmp_path / "paper-data").query()["meta"]["status"] == "unlinked"
    assert before == (path.read_bytes(), paper.read_bytes())


def test_failed_link_preserves_old_configuration_and_missing_path_is_not_created(tmp_path):
    path = make_db(tmp_path / "live")
    observer = LiveComparisonObserver(tmp_path / "paper-data")
    observer.link(str(path))
    missing = tmp_path / "absent" / "live-v2.sqlite3"
    with pytest.raises(ValueError):
        observer.link(str(missing))
    assert observer.query()["link"]["path"] == str(path)
    assert not missing.exists()


def test_none_data_dir_is_side_effect_free_and_network_paths_are_rejected(tmp_path):
    observer = LiveComparisonObserver(None)
    assert observer.query()["meta"]["status"] == "unlinked"
    assert observer.query()["rows"] == []
    for path in ("https://a/b", "//host/share", "\\\\host\\share", "relative"):
        with pytest.raises(ValueError):
            resolve_v2_path(path)
    assert list(tmp_path.iterdir()) == []


def test_partial_bad_and_truncated_paper_journal_never_claim_complete(tmp_path):
    journal = tmp_path / "paper.ndjson"
    line = json.dumps(paper_events()[1]).encode()
    journal.write_bytes(b"not-json\n" + line[:30])
    reader = PaperJournalReader(journal)
    rows, coverage = reader.read()
    assert not rows and not coverage["complete"]
    with journal.open("ab") as stream:
        stream.write(line[30:] + b"\n")
    rows, coverage = reader.read()
    assert len(rows) == 1 and not coverage["complete"]
    journal.write_bytes(b"")
    assert not reader.read()[1]["complete"]


def test_reader_compacts_secrets_and_honors_total_decode_budget(tmp_path):
    source = snapshot()
    source["orders"]["order"]["prepared"] = dict(signature="SECRET-MUST-NOT-LEAK")
    source["events"].append(dict(type="ATTEMPT", atUs=AT, details=dict(mode="live", instanceId="instance", account=dict(signature="SECRET-MUST-NOT-LEAK"))))
    path = make_db(tmp_path / "live", source)
    data = read_v2(path)
    assert "SECRET-MUST-NOT-LEAK" not in json.dumps(data)
    limited = read_v2(path, max_decoded_bytes=1)
    assert not limited["coverage"]["complete"]
    assert "SECRET-MUST-NOT-LEAK" not in json.dumps(LiveComparisonObserver(None).link(str(path)))


def test_invalid_dates_and_filters_are_explicit_errors():
    observer = LiveComparisonObserver(None)
    for values in (dict(date_from="2026-99-01"), dict(date_from="2020-01-01", date_to="2026-01-01"),
                   dict(status="made_up"), dict(page=0), dict(page_size=101)):
        with pytest.raises(ValueError):
            observer.query(**values)


def test_pagination_covers_all_bounded_rows_without_repeated_or_missing_records():
    source, paper = snapshot(), []
    source["orders"], source["fills"], source["positions"] = {}, {}, {}
    for index in range(65):
        event_set, live = paper_events(), snapshot()
        suffix = f"btc-updown-5m-{1796608800 + index * 300}"
        for event in event_set:
            if event.get("marketId"):
                event["marketId"] = suffix
            holding = event["account"].get("pending") or event["account"].get("position")
            if holding:
                holding["market"].update(marketId=suffix, slug=suffix, conditionId=f"condition-{index}")
                holding["decisionUs"] += index * 300_000_000
        paper.extend(event_set)
        order = live["orders"]["order"]
        order["market"].update(slug=suffix, conditionId=f"condition-{index}")
        order["comparisonEvidence"]["decisionUs"] += index * 300_000_000
        source["orders"][f"order-{index}"] = order
        source["fills"][f"fill-{index}"] = dict(live["fills"]["fill"], orderId=f"order-{index}")
        source["positions"][f"position-{index}"] = dict(live["positions"]["position"], orderId=f"order-{index}")
    observer = LiveComparisonObserver(None)
    observer.rows, observer.instances = compare(source, {"inventory": paper})
    pages = [observer.query(page=page, page_size=30) for page in (1, 2, 3)]
    assert all(page["total"] == 65 and page["totalPages"] == 3 for page in pages)
    assert len({row["id"] for page in pages for row in page["rows"]}) == 65
    assert pages[0]["summary"]["settledComparable"] == 65


def test_partially_filled_cancellation_waits_for_official_position_settlement():
    source = snapshot()
    source["orders"]["order"]["status"] = "CANCELED"
    source["positions"]["position"]["status"] = "OPEN"
    row = compare(source, {"inventory": paper_events()})[0][0]
    assert row["status"] == "pending"
    assert row["live"]["status"] == "partial_filled"
    assert row["live"]["pnl"] is None
    assert not row["match"]["settledComparable"]


def test_summary_deduplicates_both_paired_and_independent_totals():
    row = compare(snapshot(), {"inventory": paper_events()})[0][0]
    summary = _summary([row, deepcopy(row)])
    assert summary["settledComparable"] == summary["paperSettledTotal"] == summary["liveSettledTotal"] == 1
    assert summary["paperPnl"] == summary["paperAllSettledPnl"] == "1"


def test_symlink_file_in_selected_directory_is_rejected(tmp_path):
    path = make_db(tmp_path / "actual")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "live-v2.sqlite3").symlink_to(path)
    with pytest.raises(ValueError, match="符号链接"):
        resolve_v2_path(str(linked))


def test_bounded_paper_cache_marks_incomplete_without_changing_original(tmp_path):
    path = tmp_path / "paper.ndjson"
    path.write_text("".join(json.dumps(row) + "\n" for row in paper_events()))
    before = path.read_bytes()
    reader = PaperJournalReader(path, max_retained_bytes=100)
    events, coverage = reader.read()
    assert not events and not coverage["complete"]
    assert reader.retained_bytes <= 100
    assert path.read_bytes() == before


@pytest.mark.parametrize("mode,decision_id,duplicate,expected", [
    ("live", "exact", False, True), ("observe", "exact", False, False),
    ("live", "unrelated", False, False), ("live", "exact", True, False),
])
def test_rejection_notes_require_unique_live_attempt_and_explicit_shared_decision_id(mode, decision_id, duplicate, expected):
    data = snapshot()
    data["orders"], data["fills"], data["positions"] = {}, {}, {}
    attempt = dict(type="ATTEMPT", atUs=AT + 1_000_000, details=dict(mode=mode, instanceId="instance", decisionId="exact",
                   account=dict(pending=dict(market=MARKET, side="UP", decisionUs=AT + 1_000_000, decisionId="exact"))))
    data["events"].extend([attempt, dict(type="RISK_REJECTED", atUs=AT + 1_100_000,
        details=dict(instanceId="instance", decisionId=decision_id, reasons=["盘口超过2秒"]))])
    if duplicate:
        data["events"].append(deepcopy(attempt))
    row, = compare(data, {"inventory": paper_events()})[0]
    assert row["status"] == "paper_only" and row["live"] is None
    assert any("盘口超过2秒" in note for note in row["notes"]) == expected
    assert row["delta"]["pnl"] is None


def test_rejection_diagnostics_survive_read_only_source_compaction(tmp_path):
    data = snapshot()
    data["orders"], data["fills"], data["positions"] = {}, {}, {}
    data["events"].extend([
        dict(type="ATTEMPT", atUs=AT, details=dict(instanceId="instance", decisionId="id", mode="live",
             account=dict(pending=dict(market=MARKET, side="UP", decisionUs=AT)))),
        dict(type="RISK_REJECTED", atUs=AT + 1, details=dict(instanceId="instance", decisionId="id", reasons=["深度不足"], prepared=dict(secret="NO-LEAK")))])
    db = make_db(tmp_path / "live", data)
    loaded = read_v2(db)
    assert "NO-LEAK" not in json.dumps(loaded)
    row, = compare(loaded, {"inventory": paper_events()})[0]
    assert any("深度不足" in note for note in row["notes"])


def test_identical_remote_fill_id_is_not_double_counted_and_conflict_is_ambiguous():
    data = snapshot()
    data["fills"]["duplicate-storage-key"] = deepcopy(data["fills"]["fill"])
    row, = compare(data, {"inventory": paper_events()})[0]
    assert row["live"]["quantity"] == "2"
    assert row["match"]["settledComparable"]
    data["fills"]["duplicate-storage-key"]["quantity"] = "4"
    row, = compare(data, {"inventory": paper_events()})[0]
    assert row["status"] == "ambiguous"
    assert row["live"]["quantity"] is None and row["delta"]["pnl"] is None


def test_detailed_statuses_explain_account_and_execution_differences():
    live = snapshot()
    live["orders"]["order"]["budget"] = "2"
    live["orders"]["order"]["comparisonEvidence"]["step"] = 2
    live["orders"]["order"]["comparisonEvidence"]["initialCapital"] = "50"
    live["bundles"]["bundle"]["definitionHash"] = "different-definition"
    live["bundles"]["bundle"]["runtime"]["sourceHash"] = "different-source"
    paper = paper_events()
    for event in paper[1:3]:
        account = event["account"]
        pending = account.get("pending") or account.get("position")
        pending["comparisonEvidence"] = {"definitionHash": "paper-definition", "sourceHash": "paper-source"}
    row = compare(live, {"inventory": paper})[0][0]
    assert row["status"] == "account_mismatch"
    assert row["statusDetail"] == "budget_mismatch"
    assert row["match"]["classifications"] == [
        "budget_mismatch", "step_mismatch", "initial_capital_mismatch", "strategy_hash_mismatch"
    ]
    assert row["live"]["budget"] == "2"  # evidence remains the comparison source


def test_pre_send_rejection_is_visible_without_inventing_a_live_order():
    live = snapshot()
    live["orders"], live["fills"], live["positions"] = {}, {}, {}
    live["events"].extend([
        dict(type="ATTEMPT", atUs=AT + 1_000_000, details=dict(
            mode="live", instanceId="instance", decisionId="exact",
            account=dict(pending=dict(market=MARKET, side="UP", decisionUs=AT + 1_000_000)))),
        dict(type="RISK_REJECTED", atUs=AT + 1_100_000, details=dict(
            instanceId="instance", decisionId="exact", stage="preflight", reasons=["盘口超过2秒"])),
    ])
    row = compare(live, {"inventory": paper_events()})[0][0]
    assert row["status"] == "paper_only"
    assert row["statusDetail"] == "live_pre_send_blocked"
    assert row["blocking"]["stage"] == "pre_send"
    assert row["match"]["blockingReason"] == "盘口超过2秒"


def test_unknown_and_fok_zero_fill_are_not_reported_as_losses():
    live = snapshot()
    live["orders"]["order"].update(status="UNKNOWN")
    unknown = compare(live, {"inventory": paper_events()})[0][0]
    assert unknown["statusDetail"] == "live_unknown"
    assert unknown["live"]["pnl"] is None

    live = snapshot()
    live["orders"]["order"].update(status="CANCELED", orderType="FOK")
    live["fills"], live["positions"] = {}, {}
    canceled = compare(live, {"inventory": paper_events()})[0][0]
    assert canceled["statusDetail"] != "live_fok_zero_fill"  # no venue evidence
    live['orders']['order']['remoteId'] = 'confirmed-cancel'
    fok = compare(live, {"inventory": paper_events()})[0][0]
    assert fok["statusDetail"] == "live_fok_zero_fill"
    assert fok["live"]["quantity"] is None


def test_diagnostic_export_reads_selected_seconds_beyond_recent_24_and_redacts(tmp_path):
    from arb_research.live.candidates.inventory import FINGERPRINT, REGISTRY

    start = 1_797_903_900_000_000
    account = f'{REGISTRY["version"]}:T073_A5_NONE:martin11'
    data = snapshot()
    bundle = data['bundles']['bundle']
    bundle['strategy'].update(id='T073_A5_NONE', name='private-name')
    bundle['sizing']['mode'] = 'martin11'
    bundle['provenance'].update(accountId=account, registryFingerprint=FINGERPRINT)
    data['orders'], data['fills'], data['positions'] = {}, {}, {}
    paper = tmp_path / 'paper.ndjson'
    samples = []
    for i in range(30):
        at = start + i * 300_000_000
        slug = f'btc-updown-5m-{at // 1_000_000}'
        row = paper_events()[1]
        row.update(atUs=at+89_004_000, accountId=account, fingerprint=FINGERPRINT)
        row['account'].update(id=account, rule='T073_A5_NONE', sizing='martin11')
        row['account']['pending'].update(decisionUs=at+89_004_000, market=dict(marketId=slug, slug=slug,
                                          startUs=at, endUs=at+300_000_000))
        samples.append(row)
        samples.append(dict(row, type='FILLED', atUs=at+89_317_000, cost='1', vwap='0.36'))
        samples.append(dict(row, type='SETTLED', atUs=at+300_000_000, pnl='-1'))
    paper.write_text(''.join(json.dumps(r)+'\n' for r in samples))
    path = make_db(tmp_path / 'live', data)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE observations(at_us INTEGER PRIMARY KEY, body BLOB)')
        for i in range(30):
            at = start + i * 300_000_000
            for sec, price, source in ((88, '0.23', 'market_stream'), (89, '0.75', 'clob_rest_snapshot'),
                                       (91, '0.67', 'market_stream')):
                instant = at + sec * 1_000_000 + 8000
                trace = dict(schemaVersion=1, instanceId='instance', strategyId='T073_A5_NONE', sizing='martin11',
                             marketStartUs=at, atUs=instant, stage='probe', mode='live', side='UP',
                             budget='1', amountMode='private-path', score='private-secret',
                             book=dict(bestAsk=price, freshnessSource=source, sourceUs=instant-2000,
                                       receivedUs=instant-1000, levels=[['private-order', 9], [price, '5']]))
                body = json.dumps(dict(decisionTrace=trace))
                if sec == 88:
                    db.execute("INSERT INTO events(at_us,kind,body) VALUES(?,'ENTRY_CHECK',?)", (instant, body))
                else:
                    db.execute('INSERT INTO observations VALUES(?,?)', (instant, zlib.compress(body.encode())))
            for j, changes in enumerate((dict(mode='observe'), dict(definitionHash='wrong'), dict(instanceId='other'))):
                trace2 = dict(trace, atUs=at+89_006_000+j, **changes)
                db.execute("INSERT INTO events(at_us,kind,body) VALUES(?,'ENTRY_CHECK',?)",
                           (trace2['atUs'], json.dumps(dict(decisionTrace=trace2))))
    db.close()
    folder = tmp_path / 'paper-data' / 'execution_diagnostics'
    folder.mkdir(parents=True)
    with sqlite3.connect(folder / 'diagnostics.sqlite3') as db:
        db.executescript('CREATE TABLE meta(key TEXT, body TEXT); CREATE TABLE attempts(source TEXT,account TEXT,at_us INTEGER,mode TEXT,body TEXT)')
        attempt = dict(firstUs=start+89_004_000, decisionUs=start+89_004_000, atUs=start+89_317_000, side='UP', status='filled',
                       marketId='btc-updown-5m-1797903900', endUs=start+300_000_000, actualDelayMs=313,
                       vwap='0.36', referenceAsk='0.30', move1='高位回落', move3='private-secret', reason='private-secret')
        db.execute('INSERT INTO attempts VALUES(?,?,?,?,?)', ('inventory', account, start+89_317_000, 'paper', json.dumps(attempt)))
    db.close()
    before = path.read_bytes(), paper.read_bytes()
    observer = LiveComparisonObserver(folder.parent, {'inventory': paper})
    result = observer.link(str(path))
    assert result['total'] == 30 and len(result['rounds']) == 24
    assert 'traceTimeline' not in json.dumps(result)
    row = observer.rows[-1]
    row.update(notes=['private-path'], blocking=dict(stage='pre_send', reason='private-secret'), extra='private-wallet')
    payload, name = observer.export(instance_id='instance', date_from='2026-12-22', date_to='2026-12-22')
    assert len(payload['records']) == 30 and name.endswith('-batch.json')
    assert 'private-' not in json.dumps(payload) and account not in json.dumps(payload)
    selected, name = observer.export(ids=[row['id']])
    assert name.endswith('20261222-0945.json')
    record, = selected['records']
    assert record['comparison']['status'] == 'paper_only'
    diag, = record['diagnostics']
    assert diag['paper']['attempts'][0]['actualDelayMs'] == 313
    assert diag['paper']['attempts'][0]['move1'] == '高位回落'
    assert diag['anchorUs'] == start+89_004_000 and diag['sameSecondSaved']
    assert [t['book']['bestAsk'] for t in diag['traceTimeline']] == ['0.23', '0.75', '0.67']
    assert diag['traceTimeline'][1]['book']['levels'] == [['0.75', '5']]
    assert diag['observationHoles'] == 1
    assert before == (path.read_bytes(), paper.read_bytes())
    for filters in (dict(ids=['expired']), dict(ids=None), dict(instance_id='missing'), dict(ids=['x']*289)):
        with pytest.raises(ValueError):
            observer.export(**filters)
    row['instanceIds'] = []
    assert not observer.export(ids=[row['id']])[0]['records'][0]['diagnostics']
    observer.unlink()
    with pytest.raises(ValueError):
        observer.export()


def test_live_only_export_missing_trace_is_not_a_negative_decision(tmp_path):
    observer = LiveComparisonObserver(None)
    observer.link(str(make_db(tmp_path / 'live')))
    record, = observer.export()[0]['records']
    assert record['comparison']['status'] == 'live_only'
    assert record['diagnostics'][0]['sameSecondSaved'] is False
    assert '不代表未触发' in record['evidenceBoundary']


def _rejected(**fields):
    data = snapshot()
    data['orders']['order'].update(status='REJECTED', **fields)
    data['positions'], data['fills'] = {}, {}
    return data


@pytest.mark.parametrize('stage,classification', [
    ('SIGN_GATE_REJECTED', 'live_pre_sign_blocked'), ('PREPARE_REJECTED', 'live_prepare_blocked'),
    ('SEND_GATE_REJECTED', 'live_pre_send_blocked'),
])
def test_local_rejection_and_timing_survive_compaction_and_export(tmp_path, stage, classification):
    data = _rejected(execution=dict(rules=dict(orderType='FOK', private='DO_NOT_COPY')),
                     rejectStage=stage, reason='限价内完整预算深度不足；DO_NOT_COPY',
                     metadataReview=dict(result='blocked', remaining='DO_NOT_COPY'),
                     executionTiming=dict(durations=dict(recognitionToBlockUs=123400, prepareUs=-1, secret=123)),
                     localDepth=dict(bestAsk='0.40', availableShares='1.25', quantity='4', cap='0.50',
                                     rawAgeUs=95000, receiptAgeUs=7500, source='market_stream', path='DO_NOT_COPY'))
    path = make_db(tmp_path / 'live', data)
    before = path.read_bytes()
    observer = LiveComparisonObserver(None)
    row, = observer.link(str(path))['rows']
    assert row['live']['fok'] is True and row['live']['rejectOrigin'] == 'local'
    assert row['statusDetail'] == classification and row['blocking']['rejectStage'] == stage
    assert observer.query(status=classification)['total'] == 1
    assert observer.query(status='live_fok_zero_fill')['total'] == 0
    file, _ = observer.export(ids=[row['id']])
    live = file['records'][0]['comparison']['live']
    assert live['rejectStage'] == stage and live['rejectionReason'] == '限价内完整预算深度不足'
    assert live['localDepth']['availableShares'] == '1.25' and live['metadataReview'] == 'blocked'
    assert live['executionTiming'] == dict(recognitionToBlockUs=123400)
    assert live['fok'] is True and live['orderType'] == 'FOK'
    assert 'DO_NOT_COPY' not in json.dumps([read_v2(path), row, file])
    assert path.read_bytes() == before


def test_venue_rejection_snapshot_and_motion_round_trip(tmp_path):
    data = _rejected(prepared=dict(orderType='FOK', signature='DO_NOT_COPY'), rejectionCode='fok_not_filled',
                     reason='DO_NOT_COPY', remoteId='DO_NOT_COPY',
                     sendLiquidity=dict(allowed=False, advisoryOnly=True, depthReview='entry', cap='0.5',
                                        quantity='4', availableShares='2.3', message='DO_NOT_COPY'),
                     rejectionDepth=dict(status='updated', send=dict(bestAsk='0.48', source='market_stream'),
                                         response=dict(bestAsk='0.55', rawAgeUs=32500, wallet='DO_NOT_COPY')))
    t = AT + 1_000_000
    data['orders']['order']['comparisonEvidence'].update(
        submittedUs=t+30000, transportCallStartedUs=t+31000, transportReturnedUs=t+120000, acknowledgedUs=t+120000,
        submissionSnapshot=dict(atUs=t+30000, books=dict(DOWN=dict(asks=[['0.73','1']]),
            UP=dict(asks=[['0.48', '1.5']], receivedUs=t+20000, sourceUs=t, freshnessSource='market_stream', secret='DO_NOT_COPY'))),
        entryMotion=dict(version=1, side='UP', atUs=t, group='短期反转', bestAsk=.48, depth=2.3, cap=.5,
                         windows={'1':dict(btcDelta=-4.3, askDelta=-.05, depthDelta=0, secret='DO_NOT_COPY'),
                                  '3':dict(btcDelta=None, askDelta=.03, depthDelta=-1.1),
                                  '5':dict(btcDelta=0, askDelta=None), '10':dict(askDelta=0),
                                  '11':dict(btcDelta='DO_NOT_COPY')}))
    path = make_db(tmp_path / 'live', data)
    observer = LiveComparisonObserver(None)
    row, = observer.link(str(path))['rows']
    assert row['statusDetail'] == 'live_fok_zero_fill'
    assert row['live']['rejectOrigin'] == 'venue' and not row['blocking']
    payload = observer.export()[0]
    assert 'DO_NOT_COPY' not in json.dumps(payload)
    live = payload['records'][0]['comparison']['live']
    assert live['rejectionCode'] == 'fok_not_filled' and live['fok'] is True
    assert live['transportReturnedUs'] == t+120000 and live['submissionBook']['bestAsk'] == '0.48'
    assert live['sendLiquidity']['allowed'] is False and live['sendLiquidity']['advisoryOnly'] is True
    assert live['rejectionDepth']['response']['bestAsk'] == '0.55'
    motion = live['entryMotion']
    assert motion['group'] == '短期反转' and sorted(motion['windows']) == ['1', '10', '3', '5']
    assert motion['windows']['1']['askGroup'] == '高位回落' and motion['windows']['1']['depthDelta'] == 0
    assert motion['windows']['3']['askGroup'] == '中幅上涨' and motion['windows']['3']['btcDelta'] is None
    assert 'askGroup' not in motion['windows']['5'] and motion['windows']['10']['askGroup'] == '横盘'


@pytest.mark.parametrize('fields,fok,detail', [
    ({}, None, 'live_reject_unknown'),
    (dict(executionProfile='NON_FOK', reason='FOK', rejectionCode='DO_NOT_COPY'), None, 'live_reject_unknown'),
    (dict(prepared={'orderType':'FAK'}), False, 'live_reject_unknown'),
    (dict(execution={'rules':{'orderType':'FOK'}}, prepared={'orderType':'GTD'}), None, 'live_reject_unknown'),
    (dict(orderType='FOK', rejectionCode='market_buy_minimum'), True, 'live_venue_rejected'),
    (dict(orderType='FOK', rejectionCode='post_only_mode'), True, 'live_venue_rejected'),
    (dict(orderType='FOK', rejectStage='SIGN_GATE_REJECTED', rejectionCode='fok_not_filled'), True, 'live_reject_unknown'),
])
def test_unknown_order_type_is_not_false_or_proof_of_zero(tmp_path, fields, fok, detail):
    data = _rejected(**fields)
    if not fields:
        data['orders']['order']['comparisonEvidence']['acknowledgedUs'] = AT+2000000
    observer = LiveComparisonObserver(None)
    row, = observer.link(str(make_db(tmp_path / 'live', data)))['rows']
    assert row['live']['fok'] is fok and row['statusDetail'] == detail
    payload = observer.export()[0]
    assert payload['records'][0]['comparison']['live']['fok'] is fok
    assert 'DO_NOT_COPY' not in json.dumps(payload)


def test_legacy_rejection_event_requires_exact_order_and_identity(tmp_path):
    data = _rejected()
    for i, (oid, iid) in enumerate([('other', 'instance'), ('order', 'instance')]):
        data['events'].append(dict(type='SEND_GATE_REJECTED', atUs=AT+2_000_000+i,
                                   details=dict(orderId=oid, instanceId=iid, reasons=['信号过期或已换场'])))
    row, = compare(read_v2(make_db(tmp_path / 'live', data)), {})[0]
    assert row['live']['rejectedUs'] == AT+2_000_001 and row['statusDetail'] == 'live_pre_send_blocked'
    data['events'][-1]['details']['instanceId'] = 'other'
    row, = compare(data, {})[0]
    assert row['statusDetail'] == 'live_reject_unknown'


@pytest.mark.parametrize('changes', [dict(side='DOWN'), dict(atUs=AT), dict(version=2), dict(group='私密内容')])
def test_mismatched_motion_is_omitted(changes):
    data = snapshot()
    motion = dict(version=1, side='UP', atUs=AT+1_000_000, group='强顺势', windows={'1': {'askDelta':0}})
    motion.update(changes)
    data['orders']['order']['comparisonEvidence']['entryMotion'] = motion
    row, = compare(data, {})[0]
    assert not row['live'].get('entryMotion')


def test_paper_motion_uses_only_exact_cached_attempt_and_does_not_change_ledger():
    observer = LiveComparisonObserver(None)
    observer.rows, observer.instances = compare(snapshot(), {'inventory': paper_events()})
    attempt = dict(decisionUs=AT+1_000_000, side='UP', move1='大幅上涨', move3='敏感字段')
    observer.rounds = [dict(instanceId='instance', startUs=AT, strategyId='rule', sizing='fixed',
                            mode='live', paper=dict(attempt=attempt))]
    paper = observer.query()['rows'][0]['paper']
    assert paper['move1'] == '大幅上涨' and 'move3' not in paper
    assert 'move1' not in observer.rows[0]['paper']
    attempt['decisionUs'] += 1
    assert 'move1' not in observer.query()['rows'][0]['paper']
