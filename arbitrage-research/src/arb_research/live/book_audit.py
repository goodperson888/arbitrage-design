"""Read-only, offline audit of stale order-book updates and recorded fills.

Run with ``python -m arb_research.live.book_audit --data-dir data/live_monitor``.
Only a newly created output directory is written; no monitor/engine is started.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timezone
import json
import hashlib
import io
import math
from pathlib import Path
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..execution import principal_fok, venue_fok
from .book_audit_io import InputFile, PrefixReader, check_input, discover, prefix_sha256, rows
from .book_audit_replay import Replay, coverage_details, execution_check, integer, normalize_order
from .candidates.governance import EXECUTION_MODEL


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _write(handle, value):
    handle.write(_dump(value) + "\n")


def _date_us(value: str | None, end=False) -> int | None:
    if not value:
        return None
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None:
        at = at.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    result = int(at.timestamp()*1_000_000)
    return result + 86_400_000_000 if end and len(value) == 10 else result


def _selected(item: InputFile, start: int | None, end: int | None) -> bool:
    # Candidate journals and sessions contain state needed to interpret the
    # selected interval. Partitioned market logs can be pruned before opening.
    if item.stream in {"sessions", "v1", "inventory-v1"} or item.stream.startswith(("batches/", "manifest/")):
        return True
    for piece in item.path.parts:
        if piece.startswith("date="):
            try:
                day = int(datetime.fromisoformat(piece[5:]).replace(tzinfo=timezone.utc).timestamp()*1_000_000)
                return (start is None or day+86_400_000_000 > start) and (end is None or day < end)
            except ValueError:
                break
    return True


def _inside(at: int, start: int | None, end: int | None) -> bool:
    return (start is None or at >= start) and (end is None or at < end)


def _connect(path: Path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA cache_size=-16000")
    db.executescript("""
        CREATE TABLE timeline(id INTEGER PRIMARY KEY, at INTEGER, priority INTEGER,
          stream TEXT, path TEXT, line INTEGER, body TEXT, identity TEXT UNIQUE);
        CREATE TABLE sessions(at INTEGER, body TEXT);
        CREATE TABLE markets(market TEXT PRIMARY KEY, body TEXT);
        CREATE TABLE batch_models(family TEXT PRIMARY KEY, fingerprint TEXT, profile TEXT);
        CREATE TABLE raw_connection_issues(connection TEXT, code TEXT, PRIMARY KEY(connection,code));
        CREATE TABLE facts(id INTEGER PRIMARY KEY, market TEXT, token TEXT, at INTEGER, body TEXT);
        CREATE TABLE intervals(id INTEGER PRIMARY KEY, market TEXT, token TEXT, start INTEGER,
          end INTEGER, fact INTEGER, close_reason TEXT);
        CREATE TABLE orders(id INTEGER PRIMARY KEY, strategy TEXT, market TEXT, token TEXT,
          decision INTEGER, execution INTEGER, kind TEXT, path TEXT, line INTEGER, body TEXT);
        CREATE TABLE timing_samples(metric TEXT, value INTEGER);
    """)
    return db


def _ingest(db, inputs, start, end, problems):
    before, counts = {}, Counter()
    for item in inputs:
        before[str(item.path)] = prefix_sha256(item)
        if item.stream.startswith("manifest/"):
            try:
                if item.size > 4*1024*1024:
                    raise ValueError("batch manifest exceeds 4 MiB")
                with PrefixReader(item.path, item.size) as prefix:
                    manifest = json.loads(io.BufferedReader(prefix).read())
                definition = manifest["definition"]
                canonical = json.dumps(definition, sort_keys=True, ensure_ascii=False, allow_nan=False)
                if hashlib.sha256(canonical.encode()).hexdigest() != manifest.get("definitionSha256"):
                    raise ValueError("batch definition hash mismatch")
                profile = definition.get('executionProfile')
                if profile in (venue_fok.PROFILE, principal_fok.PROFILE):
                    policy = principal_fok.POLICY if profile == principal_fok.PROFILE else venue_fok.POLICY
                    delay = definition.get("executionDelayMs")
                    if type(delay) is not int or delay not in (300, 1000) or definition.get("executionModelVersion") != f"{profile}-delay{delay}":
                        raise ValueError("unsupported FOK batch execution model")
                    fingerprint_input = dict(strategies=definition["strategies"], execution=dict(policy, delayMs=delay))
                    if definition.get('bookPolicy'):
                        from .paper_rest import POLICY as reserve_policy
                        if definition['bookPolicy'] != reserve_policy:
                            raise ValueError('unknown book policy')
                        fingerprint_input['execution']['bookPolicy'] = reserve_policy
                    if definition.get('retryPolicy'):
                        from .candidates.retry_policy import identity
                        fingerprint_input['execution']['retry'] = identity(definition['retryPolicy'])
                elif definition.get("executionModelVersion") == EXECUTION_MODEL and not definition.get("executionProfile"):
                    fingerprint_input = definition["strategies"]
                else:
                    raise ValueError("unsupported batch execution model")
                fingerprint = hashlib.sha256(json.dumps(fingerprint_input, sort_keys=True).encode()).hexdigest()
                db.execute("INSERT OR REPLACE INTO batch_models VALUES (?,?,?)", (item.stream.removeprefix("manifest/"), fingerprint, profile))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                problems(dict(path=str(item.path), line=0, code="invalid_batch_manifest", detail=str(exc)))
            continue
        for line, row in rows(item, problems):
            counts[item.stream] += 1
            at = integer(row.get("receivedTimeUs", row.get("atUs")))
            if item.stream == "sessions":
                db.execute("INSERT INTO sessions VALUES (?,?)", (at, _dump(row)))
                continue
            if row.get("eventType") == "MARKET_DEFINITION":
                db.execute("INSERT OR REPLACE INTO markets VALUES (?,?)", (row.get("marketId", ""), _dump(row.get("payload", {}).get("tokenByOutcome", {}))))
                continue
            # Keep earlier frames in a selected UTC partition as warm-up. They
            # can establish the connection and watermark before Beijing's day
            # boundary; only the selected interval contributes decision rows.
            if not _inside(at, start, end) and (item.stream != "raw" or (end is not None and at >= end)):
                continue
            if item.stream == "raw":
                encoded = _dump(row)
                identity = hashlib.sha256((item.stream+json.dumps(row, sort_keys=True)).encode()).hexdigest()
                inserted = db.execute("INSERT OR IGNORE INTO timeline(at,priority,stream,path,line,body,identity) VALUES (?,0,?,?,?,?,?)",
                                     (at, item.stream, str(item.path), line, encoded, identity))
                counts["deduplicatedRecords"] += int(inserted.rowcount == 0)
            elif row.get("eventType", row.get("type")) in {
                "FILLED", "PAPER_FILL", "PAPER_EXIT", "ATTEMPT", "NO_FILL", "SIGNAL_EVALUATION"}:
                encoded = _dump(row)
                identity = hashlib.sha256((item.stream+json.dumps(row, sort_keys=True)).encode()).hexdigest()
                inserted = db.execute("INSERT OR IGNORE INTO timeline(at,priority,stream,path,line,body,identity) VALUES (?,1,?,?,?,?,?)",
                                     (at, item.stream, str(item.path), line, encoded, identity))
                counts["deduplicatedRecords"] += int(inserted.rowcount == 0)
        db.commit()
    db.execute("CREATE INDEX timeline_at ON timeline(at,priority,id)")
    db.execute("CREATE INDEX interval_overlap ON intervals(market,token,start,end)")
    # A missing raw frame may only become visible when the *next* frame arrives
    # after a fill. Index those gaps before evaluating any execution, so a
    # later-discovered hole cannot leave an earlier fill falsely verified.
    last_connection, previous_sequence, seen_connections = None, None, set()
    for (body,) in db.execute("SELECT body FROM timeline WHERE stream='raw' ORDER BY at,id"):
        envelope = json.loads(body)
        connection = envelope.get("connectionId")
        sequence = envelope.get("receiveSequence")
        if not connection:
            continue
        if sequence is None:
            db.execute("INSERT OR IGNORE INTO raw_connection_issues VALUES (?,?)", (connection, "raw_receive_sequence_missing"))
        if connection != last_connection:
            if connection in seen_connections:
                db.execute("INSERT OR IGNORE INTO raw_connection_issues VALUES (?,?)", (connection, "interleaved_or_reused_raw_connection_id"))
            seen_connections.add(connection)
            previous_sequence = None
        elif sequence is not None and previous_sequence is not None and integer(sequence) != previous_sequence+1:
            code = "raw_receive_sequence_gap_or_duplicate" if integer(sequence) > previous_sequence else "raw_receive_sequence_regression"
            db.execute("INSERT OR IGNORE INTO raw_connection_issues VALUES (?,?)", (connection, code))
        last_connection = connection
        previous_sequence = integer(sequence) if sequence is not None else None
    db.commit()
    return before, counts


def _session_at(sessions, times, at):
    index = bisect_right(times, at)-1
    return sessions[index].get("payload", {}) if index >= 0 else {}


def _timing_statistics(db):
    """Exact nearest-rank percentiles on disk; do not retain all samples in RAM."""
    db.execute("CREATE INDEX timing_metric_value ON timing_samples(metric,value)")
    result = {}
    for metric, count, low, high in db.execute(
        "SELECT metric,COUNT(*),MIN(value),MAX(value) FROM timing_samples GROUP BY metric"
    ).fetchall():
        values = dict(count=count, minUs=low, maxUs=high)
        for label, percentile in (("p50Us", .5), ("p95Us", .95)):
            rank = max(0, math.ceil(count*percentile)-1)
            values[label] = db.execute(
                "SELECT value FROM timing_samples WHERE metric=? ORDER BY value LIMIT 1 OFFSET ?",
                (metric, rank),
            ).fetchone()[0]
        result[metric] = values
    return result


def _replay(db, output: Path, start, end, input_reasons):
    sessions = [json.loads(body) for (body,) in db.execute("SELECT body FROM sessions ORDER BY at")]
    times = [integer(row.get("receivedTimeUs")) for row in sessions]
    replay, active, counters, strategy = Replay(), {}, Counter(), {}
    rejection_episodes, divergences = {}, {}
    last_at = last_raw_at = 0
    with (output/"out_of_order_facts.ndjson").open("x", encoding="utf-8") as facts_file, \
         (output/"execution_checks.ndjson").open("x", encoding="utf-8") as execution_file, \
         (output/"disorder_incidents.ndjson").open("x", encoding="utf-8") as incident_file:
        def finish_incident(incident, at, reason, recovery=False, next_update=None):
            selected = ((end is None or incident["startUs"] < end) and
                        (start is None or at >= start))
            incident.update(endUs=at if recovery else None, observedThroughUs=at,
                            observedDurationUs=max(0, at-incident["startUs"]),
                            rejectedSpanUs=max(0, incident["lastRejectUs"]-incident["startUs"]),
                            recoveryWaitUs=max(0, at-incident["lastRejectUs"]) if recovery else None,
                            recoveryObserved=recovery, closeReason=reason,
                            durationIsLowerBound=not recovery, observedIntervalCensored=not recovery,
                            durationBoundScope="observed_log_window_only", withinSelectedInterval=selected)
            incident["coverageReasons"] = sorted(set(incident["coverageReasons"]))
            incident["timingInterpretation"] = "仅为已记录事件的观察间隔；采样不能定位真实异常起止，接收减来源时间还含时钟偏差。"
            if next_update is not None:
                incident["recoverySourceTimeUs"] = next_update["sourceTimeUs"]
                incident["recoverySourceToReceiveUs"] = next_update["sourceToReceiveUs"]
            _write(incident_file, incident)
            if selected:
                counters["disorderIncidents"] += 1
                if recovery:
                    metric = ("observedRejectRecoveryUs" if incident["incidentType"] == "rejected_update_episode"
                              else "observedBookDivergenceUs")
                    db.execute("INSERT INTO timing_samples VALUES (?,?)", (metric, incident["observedDurationUs"]))
                else:
                    counters["censoredDisorderIncidents"] += 1

        def new_incident(fact, kind, at):
            connection_reasons = [code for (code,) in db.execute(
                "SELECT code FROM raw_connection_issues WHERE connection=?", (replay.connection,))]
            return dict(incidentType=kind, marketId=replay.market, tokenId=fact["tokenId"],
                        connectionId=replay.connection, startUs=at, lastRejectUs=at,
                        count=0, maxRegressionUs=0, firstSourceToReceiveUs=fact["sourceToReceiveUs"],
                        highWaterSourceUs=fact["highWaterSourceUs"],
                        beforeAcceptedSourceTimeUs=fact["previousAcceptedSourceUs"],
                        beforeAcceptedReceiveUs=fact["previousAcceptedReceivedUs"],
                        beforeAcceptedSourceToReceiveUs=(fact["previousAcceptedReceivedUs"]-fact["previousAcceptedSourceUs"]
                            if fact["previousAcceptedReceivedUs"] and fact["previousAcceptedSourceUs"] else None),
                        coverageReasons=list(input_reasons)+list(replay.coverage_reasons)+connection_reasons,
                        evidence=fact["evidence"])

        cursor = db.execute("SELECT at,stream,path,line,body FROM timeline ORDER BY at,priority,id")
        for at, stream, path, line, body in cursor:
            last_at = max(last_at, at)
            row = json.loads(body)
            session = _session_at(sessions, times, at)
            if stream == "raw":
                last_raw_at = at
                reset = replay.begin(row, row.get("rawPolicy") or session.get("rawPolicy"))
                if reset:
                    for token, interval in active.items():
                        db.execute("UPDATE intervals SET end=?,close_reason=? WHERE id=?", (at, "connection_or_market_reset", interval[0]))
                    active.clear()
                    for collection in (rejection_episodes, divergences):
                        for incident in collection.values():
                            finish_incident(incident, at, "connection_or_market_reset")
                        collection.clear()
                values = row.get("message", [])
                values = values if isinstance(values, list) else [values]
                for event_index, event in enumerate(values):
                    if not isinstance(event, dict):
                        continue
                    try:
                        facts = replay.apply(event, at)
                    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
                        replay.coverage_reasons.add("invalid_orderbook_event: " + str(exc))
                        counters["invalidBookEvents"] += 1
                        continue
                    for fact in facts:
                        receipt_order_issue = bool(replay.connection and db.execute(
                            "SELECT 1 FROM raw_connection_issues WHERE connection=? AND code IN (?,?) LIMIT 1",
                            (replay.connection, "raw_receive_sequence_regression", "interleaved_or_reused_raw_connection_id")).fetchone())
                        fact.update(marketId=replay.market, receivedTimeUs=at,
                                    dateUtc=datetime.fromtimestamp(at/1_000_000, timezone.utc).date().isoformat(),
                                    dateBeijing=datetime.fromtimestamp(at/1_000_000, ZoneInfo("Asia/Shanghai")).date().isoformat(),
                                    withinSelectedInterval=_inside(at, start, end),
                                    receivedOrderAmbiguous=receipt_order_issue,
                                    evidence=dict(path=path, line=line, eventIndex=event_index),
                                    connectionId=replay.connection)
                        fact_id = db.execute("INSERT INTO facts(market,token,at,body) VALUES (?,?,?,?)",
                                             (replay.market, fact["tokenId"], at, _dump(fact))).lastrowid
                        fact["factId"] = fact_id
                        _write(facts_file, fact)
                        counters["outOfOrderTokenEvents" if _inside(at, start, end) else "outOfOrderWarmupTokenEvents"] += 1
                        if _inside(at, start, end):
                            db.executemany("INSERT INTO timing_samples VALUES (?,?)", [
                                ("sourceRegressionUs", fact["regressionUs"]),
                                ("sincePreviousAcceptedReceiveUs", fact["sincePreviousAcceptedReceiveUs"]),
                            ])
                        for collection, kind in ((rejection_episodes, "rejected_update_episode"),
                                                 (divergences, "hypothetical_book_divergence")):
                            incident = collection.setdefault(fact["tokenId"], new_incident(fact, kind, at))
                            incident["lastRejectUs"] = at
                            incident["count"] += 1
                            incident["maxRegressionUs"] = max(incident["maxRegressionUs"], fact["regressionUs"])
                            incident["coverageReasons"] += list(replay.coverage_reasons)
                            if receipt_order_issue:
                                incident["coverageReasons"].append("raw_receive_order_ambiguous")
                        if fact["tokenId"] not in active:
                            interval = db.execute("INSERT INTO intervals(market,token,start,fact) VALUES (?,?,?,?)",
                                                  (replay.market, fact["tokenId"], at, fact_id)).lastrowid
                            active[fact["tokenId"]] = (interval, fact_id)
                    for update in replay.last_updates:
                        if _inside(at, start, end) and update["sourceToReceiveUs"] is not None:
                            db.execute("INSERT INTO timing_samples VALUES (?,?)", ("sourceToReceiveUs", update["sourceToReceiveUs"]))
                        token = update["tokenId"]
                        if update["accepted"] and not update["timestampMissing"] and token in rejection_episodes:
                            incident = rejection_episodes.pop(token)
                            incident["coverageReasons"] += list(replay.coverage_reasons)
                            finish_incident(incident, at, "next_accepted_timestamped_update", True, update)
                    for token, interval in list(active.items()):
                        if replay.old.get(token) and replay.new.get(token) and replay.old[token].signature() == replay.new[token].signature():
                            db.execute("UPDATE intervals SET end=?,close_reason=? WHERE id=?", (at, "books_converged", interval[0]))
                            del active[token]
                            incident = divergences.pop(token)
                            incident["coverageReasons"] += list(replay.coverage_reasons)
                            finish_incident(incident, at, "books_converged", True)
                counters["rawFrames" if _inside(at, start, end) else "rawWarmupFrames"] += 1
                continue
            market = str(row.get("marketId", ""))
            mapping = db.execute("SELECT body FROM markets WHERE market=?", (market,)).fetchone()
            order = normalize_order(row, stream, {market: json.loads(mapping[0])} if mapping else {})
            if not order:
                continue
            order["evidence"] = dict(path=path, line=line)
            order["dateUtc"] = datetime.fromtimestamp(order["executionUs"]/1_000_000, timezone.utc).date().isoformat()
            order["dateBeijing"] = datetime.fromtimestamp(order["executionUs"]/1_000_000, ZoneInfo("Asia/Shanghai")).date().isoformat()
            if stream.startswith("batches/"):
                batch = db.execute("SELECT fingerprint,profile FROM batch_models WHERE family=?", (stream,)).fetchone()
                if batch:
                    order["validatedBatchExecutionFingerprint"] = batch[0]
                    order["validatedBatchProfile"] = batch[1]
            account = row.get("account", {})
            order["recordedAccount"] = {key: account[key] for key in ("cash", "pnl", "fees", "spent", "step", "lossStreak") if key in account}
            order_id = db.execute("INSERT INTO orders(strategy,market,token,decision,execution,kind,path,line,body) VALUES (?,?,?,?,?,?,?,?,?)",
                                 (order["strategyId"], order["marketId"], order.get("tokenId"), order["decisionUs"],
                                  order["executionUs"], order["kind"], path, line, _dump(order))).lastrowid
            counters["decisionOrExecutionRecords"] += 1
            summary = strategy.setdefault(order["strategyId"], dict(strategyId=order["strategyId"], family=stream,
                                          records=0, recordedFills=0, verifiedExecutionChanged=0,
                                          verifiedExecutionEqual=0, executionUndetermined=0,
                                          strategyReplayStatus="无法判定：未完整重放策略决策、调度、资金链和后续订单"))
            summary["records"] += 1
            if order["kind"] in {"FILLED", "PAPER_FILL", "PAPER_EXIT"}:
                extra = list(input_reasons)
                if replay.connection:
                    extra += [code for (code,) in db.execute("SELECT code FROM raw_connection_issues WHERE connection=?", (replay.connection,))]
                if order["executionUs"] != at:
                    extra.append("recorded_execution_time_differs_from_journal_time")
                if at == replay.last_received:
                    extra.append("execution_and_raw_frame_share_receive_timestamp_without_intraframe_execution_order")
                check = execution_check(order, replay, session.get("config"), extra)
                check["orderAuditId"] = order_id
                check["firstActiveFactId"] = active.get(order.get("tokenId"), (None, None))[1]
                _write(execution_file, check)
                summary["recordedFills"] += 1
                for code in check.get("coverageReasons", []):
                    reason_counts = summary.setdefault("coverageReasonCounts", {})
                    reason_counts[code] = reason_counts.get(code, 0)+1
                key = {"已验证执行变化": "verifiedExecutionChanged", "已验证该单执行一致": "verifiedExecutionEqual"}.get(check["status"], "executionUndetermined")
                summary[key] += 1
                counters[key] += 1
        for collection in (rejection_episodes, divergences):
            for incident in collection.values():
                incident["coverageReasons"] += list(replay.coverage_reasons)
                finish_incident(incident, last_raw_at, "observation_ended")
    db.commit()
    return counters, strategy, last_at


def _intersections(db, output: Path, strategy, horizon: int):
    count = 0
    with (output/"decision_execution_intersections.ndjson").open("x", encoding="utf-8") as handle:
        query = """SELECT o.id,o.strategy,o.market,o.token,o.decision,o.execution,o.kind,o.path,o.line,
                   i.id,i.start,i.end,i.fact,i.close_reason
                   FROM orders o JOIN intervals i ON o.market=i.market AND
                   (o.token=i.token OR o.token IS NULL) AND
                   MIN(o.decision,o.execution)<COALESCE(i.end,?+1) AND MAX(o.decision,o.execution)>=i.start
                   ORDER BY o.execution,o.id,i.id"""
        for values in db.execute(query, (horizon,)):
            oid, sid, market, token, decision, execution, kind, path, line, iid, begin, end, fact, close = values
            record = dict(orderAuditId=oid, strategyId=sid, marketId=market, tokenId=token,
                          dateUtc=datetime.fromtimestamp(execution/1_000_000, timezone.utc).date().isoformat(),
                          dateBeijing=datetime.fromtimestamp(execution/1_000_000, ZoneInfo("Asia/Shanghai")).date().isoformat(),
                          kind=kind, decisionUs=decision, executionUs=execution,
                          evidence=dict(path=path, line=line), intervalId=iid, firstFactId=fact,
                          divergenceStartUs=begin, divergenceEndUs=end, closeReason=close,
                          decisionIntersects=begin <= decision and (end is None or decision < end),
                          executionIntersects=begin <= execution and (end is None or execution < end),
                          conclusion="仅证明观察到的盘口分歧与决策/执行时段相交，不等同收益受影响。")
            _write(handle, record)
            count += 1
            strategy[sid]["intersectingRecords"] = strategy[sid].get("intersectingRecords", 0)+1
    return count


def _register_accounts(db, inputs, strategy):
    # Accounts with no attempts/fills must remain visible as undetermined;
    # absence of an order is not evidence that an earlier signal was unchanged.
    for item in inputs:
        if item.stream not in {"v1", "inventory-v1"} and not item.stream.startswith("batches/"):
            continue
        for _, row in rows(item, lambda ignored: None):
            account_id = row.get("accountId")
            if account_id and account_id not in strategy:
                strategy[account_id] = dict(strategyId=account_id, family=item.stream, records=0, recordedFills=0,
                                           strategyReplayStatus="无法判定：选定时段无完整策略决策回放；无成交记录不代表无影响。")


def audit(data_dir: Path, output_dir: Path | None = None, *, start: str | None = None,
          end: str | None = None, progress=print) -> dict:
    root = data_dir.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("data-dir must be a directory")
    begin, finish = _date_us(start), _date_us(end, True)
    if begin is not None and finish is not None and begin >= finish:
        raise ValueError("start must precede end (date-only end includes that UTC date)")
    output = (output_dir or Path("outputs")/"book_audit"/(datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid4().hex[:8])).expanduser().resolve()
    if output == root or root in output.parents:
        raise ValueError("output-dir must be outside the original data directory")
    if output.exists():
        raise ValueError("output-dir must be a new directory; existing reports are never overwritten")
    inputs = [item for item in discover(root) if _selected(item, begin, finish)]
    if not inputs:
        raise ValueError("no supported raw/events/signals/sessions/account logs found")
    output.mkdir(parents=True, exist_ok=False)
    progress(f"只读扫描 {len(inputs)} 个日志文件；报告目录：{output}")
    problems, started = [], time.time()
    db = _connect(output/"audit_index.sqlite3")
    try:
        # Diagnostics are streamed too; only their codes need to remain in memory.
        with (output/"read_problems.ndjson").open("x", encoding="utf-8") as problems_file:
            def problem(value):
                _write(problems_file, value)
                if value["code"] not in problems:
                    problems.append(value["code"])
            before, scanned = _ingest(db, inputs, begin, finish, problem)
        preliminary = ["input_"+code for code in problems]
        progress("日志已流式归并；核对旧/新盘口与实际成交执行证据。")
        counters, strategies, horizon = _replay(db, output, begin, finish, preliminary)
        intersections = _intersections(db, output, strategies, horizon)
        _register_accounts(db, inputs, strategies)
        manifests = [check_input(item, before[str(item.path)]) for item in inputs]
        stable = all(row["status"] in {"unchanged", "appended_after_snapshot"} for row in manifests)
        if not stable:
            _invalidate_verification(output, strategies, counters)
        with (output/"input_manifest.ndjson").open("x", encoding="utf-8") as handle:
            for value in manifests:
                _write(handle, value)
        with (output/"strategies.ndjson").open("x", encoding="utf-8") as handle:
            for value in sorted(strategies.values(), key=lambda row: row["strategyId"]):
                _write(handle, value)
        summary = dict(schemaVersion=2, auditType="observed_orderbook_execution_counterfactual",
                       dataDir=str(root), outputDir=str(output), selectedStartUs=begin, selectedEndExclusiveUs=finish,
                       durationSeconds=round(time.time()-started, 3), inputFiles=len(inputs), scannedRows=dict(scanned),
                       counters=dict(counters), intersections=intersections, strategies=len(strategies),
                       timingStatistics=_timing_statistics(db), timingUnit="microseconds",
                       timingPercentileMethod="exact_nearest_rank_on_observed_samples",
                       frozenPrefixesUnchanged=stable, inputReadProblems=problems,
                       overallConclusion="无法判定全策略收益影响；执行核对只对有完整证据的实际成交单作条件性反事实比较。",
                       verificationValid=stable,
                       limitations=["历史采样原始WS只能确认已记录的乱序和观察盘口分歧，不能证明没有其他乱序。",
                                    "已验证该单执行一致也不代表策略决策、无成交机会、资金链或收益未受影响。",
                                    "新旧执行均固定原订单预算/数量、限价和执行时点；不重新决策、不补单、不修改账本。",
                                    "存在输入前缀变化时，本次所有执行验证结论均失效，应停止写入后重新运行。",
                                    "接收时间减来源时间是带符号的时间差，含本机/上游时钟偏差、传输和处理，不能当成纯网络延迟。",
                                    "乱序片段从首条已记录旧消息到下一条带时间戳的可接受更新；新旧盘口分歧另计到观察收敛。采样会漏掉中间变化和真实起止。",
                                    "重连、市场切换或观察结束未见恢复的片段，只给已记录观察窗口，不纳入恢复时长分位数；采样时不能据此给真实异常时长上下界。",
                                    "纯日期及无offset ISO按Asia/Shanghai筛选；末日日期含整日，显式ISO结束时间为开区间；原日志UTC分区保持不变。"])
        (output/"summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        _report(output, summary, strategies)
        return summary
    finally:
        db.close()


def _report(output, summary, strategies):
    lines = ["# 盘口乱序只读校对", "", summary["overallConclusion"], "",
             f"扫描 {summary['inputFiles']} 文件；观察到乱序 token 事件 {summary['counters'].get('outOfOrderTokenEvents', 0)}；决策/执行交集 {summary['intersections']}。", "",
             f"原始输入冻结前缀哈希核对：{'一致' if summary['frozenPrefixesUnchanged'] else '变化；全部执行验证结论失效'}。", "",
             "时间单位为微秒（1,000 微秒 = 1 毫秒）。以下分位数只统计已记录事件，接收减来源时间还含时钟偏差。", "",
             "|观察指标|样本数|最小|中位数|P95|最大|",
             "|---|---:|---:|---:|---:|---:|"]
    metric_names = {"sourceRegressionUs": "旧消息落后已接受水位", "sourceToReceiveUs": "接收减来源时间（带符号）",
                    "sincePreviousAcceptedReceiveUs": "旧消息距前次接受的接收间隔", "observedRejectRecoveryUs": "首条旧消息到下次接受更新",
                    "observedBookDivergenceUs": "旧/过滤盘口分歧到观察收敛"}
    for metric, value in summary.get("timingStatistics", {}).items():
        lines.append(f"|{metric_names.get(metric, metric)}|{value['count']}|{value['minUs']}|{value['p50Us']}|{value['p95Us']}|{value['maxUs']}|")
    lines += ["", f"观察异常片段 {summary['counters'].get('disorderIncidents', 0)}；未观察到恢复的片段 {summary['counters'].get('censoredDisorderIncidents', 0)}（只给已记录观察窗口，采样时不能界定真实时长）。", "",
             "|策略 / 账户|实际成交记录|已验证执行变化|已验证该单执行一致|执行无法判定|决策/执行交集|全策略回放|",
             "|---|---:|---:|---:|---:|---:|---|"]
    for sid, value in sorted(strategies.items()):
        lines.append(f"|{sid.replace('|', '/')}|{value.get('recordedFills', 0)}|{value.get('verifiedExecutionChanged', 0)}|{value.get('verifiedExecutionEqual', 0)}|{value.get('executionUndetermined', 0)}|{value.get('intersectingRecords', 0)}|无法判定|")
    lines += ["", "详细证据：", "", "- out_of_order_facts.ndjson：乱序 source 时间、水位、market/token、原日志文件/行。",
              "- disorder_incidents.ndjson：连续旧消息片段、下一次接受更新前后时间差，以及假设旧/过滤盘口分歧的观察收敛；未见恢复只给观察窗口。",
              "- decision_execution_intersections.ndjson：策略ID、日期、市场、订单与观察盘口分歧时段交集。",
              "- execution_checks.ndjson：实际成交、旧/新盘口可执行深度、价格、数量、费用、成本及条件性现金差额；coverageReasons说明无法判定原因。",
              "- input_manifest.ndjson / read_problems.ndjson：冻结输入哈希、并发追加状态、未完成尾行及缺口。",
              "- audit_index.sqlite3：磁盘归并索引与完整订单证据，可用SQLite工具进一步查询。", ""]
    lines += ["限制：", ""]+["- "+text for text in summary["limitations"]]
    (output/"report.md").write_text("\n".join(lines)+"\n", encoding="utf-8")


def _invalidate_verification(output, strategies, counters):
    path = output/"execution_checks.ndjson"
    replacement = output/"execution_checks.invalidating.ndjson"
    with path.open(encoding="utf-8") as source, replacement.open("x", encoding="utf-8") as target:
        for line in source:
            row = json.loads(line)
            row["status"] = "无法判定"
            row["coverageReasons"] = sorted(set(row.get("coverageReasons", [])+["input_prefix_changed_during_audit"]))
            row["coverageReasonDetails"] = coverage_details(row["coverageReasons"])
            row.pop("conditionalAccountDelta", None)
            _write(target, row)
    replacement.replace(path)
    for value in strategies.values():
        value["verifiedExecutionChanged"] = value["verifiedExecutionEqual"] = 0
        value["executionUndetermined"] = value.get("recordedFills", 0)
    counters["executionUndetermined"] += counters["verifiedExecutionChanged"] + counters["verifiedExecutionEqual"]
    counters["verifiedExecutionChanged"] = counters["verifiedExecutionEqual"] = 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线只读校对盘口乱序；不启动采集或交易，不改data。")
    parser.add_argument("--data-dir", type=Path, default=Path("data/live_monitor"))
    parser.add_argument("--output-dir", type=Path, help="必须为data外尚不存在的新目录；默认outputs/book_audit/时间-随机码")
    parser.add_argument("--start", help="北京时间日期或ISO时间（含；显式offset优先）")
    parser.add_argument("--end", help="北京时间末日（含整日）或ISO时间（不含；显式offset优先）")
    args = parser.parse_args(argv)
    try:
        result = audit(args.data_dir, args.output_dir, start=args.start, end=args.end)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"校对未完成：{exc}\n")
    print(f"校对完成：{result['outputDir']}/report.md")
    if not result["verificationValid"]:
        parser.exit(3, "扫描期间原始输入前缀发生变化，本次执行验证结论无效。\n")


if __name__ == "__main__":
    main()
