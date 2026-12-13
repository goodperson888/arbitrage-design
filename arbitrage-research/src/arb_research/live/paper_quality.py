"""Read-only cached evidence views and date-bounded offline audit jobs.

All discovery and archive scanning run in background threads, separate from
market processing. Original journals and financial statistics are untouched.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict, deque
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

from .analysis_checkpoint import HISTORY_GATE, HISTORY_SLICE_SECONDS

def _int(value):
    try:
        return int(value or 0)
    except (ValueError, TypeError):
        return 0


def _json(path, maximum=2 * 1024 * 1024):
    with path.open("rb") as handle:
        raw = handle.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("证据文件超出读取上限")
    return json.loads(raw)


class _AuditCancelled(Exception):
    """The owner requested cancellation; this is not an audit failure."""


class PaperQualityObserver:
    def __init__(self, data_dir: Path | None, reports_dir: Path | None = None):
        self.data_dir = Path(data_dir).resolve() if data_dir else None
        self.reports_dir = Path(reports_dir).resolve() if reports_dir else None
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.offsets = {}
        self.read_progress = dict(phase="waiting", readBytes=0, totalBytes=0, filesDone=0, filesTotal=0)
        self.incidents = OrderedDict()
        self.alerts = deque(maxlen=200)
        self.clock_samples = deque(maxlen=500)
        self.counts = Counter()
        self.max_rollback_us = self.max_span_us = 0
        self.reports = []
        self.report_data = {}
        self.report_signatures = {}
        self.errors = deque(maxlen=20)
        self.status = "waiting"
        self.stop_event = threading.Event()
        self.thread = None
        self.demand = threading.Event()
        self.job_thread = None
        self.audit_process = None
        self.audit_cancel_event = threading.Event()
        self.terminating_processes = set()
        self.session_statuses = []
        self.job = dict(status="idle", message="选择北京时间日期后可只读校对；不修改原收益或胜负。")

    def _consume(self, row):
        kind = row.get("eventType", "")
        at = _int(row.get("receivedTimeUs"))
        self.counts[kind] += 1
        if kind == "CLOCK_SYNC":
            if len(self.clock_samples) == self.clock_samples.maxlen:
                self.counts["clockSampleEvictions"] += 1
            self.clock_samples.append(row)
            outcome = row.get("outcome")
            self.counts["clockSuccesses" if outcome == "success" else
                        "clockFailures" if outcome == "failure" else "clockUnknownOutcomes"] += 1
            self.counts["clockOffsetJumps"] += int(row.get("offsetJump") is True)
            self.counts["clockWallJumps"] += int(row.get("wallClockJump") is True)
        elif kind in {"BOOK_UPDATE_REJECTED", "BOOK_INCIDENT_RECOVERED", "BOOK_INCIDENT_INTERRUPTED"}:
            key = row.get("incidentId")
            if not key:
                return
            old = self.incidents.pop(key, {})
            reject = kind == "BOOK_UPDATE_REJECTED"
            rollback = max(_int(row.get("regressionUs")), _int(row.get("maxRegressionUs")), _int(old.get("maxRollbackUs")))
            start = _int(row.get("firstRejectTimeUs") or row.get("startedUs") or row.get("startUs") or old.get("startedUs") or at)
            last = at if reject else _int(row.get("lastRejectTimeUs") or row.get("lastRejectedUs") or row.get("lastRejectUs") or old.get("lastRejectedUs") or at)
            recovered = at if kind == "BOOK_INCIDENT_RECOVERED" else None
            duration = _int(row.get("durationUs")) or max(0, at - start)
            incident = dict(old, id=key, kind="rejected_update_episode", marketId=row.get("marketId") or old.get("marketId"),
                token=row.get("tokenId") or old.get("token"), connectionId=row.get("connectionId"),
                startedUs=start, lastRejectedUs=last, recoveredUs=recovered,
                observedThroughUs=at, observedSpanMs=duration / 1000, maxRollbackUs=rollback,
                maxRollbackMs=rollback / 1000,
                sourceReceiveDeltaMs=_int(row.get("sourceReceiveOffsetUs")) / 1000
                    if row.get("sourceReceiveOffsetUs") is not None else old.get("sourceReceiveDeltaMs"),
                beforeSourceReceiveDeltaMs=_int(row.get("beforeSourceReceiveOffsetUs")) / 1000
                    if row.get("beforeSourceReceiveOffsetUs") is not None else old.get("beforeSourceReceiveDeltaMs"),
                recoverySourceReceiveDeltaMs=_int(row.get("recoverySourceReceiveOffsetUs")) / 1000
                    if row.get("recoverySourceReceiveOffsetUs") is not None else None,
                sincePreviousAcceptedMs=_int(row.get("sincePreviousAcceptedUs")) / 1000
                    if row.get("sincePreviousAcceptedUs") is not None else old.get("sincePreviousAcceptedMs"),
                rejectedSpanMs=_int(row.get("rejectedSpanUs")) / 1000 if row.get("rejectedSpanUs") is not None else max(0, last - start) / 1000,
                recoveryWaitMs=_int(row.get("recoveryWaitUs")) / 1000 if row.get("recoveryWaitUs") is not None else None,
                rejectedUpdates=max(_int(row.get("rejectedUpdates")), old.get("rejectedUpdates", 0) + int(reject)),
                status="open" if reject else "recovered" if recovered else "interrupted",
                message="后续盘口已恢复按来源时间推进" if recovered else "已拒绝较旧更新；时段交集不证明成交变化。",
                durationIsLowerBound=not bool(recovered), evidence=row.get("evidence"))
            self.incidents[key] = incident
            self.max_rollback_us = max(self.max_rollback_us, rollback)
            self.max_span_us = max(self.max_span_us, duration)
            if not old and reject:
                self.counts["incidentCount"] += 1
            if len(self.incidents) > 2000:
                self.incidents.popitem(last=False)
                self.counts["incidentDetailEvictions"] += 1
        else:
            self.alerts.append(row)

    def _refresh_logs(self):
        if self.data_dir is None:
            return
        root = self.data_dir / "quality"
        statuses = []
        for path in sorted(root.glob("status-*.json")):
            if not path.is_symlink():
                try:
                    status = _json(path, 64 * 1024)
                    if status.get("dropped") or status.get("writeErrors") or status.get("drainIncomplete") or status.get("evidenceComplete") is False:
                        statuses.append(status)
                except (OSError, ValueError):
                    statuses.append(dict(sessionId=path.stem[7:], evidenceComplete=False,
                        lastError="会话证据状态文件无法读取"))
        with self.lock:
            self.session_statuses = statuses
        paths = sorted(path for path in root.glob("date=*/*.ndjson") if not path.is_symlink() and path.is_file()) if root.exists() else []
        sizes = {path: path.stat().st_size for path in paths}
        total_bytes = sum(sizes.values())
        read_bytes = sum(item[1] for item in self.offsets.values())
        self.read_progress = dict(phase="reading", readBytes=read_bytes, totalBytes=total_bytes,
            filesDone=sum(path in self.offsets and self.offsets[path][1] == sizes[path] for path in paths), filesTotal=len(paths))
        budget = 4 * 1024 * 1024
        deadline = time.perf_counter() + HISTORY_SLICE_SECONDS
        complete = True
        for path in paths:
            if path.is_symlink():
                continue
            stat = path.stat()
            identity, offset = self.offsets.get(path, ((stat.st_dev, stat.st_ino), 0))
            if identity != (stat.st_dev, stat.st_ino) or stat.st_size < offset:
                raise ValueError("异常证据日志被替换或截断，不能按完整证据展示")
            if offset == stat.st_size:
                continue
            if budget <= 0 or time.perf_counter() >= deadline:
                complete = False
                break
            with path.open("rb") as handle:
                handle.seek(offset)
                while budget > 0:
                    line = handle.readline(256 * 1024)
                    if len(line) == 256 * 1024 and not line.endswith(b"\n"):
                        raise ValueError("异常证据单行超过256KiB")
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        complete = False
                        break
                    row = json.loads(line)
                    with self.lock:
                        self._consume(row)
                    offset = handle.tell()
                    self.offsets[path] = identity, offset
                    budget -= len(line)
                    if time.perf_counter() >= deadline:
                        break
            self.offsets[path] = identity, offset
            self.read_progress = dict(self.read_progress, readBytes=sum(item[1] for item in self.offsets.values()))
            if offset < stat.st_size:
                complete = False
        self.status = "ready" if complete else "replaying"
        self.read_progress = dict(self.read_progress, phase="ready" if complete else "reading")

    def _refresh_reports(self):
        if not self.reports_dir or not self.reports_dir.exists():
            return
        paths = sorted((p for p in self.reports_dir.glob("*/summary.json")
                        if not p.is_symlink() and not p.parent.is_symlink()),
                       key=lambda p: p.stat().st_mtime_ns, reverse=True)
        reports = []
        for path in paths:
            if len(reports) >= 10:
                break
            key = path.parent.name
            marker = path.parent.parent / f".{key}.job.json"
            marker_state = _json(marker, 64 * 1024) if marker.exists() and not marker.is_symlink() else None
            with self.lock:
                if key == self.job.get("jobId"):
                    marker_state = dict(self.job)
            if marker_state and marker_state.get("status") in {"running", "cancelling"}:
                continue
            signature = (path.stat().st_mtime_ns, path.stat().st_size,
                         marker.stat().st_mtime_ns if marker_state else None)
            if self.report_signatures.get(key) != signature:
                summary = _json(path)
                if self.data_dir is None or Path(summary.get("dataDir", "")).resolve() != self.data_dir:
                    continue
                interrupted = marker_state and marker_state.get("status") != "completed"
                if interrupted:
                    # A process can finish writing summary.json just as Stop is
                    # clicked. Never expose that interrupted run as verified.
                    summary = dict(summary, verificationValid=False, reportUsable=False,
                                   partialReport=marker_state.get("partialReport", True),
                                   jobStatus=marker_state.get("status"))
                strategies, checks, incidents = {}, defaultdict(list), []
                intersections = defaultdict(list)
                details_complete = True
                for name in ("strategies.ndjson", "execution_checks.ndjson", "disorder_incidents.ndjson", "decision_execution_intersections.ndjson"):
                    artifact = path.with_name(name)
                    if not artifact.exists() or artifact.is_symlink():
                        continue
                    with artifact.open("rb") as handle:
                        consumed, records = 0, 0
                        while True:
                            line = handle.readline(2 * 1024 * 1024 + 1)
                            if not line:
                                break
                            if len(line) > 2 * 1024 * 1024:
                                raise ValueError("校对报告单行超出读取上限")
                            consumed += len(line)
                            records += 1
                            if consumed > 8 * 1024 * 1024 or records > 2000:
                                details_complete = False
                                break
                            row = json.loads(line)
                            if name == "strategies.ndjson":
                                strategies[row["strategyId"]] = row
                            elif name == "execution_checks.ndjson":
                                checks[row["strategyId"]].append(row)
                            elif name == "decision_execution_intersections.ndjson":
                                intersections[row["strategyId"]].append(row)
                            else:
                                incidents.append(row)
                value = dict(id=key, generatedAtUs=path.stat().st_mtime_ns // 1000,
                    status=marker_state.get("status") if interrupted else
                        "completed" if summary.get("verificationValid") else "invalid",
                    summary=summary, limitations=summary.get("limitations", []),
                    detailScanComplete=details_complete, detailLimitPerArtifact=2000,
                    incidents=incidents[:100])
                with self.lock:
                    self.report_data[key] = dict(public=value, strategies=strategies,
                        checks=dict(checks), incidents=incidents, intersections=dict(intersections))
                    self.report_signatures[key] = signature
            if key in self.report_data:
                reports.append(self.report_data[key]["public"])
        with self.lock:
            self.reports = reports
            active = {r["id"] for r in reports}
            self.report_data = {key: value for key, value in self.report_data.items() if key in active}

    def refresh(self):
        with self.refresh_lock:
            if self.status == "error":
                return
            try:
                self._refresh_logs()
                self._refresh_reports()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.status = "error"
                message = f"{type(exc).__name__}: {exc}"
                if not self.errors or self.errors[-1] != message:
                    self.errors.append(message)

    def start(self, *, lazy=False):
        if not lazy:
            self.demand.set()
        def run():
            while not self.stop_event.is_set():
                if not self.demand.wait(.2):
                    continue
                with HISTORY_GATE:
                    self.refresh()
                self.stop_event.wait(.2 if self.status == "replaying" else 2)
        self.thread = threading.Thread(target=run, daemon=True, name="paper-quality-reader")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.cancel_audit(reason="服务停止，后台校对已停止；原数据未修改。")
        if self.job_thread and self.job_thread is not threading.current_thread():
            self.job_thread.join(timeout=5)
        if self.thread:
            self.thread.join(timeout=3)

    def _persist_job(self):
        """Persist only this generated run's status, outside the input data."""
        with self.lock:
            row = dict(self.job, dataDir=str(self.data_dir))
            if not self.reports_dir or not row.get("jobId"):
                return
            self.reports_dir.mkdir(parents=True, exist_ok=True)
            target = self.reports_dir / f".{row['jobId']}.job.json"
            temporary = target.with_name(target.name + "." + uuid4().hex + ".tmp")
            temporary.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(temporary, target)

    def _terminate_audit_process(self, process):
        """Bound cancellation without blocking the dashboard request thread."""
        with self.lock:
            if process in self.terminating_processes or process.poll() is not None:
                return
            self.terminating_processes.add(process)
        def terminate():
            try:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                with self.lock:
                    self.errors.append(f"校对子进程停止异常：{type(exc).__name__}: {exc}")
            finally:
                with self.lock:
                    self.terminating_processes.discard(process)
        threading.Thread(target=terminate, daemon=True, name="paper-audit-cancel").start()

    def cancel_audit(self, job_id=None, *, reason=None):
        with self.lock:
            if job_id is not None and job_id != self.job.get("jobId"):
                raise RuntimeError("该校对任务已变化，请刷新后停止当前任务")
            if self.job.get("status") not in {"running", "cancelling"}:
                return dict(self.job)
            self.audit_cancel_event.set()
            self.job.setdefault("cancelRequestedAtUs", time.time_ns() // 1000)
            self.job.update(status="cancelling",
                message=reason or "正在停止历史校对；实时监控和采集继续运行。",
                verificationValid=False, reportUsable=False)
            process = self.audit_process
            try:
                self._persist_job()
            except OSError as exc:
                self.errors.append(f"校对停止状态保存失败：{exc}")
            result = dict(self.job)
        if process is not None:
            self._terminate_audit_process(process)
        return result

    def _run_audit(self, output, start, end, progress):
        # A separate, lower-priority interpreter avoids putting the CPU-heavy
        # archive replay on the monitor's interpreter/GIL.
        env = dict(os.environ)
        source_root = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = source_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        command = [sys.executable, "-u", "-m", "arb_research.live.book_audit", "--data-dir", str(self.data_dir),
                   "--output-dir", str(output), "--start", start, "--end", end]
        options = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                       errors="replace", env=env)
        if os.name == "nt":
            options["creationflags"] = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW
        if self.audit_cancel_event.is_set() or self.stop_event.is_set():
            raise _AuditCancelled()
        process = subprocess.Popen(command, **options)
        with self.lock:
            self.audit_process = process
            stopping = self.audit_cancel_event.is_set() or self.stop_event.is_set()
        if stopping:
            self._terminate_audit_process(process)
        if os.name != "nt" and hasattr(os, "setpriority"):
            try:
                os.setpriority(os.PRIO_PROCESS, process.pid, 10)
            except (OSError, ProcessLookupError):
                pass
        try:
            for line in process.stdout:
                progress(line.rstrip()[:1000])
            code = process.wait()
        finally:
            if process.poll() is None:
                self._terminate_audit_process(process)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if process.stdout:
                process.stdout.close()
            with self.lock:
                if self.audit_process is process and process.poll() is not None:
                    self.audit_process = None
        if self.audit_cancel_event.is_set() or self.stop_event.is_set():
            raise _AuditCancelled()
        if code not in {0, 3}:
            raise RuntimeError(f"校对子进程退出（{code}）；请查看进度信息和独立报告目录")
        return _json(output / "summary.json")

    def start_audit(self, start, end):
        if not self.data_dir or not self.reports_dir:
            raise ValueError("当前服务未配置可校对的数据目录")
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            if len(start) != 10 or len(end) != 10:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("开始和结束日期必须为YYYY-MM-DD") from None
        if not 0 <= (last - first).days <= 30:
            raise ValueError("单次网页校对请选择1～31天，可分批运行")
        with self.lock:
            if self.stop_event.is_set():
                raise RuntimeError("服务正在停止，不能启动新的校对")
            if (self.job.get("status") in {"running", "cancelling"}
                    or self.job_thread and self.job_thread.is_alive()
                    or self.audit_process is not None and self.audit_process.poll() is None):
                raise RuntimeError("已有只读校对运行或停止中，请等待结束")
            key = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
            self.audit_cancel_event = threading.Event()
            self.job = dict(status="running", jobId=key, startedAtUs=time.time_ns() // 1000,
                start=start, end=end, message="后台只读校对运行中；不会回写原账本。",
                verificationValid=False, reportUsable=False)
            try:
                self._persist_job()
            except OSError as exc:
                self.job.update(status="failed", message=f"校对输出目录不可写：{exc}")
                raise ValueError("校对输出目录不可写，请检查磁盘和权限") from exc
        def run():
            def progress(message):
                with self.lock:
                    if not self.audit_cancel_event.is_set():
                        self.job["message"] = str(message)
            try:
                result = self._run_audit(self.reports_dir / key, start, end, progress)
                with self.lock:
                    if self.audit_cancel_event.is_set() or self.stop_event.is_set():
                        raise _AuditCancelled()
                    valid = result.get("verificationValid") is True
                    self.job.update(status="completed" if valid else "failed", verificationValid=valid,
                        reportUsable=valid, partialReport=False, reportId=key,
                        message="校对完成；原账本、收益和胜负保持不变。" if valid else
                            "校对已结束，但输入一致性未通过；报告不能作为已验证结论。",
                        finishedAtUs=time.time_ns() // 1000)
                    self._persist_job()
                self.refresh()
            except Exception as exc:
                with self.lock:
                    cancelled = isinstance(exc, _AuditCancelled) or self.audit_cancel_event.is_set() or self.stop_event.is_set()
                    self.job.update(status="cancelled" if cancelled else "failed", reportId=key,
                        verificationValid=False, reportUsable=False, partialReport=True,
                        message="历史校对已停止；部分输出保留，不能作为校对完成的结论。实时监控和采集不受影响。" if cancelled else
                            f"校对失败：{type(exc).__name__}: {exc}",
                        finishedAtUs=time.time_ns() // 1000)
                    try:
                        self._persist_job()
                    except OSError as marker_error:
                        self.errors.append(f"校对状态保存失败：{marker_error}")
                self.refresh()
        with self.lock:
            self.job_thread = threading.Thread(target=run, daemon=True, name="paper-book-audit")
            self.job_thread.start()
            return dict(self.job)

    def progress(self):
        result = dict(self.read_progress, status=self.status)
        total = result["totalBytes"]
        result["percent"] = min(100, result["readBytes"] / total * 100) if total else None
        return result

    def query(self, runtime=None, account=None):
        self.demand.set()
        with self.lock:
            runtime = runtime or {}
            journal = runtime.get("journal") or runtime
            # Runtime diagnostics are current-session counts; archive counts are
            # separate and never summed into them (which would double-count).
            counts = dict(self.counts)
            incidents = list(reversed(list(self.incidents.values())))[:100]
            summary = dict(rejectedUpdates=counts.get("BOOK_UPDATE_REJECTED", 0),
                incidentCount=counts.get("incidentCount", 0),
                openIncidents=sum(i["status"] == "open" for i in self.incidents.values())
                    if not counts.get("incidentDetailEvictions") else None,
                maxRollbackMs=self.max_rollback_us / 1000, maxObservedSpanMs=self.max_span_us / 1000,
                queueDropped=_int(journal.get("dropped") or journal.get("queueDropped")),
                writeErrors=_int(journal.get("writeErrors")),
                incidentDetailEvictions=counts.get("incidentDetailEvictions", 0))
            data = dict(meta=dict(status=self.status, complete=self.status == "ready", readOnly=True, progress=self.progress(),
                message="已记录证据的观察结果；无异常记录不等于已证明无影响。",
                errors=list(self.errors), recentIncidentLimit=100, retainedIncidentLimit=2000),
                runtime=runtime, summary=summary, incidents=incidents,
                historicalLoggingGaps=list(self.session_statuses),
                clockSync=dict(samples=list(reversed(self.clock_samples))[:50],
                    summary=dict(total=counts.get("CLOCK_SYNC", 0),
                        successes=counts.get("clockSuccesses", 0), failures=counts.get("clockFailures", 0),
                        offsetJumps=counts.get("clockOffsetJumps", 0), wallClockJumps=counts.get("clockWallJumps", 0),
                        unknownOutcomes=counts.get("clockUnknownOutcomes", 0)),
                    retainedLimit=500, displayLimit=50, retainedSamples=len(self.clock_samples),
                    evictedSamples=counts.get("clockSampleEvictions", 0), countScope="read_archive_rows"),
                alerts=list(reversed(self.alerts))[:50], reports=list(self.reports), audit=dict(self.job))
            if account is not None:
                self._account(data, account)
                for field in ("incidents", "alerts", "reports", "clockSync"):
                    data.pop(field, None)
                if not account.get("meta", {}).get("complete", False):
                    data["meta"].update(complete=False, accountReplayStatus=account.get("meta", {}).get("status"),
                        accountReplayError=account.get("meta", {}).get("error"),
                        message="账本回读未完成，当前订单证据为部分结果。")
            return data

    def _account(self, data, account):
        key = account["metrics"]["accountId"]
        checks, audit_intersections, report_summary = {}, {}, None
        for public in self.reports:
            report = self.report_data[public["id"]]
            if key in report["strategies"]:
                if public["summary"].get("verificationValid"):
                    for hit in report["intersections"].get(key, []):
                        identity = tuple(hit.get(field) for field in ("marketId", "tokenId", "kind",
                            "decisionUs", "executionUs", "divergenceStartUs", "divergenceEndUs"))
                        audit_intersections.setdefault(identity, hit)
                if report_summary is None:
                    report_summary = dict(report["strategies"][key], reportId=public["id"],
                        verificationValid=public["summary"].get("verificationValid", False))
                for check in reversed(report["checks"].get(key, [])):
                    checks.setdefault((check.get("marketId"), _int(check.get("executionUs"))),
                                      (check, public["summary"].get("verificationValid", False)))
        orders = []
        for trade in account.get("trades", []):
            market, at = trade.get("marketId"), _int(trade.get("executionUs"))
            evidence = trade.get("executionEvidence") or {}
            begin = _int(evidence.get("decisionUs") or trade.get("decisionUs") or at)
            token = (evidence.get("bookQuality") or {}).get("tokenId")
            related = [i for i in self.incidents.values() if i.get("marketId") == market
                       and (not token or i.get("token") == token)
                       and i["startedUs"] <= at and (i.get("recoveredUs") or i["observedThroughUs"]) >= begin]
            historical = [i for i in audit_intersections.values() if i.get("kind") == "FILLED"
                          and i.get("marketId") == market and _int(i.get("executionUs")) == at]
            for hit in historical:
                related.append(dict(id=f"audit:{hit['orderAuditId']}:{hit['intervalId']}",
                    kind="hypothetical_book_divergence", marketId=market, token=hit.get("tokenId"),
                    startedUs=hit["divergenceStartUs"], observedThroughUs=hit.get("divergenceEndUs"),
                    recoveredUs=hit.get("divergenceEndUs") if hit.get("closeReason") == "books_converged" else None,
                    observedSpanMs=(_int(hit.get("divergenceEndUs")) - hit["divergenceStartUs"]) / 1000
                        if hit.get("divergenceEndUs") else None,
                    status="recovered" if hit.get("closeReason") == "books_converged" else "interrupted",
                    message=hit["conclusion"], decisionIntersects=hit.get("decisionIntersects"),
                    executionIntersects=hit.get("executionIntersects")))
            record, valid = checks.get((market, at), ({}, False))
            audit_status = record.get("status") if valid else "无法判定"
            status = evidence.get("status", "undetermined")
            session = (evidence.get("bookQuality") or {}).get("sessionId")
            session_gap = next((s for s in self.session_statuses if s.get("sessionId") == session), None)
            if session_gap and status == "clean":
                status = "undetermined"
            if related or audit_status == "已验证执行变化":
                status = "observed_anomaly"
            message = "历史证据不足，不能判断该单成交是否受影响。"
            if evidence:
                message = "展示实际模拟执行时的记录；未见异常仍不代表实盘成交保证。"
            if related:
                message = "订单时段与已记录乱序重叠；交集不代表已证实改变成交。"
            orders.append(dict(orderId=f"{key}:{market}:{at}", marketId=market, entryUs=at,
                side=trade.get("side"), status=status, message=message, incidents=related[:10],
                executionEvidence=evidence, auditStatus=audit_status,
                historicalLoggingGap=session_gap,
                auditReasons=record.get("coverageReasonDetails", []),
                auditCompared=bool(record), auditVerificationValid=bool(valid),
                pnl=trade.get("pnl"), won=trade.get("won")))
        data.update(accountId=key, orders=orders, ordersPage=account.get("tradesPage"),
            counts=dict(account.get("executionCounts", {})),
            diagnostics=account.get("executionDiagnostics", [])[:50],
            historicalAudit=report_summary,
            coverage=dict(status="observed_only" if any(t.get("executionEvidence") for t in account.get("trades", [])) else "undetermined",
                message="新版本记录执行条件；旧单缺少证据不会补标为正常。异常与盈亏分别统计。"),
            executionModel=dict(message="独立策略按所选批次模拟：限价、手续费、盘口时效和完整预算深度分别检查；执行延迟以该批次及每笔订单证据为准。",
                limitations=["多个策略独立使用相同深度，尚未扣减彼此流动性。",
                             "交易所排队、拒单、网络往返与其他参与者抢单未实盘验证。",
                             "异常日志只记录观察事实；历史采样缺口不能补造。",
                             "校对状态不改写原订单胜负、资金、收益或手续费。" ]))
