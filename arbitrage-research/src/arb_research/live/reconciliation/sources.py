"""Bounded, read-only source adapters. Never instantiate the live Store here."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
import zlib

from .follow import TIMES, context, reason_evidence, valid
from .order_evidence import LOCAL, event_reasons, project


MAX_BODY = 2 * 1024 * 1024
KINDS = ("bundles", "instances", "orders", "fills", "positions")
PAPER_KINDS = {"ACCOUNT_STARTED", "ATTEMPT", "FILLED", "SETTLED", "NO_FILL", "RESIZE_REJECTED"}
EVENT_KINDS = (*LOCAL, "ATTEMPT", "RISK_REJECTED", "LIVE_PAUSED", "INSTANCE_STOPPED", "STRATEGY_ACTIVATED", "LIVE_ENABLED", "PROCESS_STARTED")


class ScanLimit(ValueError):
    pass


def _scalars(value, keys):
    if not isinstance(value, dict):
        return {}
    return {key: item for key in keys if key in value and ((item := value.get(key)) is None or
            isinstance(item, (bool, int, float)) or isinstance(item, str) and len(item) <= 1024)}


def _market(value):
    result = _scalars(value, ("marketId", "slug", "conditionId", "startUs", "endUs"))
    tokens = value.get("tokenByOutcome") if isinstance(value, dict) else None
    if isinstance(tokens, dict):
        result["tokenByOutcome"] = _scalars(tokens, ("UP", "DOWN"))
    return result


def _evidence(value):
    result = _scalars(value, ("decisionId", "definitionHash", "sourceHash", "configHash", "contentHash",
                              "budget", "step", "initialCapital", "decisionUs", "submittedUs",
                              "acknowledgedUs", "confirmedUs", "exchangeExecutionUs", "amountMode", "cap"))
    if isinstance(value, dict):
        if ctx := context(value.get('comparisonContext')):
            result['comparisonContext'] = ctx
        if reason := reason_evidence(value.get('reasonEvidence')):
            result['reasonEvidence'] = reason
    return result


def _entity(kind, value):
    if kind == "bundles":
        return dict(strategy=_scalars(value.get("strategy"), ("id", "name")),
                    provenance=_scalars(value.get("provenance"), ("source", "accountId", "registryFingerprint")),
                    runtime=_scalars(value.get("runtime"), ("sourceHash",)), sizing=_scalars(value.get("sizing"), ("mode",)),
                    **_scalars(value, ("definitionHash", "contentHash")))
    keys = {"instances": ("id", "contentHash", "createdUs", "configHash", "status"),
            "orders": ("id", "instanceId", "side", "tokenId", "budget", "status", "remoteId", "createdUs", "decisionId"),
            "fills": ("id", "orderId", "status", "quantity", "price", "principal", "fee"),
            "positions": ("id", "orderId", "instanceId", "status", "quantity", "cost", "fee", "pnl")}[kind]
    result = _scalars(value, keys)
    if kind == "orders":
        result.update(market=_market(value.get("market")), comparisonEvidence=_evidence(value.get("comparisonEvidence")),
                      audit=project(value))
        ev = result['comparisonEvidence']
        if ctx := context(value.get('comparisonContext') or ev.get('comparisonContext'),
                          result['market'].get('startUs'), ev.get('decisionUs')):
            result['comparisonContext'] = ctx
    if kind == 'positions':
        result.update({k:value[k] for k in TIMES if valid(value.get(k))})
    return result


def resolve_v2_path(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 4096:
        raise ValueError("请选择本机实盘V2数据目录或live-v2.sqlite3")
    raw = raw.strip()
    if raw.startswith(("//", "\\\\")) or "://" in raw:
        raise ValueError("只支持同机本地磁盘，不能直接读取网络共享SQLite")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("实盘数据路径必须是绝对路径")
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            raise ValueError("不能直接读取网络映射盘上的SQLite")
    try:
        # Links can hide a remote target even when the displayed path looks local.
        for component in (path, *path.parents):
            if component.is_symlink() or (hasattr(component, "is_junction") and component.is_junction()):
                raise ValueError("数据路径不能经过符号链接或目录联接，请选择真实本地目录")
        path = path.resolve(strict=True)
        if path.is_dir():
            database = path / "live-v2.sqlite3"
            if database.is_symlink() or (hasattr(database, "is_junction") and database.is_junction()):
                raise ValueError("实盘数据库不能是符号链接")
            path = database.resolve(strict=True)
        if not path.is_file() or path.name != "live-v2.sqlite3":
            raise ValueError("请选择包含live-v2.sqlite3的目录或该数据库文件")
        if str(path).startswith(("//", "\\\\")):
            raise ValueError("只支持同机本地磁盘")
        if os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            raise ValueError("不能读取网络映射盘")
    except OSError as exc:
        raise ValueError("实盘V2数据库不存在或不可读") from exc
    return path


def _decode(body, budget=None):
    if isinstance(body, bytes) and body[:1] == b"Z":
        decoder = zlib.decompressobj()
        raw = decoder.decompress(body[1:], MAX_BODY + 1)
        if len(raw) > MAX_BODY or decoder.unconsumed_tail or not decoder.eof:
            raise ValueError("记录解压后超过限制或压缩记录损坏")
    else:
        raw = body
        if not isinstance(raw, (str, bytes)) or len(raw) > MAX_BODY:
            raise ValueError("记录超过限制")
    if budget is not None:
        budget[0] -= len(raw)
        if budget[0] < 0:
            raise ScanLimit("本轮解码超过总字节限制")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("记录不是JSON对象")
    return value


def read_v2(path: Path, *, max_entities=20000, max_events=50000, max_decoded_bytes=32 * 1024 * 1024) -> dict:
    """One SQLite transaction includes WAL changes without creating source files."""
    result = {kind: {} for kind in KINDS}
    coverage = dict(complete=True, entityLimit=max_entities, eventLimit=max_events, counts={}, warnings=[])
    result.update(path=str(path), events=[], coverage=coverage)
    deadline = time.monotonic() + 4
    budget = [max_decoded_bytes]
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        connection.execute("BEGIN")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "state" not in tables or "events" not in tables:
            raise ValueError("该文件不是受支持的实盘V2数据库")
        if "entities" in tables:
            remaining = max_entities
            for kind in KINDS:
                # Count is indexed by the composite primary key, not decoded body size.
                count = connection.execute("SELECT count(*) FROM entities WHERE kind=?", (kind,)).fetchone()[0]
                coverage["counts"][kind] = count
                cursor = connection.execute(
                    "SELECT id,CASE WHEN length(body)<=? THEN body END FROM entities WHERE kind=? ORDER BY at_us DESC,id LIMIT ?",
                    (MAX_BODY, kind, remaining + 1))
                taken = 0
                for key, body in cursor:
                    if taken >= remaining or time.monotonic() > deadline:
                        raise ScanLimit("实盘实体读取达到数量或时间上限")
                    try:
                        result[kind][str(key)] = _entity(kind, _decode(body, budget))
                        taken += 1
                    except ScanLimit:
                        raise
                    except (ValueError, TypeError, zlib.error, UnicodeError) as exc:
                        coverage["complete"] = False
                        coverage["warnings"].append(f"实盘{kind}记录损坏：{type(exc).__name__}")
                remaining = max(0, remaining - taken)
        else:
            row = connection.execute("SELECT CASE WHEN length(body)<=? THEN body END FROM state WHERE id=1", (MAX_BODY,)).fetchone()
            state = _decode(row[0], budget) if row else {}
            remaining = max_entities
            for kind in KINDS:
                values = state.get(kind, {})
                if not isinstance(values, dict):
                    raise ValueError("实盘旧版state格式不支持")
                coverage["counts"][kind] = len(values)
                result[kind] = {key: _entity(kind, value) for key, value in list(values.items())[:remaining] if isinstance(value, dict)}
                remaining -= len(result[kind])
                if len(result[kind]) < len(values):
                    coverage["complete"] = False
                    coverage["warnings"].append("旧版实盘state超出读取上限")
        placeholders = ",".join("?" for _ in EVENT_KINDS)
        rows = connection.execute(
            f"SELECT seq,at_us,kind,CASE WHEN length(body)<=? THEN body END FROM events WHERE kind IN ({placeholders}) ORDER BY seq DESC LIMIT ?",
            (MAX_BODY, *EVENT_KINDS, max_events + 1))
        for seq, at, kind, body in rows:
            if len(result["events"]) >= max_events or time.monotonic() > deadline:
                raise ScanLimit("实盘必要事件达到数量或时间上限")
            try:
                details = _decode(body, budget)
                compact = _scalars(details, ("instanceId", "mode", "decisionId", "side"))
                if kind == "ATTEMPT":
                    compact["account"] = _compact_account(details.get("account"))
                if kind in LOCAL:
                    compact.update(_scalars(details, ('orderId',)))
                    compact['audit'] = project(dict(details, rejectStage=kind))
                if kind in LOCAL or kind == "RISK_REJECTED":
                    stages = ('pre_sign', 'pre_send', 'preflight', 'prepare', *LOCAL)
                    compact.update({k: details[k] for k in ('stage', 'blockingStage', 'phase', 'rejectionStage', 'rejectStage')
                                    if details.get(k) in stages})
                    compact['reasons'] = event_reasons(details)
                    if isinstance(details.get('reasonEvidence'), dict):
                        compact['reasonEvidence'] = _scalars(details['reasonEvidence'], ('available', 'matched', 'inputCount'))
                    if details.get('riskStatus') in ('blocked', 'allowed', 'unknown'):
                        compact['riskStatus'] = details['riskStatus']
                    if isinstance(details.get("market"), dict):
                        compact["market"] = _market(details["market"])
                result["events"].append(dict(seq=seq, atUs=at, type=kind, details=compact))
            except ScanLimit:
                raise
            except (ValueError, TypeError, zlib.error, UnicodeError):
                coverage["complete"] = False
                coverage["warnings"].append("实盘历史事件损坏")
        connection.rollback()
    except ScanLimit as exc:
        coverage["complete"] = False
        coverage["warnings"].append(str(exc))
    except sqlite3.OperationalError as exc:
        if "interrupted" not in str(exc).lower():
            raise
        coverage["complete"] = False
        coverage["warnings"].append("SQLite扫描达到时间限制，覆盖不完整")
    finally:
        connection.close()
    result["events"].reverse()
    coverage["counts"]["eventsRead"] = len(result["events"])
    coverage["decodedBytes"] = max_decoded_bytes - max(0, budget[0])
    coverage["warnings"] = list(dict.fromkeys(coverage["warnings"]))
    return result


def _compact_account(account):
    if not isinstance(account, dict):
        return {}
    out = _scalars(account, ("id", "rule", "sizing", "step", "startedUs", "cash", "initialCapital"))
    for key in ("pending", "position"):
        value = account.get(key)
        if isinstance(value, dict):
            out[key] = _scalars(value, ("side", "budget", "cap", "decisionUs", "dueUs", "executionUs", "decisionVwap",
                                       "vwap", "quantity", "cost", "fee", "step", "decisionId"))
            out[key].update(market=_market(value.get("market")), comparisonEvidence=_evidence(value.get("comparisonEvidence")))
            if ctx := context(value.get('comparisonContext'), out[key]['market'].get('startUs'), value.get('decisionUs')):
                out[key]['comparisonContext'] = ctx
    return out


class PaperJournalReader:
    """Read appended complete lines, keeping a bounded compact decision history."""
    def __init__(self, path: Path, *, max_bytes=8 * 1024 * 1024, max_events=50000, max_retained_bytes=32 * 1024 * 1024):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.max_events = max_events
        self.max_retained_bytes = max_retained_bytes
        self.retained_bytes = 0
        self.offset = 0
        self.identity = None
        self.events = []
        self.initial_capital = {}
        self.permanent_warnings = set()
        self.discarding_oversized = False
        self.first_decision_us = None
        self.last_decision_us = None

    def read(self):
        warnings = set(self.permanent_warnings)
        try:
            stat = self.path.stat()
        except OSError:
            return self.events, dict(complete=False, warnings=["纸上日志不存在或不可读"], bytesRead=self.offset)
        identity = (stat.st_dev, stat.st_ino)
        if self.identity is not None and (identity != self.identity or stat.st_size < self.offset):
            self.permanent_warnings.add("纸上日志被替换或截断，需重新关联后重新读取")
            return self.events, dict(complete=False, warnings=sorted(self.permanent_warnings), bytesRead=self.offset)
        self.identity = identity
        consumed = 0
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            while consumed < self.max_bytes:
                line_start = stream.tell()
                line = stream.readline(MAX_BODY + 1)
                if not line:
                    break
                consumed += len(line)
                if self.discarding_oversized:
                    self.discarding_oversized = not line.endswith(b"\n")
                    self.offset = stream.tell()
                    continue
                if len(line) > MAX_BODY:
                    # Skip oversized records in bounded chunks. Never decode or retain them.
                    self.discarding_oversized = not line.endswith(b"\n")
                    self.offset = stream.tell()
                    self.permanent_warnings.add("纸上日志有超长记录被跳过，历史证据不完整")
                    continue
                if not line.endswith(b"\n"):
                    # An in-progress final write must be retried from its initial byte.
                    self.offset = line_start
                    warnings.add("纸上日志末行尚未写完，等待下一轮")
                    break
                self.offset = stream.tell()
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    self.permanent_warnings.add("纸上日志含损坏行，历史证据不完整")
                    continue
                if row.get("type") not in PAPER_KINDS:
                    continue
                account = _compact_account(row.get("account"))
                row = _scalars(row, ("type", "atUs", "fingerprint", "accountId", "marketId", "side", "budget",
                                     "cost", "quantity", "vwap", "fee", "pnl", "winner", "won", "decisionId")) | dict(
                                         account=account, comparisonEvidence=_evidence(row.get("comparisonEvidence")))
                key = str(row.get("accountId", account.get("id", "")))
                if row.get("type") == "ACCOUNT_STARTED":
                    if key in self.initial_capital or len(self.initial_capital) < 20000:
                        self.initial_capital[key] = account.get("initialCapital", account.get("cash"))
                    else:
                        self.permanent_warnings.add("纸上账户数超过资本证据缓存上限")
                row["_initialCapital"] = self.initial_capital.get(key)
                pending = account.get("position") or account.get("pending") or {}
                decision = pending.get("decisionUs")
                if isinstance(decision, int) and not isinstance(decision, bool) and decision >= 0:
                    self.first_decision_us = decision if self.first_decision_us is None else min(self.first_decision_us, decision)
                    self.last_decision_us = decision if self.last_decision_us is None else max(self.last_decision_us, decision)
                row["_cacheBytes"] = len(json.dumps(row, ensure_ascii=False))
                self.events.append(row)
                self.retained_bytes += row["_cacheBytes"]
        removed = 0
        while len(self.events) - removed > self.max_events or self.retained_bytes > self.max_retained_bytes:
            self.retained_bytes -= self.events[removed]["_cacheBytes"]
            removed += 1
        if removed:
            self.events = self.events[removed:]
            self.permanent_warnings.add("纸上历史超过比较缓存上限，早期记录未覆盖")
        warnings.update(self.permanent_warnings)
        if self.offset < stat.st_size:
            warnings.add("纸上日志仍有读取积压")
        return self.events, dict(complete=not warnings, warnings=sorted(warnings), bytesRead=self.offset,
                                 fileBytes=stat.st_size, eventsRetained=len(self.events), retainedBytes=self.retained_bytes,
                                 firstDecisionUs=self.first_decision_us, lastDecisionUs=self.last_decision_us)
