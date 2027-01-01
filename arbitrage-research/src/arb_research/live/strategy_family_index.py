"""Read-only strategy-family index.

The dashboard builds this index from paper-trading account journals passed by
the launcher.  The CSV reader remains only for explicit offline tests and
never runs in the customer dashboard when paper journals are available.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json
import lzma
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterable


DEFAULT_SOURCE_NAMES = (
    "T123_strategy_candidates.csv.xz",
    "T123_strategy_candidates.csv.gz",
    "T123_分类候选_两延迟交集.csv",
)
GROUP_MODES = {"mirror", "rotation", "core", "variant"}
# Paper journals are append-only and can change while the dashboard is open.
# Rebuilding the whole read model on every poll makes the page look stuck and
# needlessly competes with the monitor.  A short debounce keeps the previous
# complete index available while a refresh runs in the background.
REBUILD_DEBOUNCE_SECONDS = 10.0
INDEX_SCHEMA_VERSION = 4


def _rotation(word: str) -> str:
    word = str(word or "")
    return min((word[i:] + word[:i] for i in range(len(word))), default=word)


def _mirror(word: str) -> str:
    inverse = str(word or "").translate(str.maketrans("AB", "BA"))
    return min(_rotation(word), _rotation(inverse))


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}_{hashlib.sha1(value.encode('utf-8')).hexdigest()[:16]}"


def family_keys(row: dict[str, str]) -> dict[str, str]:
    """Return stable grouping keys for the old CSV format."""
    ref = str(row.get("ref", ""))
    mode = str(row.get("mode", ""))
    word = str(row.get("word", ""))
    variant = "|".join(str(row.get(k, "")) for k in ("minutes", "offset", "ref", "word", "mode"))
    core = "|".join((ref, mode, word))
    rotation = "|".join((ref, mode, _rotation(word)))
    mirror = "|".join((ref, mode, _mirror(word)))
    return {"variant_id": _stable_id("v", variant), "core_id": _stable_id("c", core),
            "rotation_family_id": _stable_id("r", rotation), "mirror_family_id": _stable_id("m", mirror)}


def _number(value: Any, default: float | None = None) -> float | None:
    if value in (None, "", "—"):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(value: Any, default: int | None = None) -> int | None:
    number = _number(value, None)
    return default if number is None else int(number)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _strategy_display_name(account: dict[str, Any], rule: str, source: str) -> str:
    """Prefer the frozen human name when a journal only stored an H-code.

    New-method accounts historically used ``H092-01``/… as their account
    name.  The names are already part of the application-owned registry, so
    resolving them here keeps the family page readable without reading any
    research markdown or importing local backtest output.
    """
    name = str(account.get("name") or "").strip()
    # Do not resolve a bare H-code from a methods batch against the historical
    # registry.  H093-01, for example, was an older distance-probability rule;
    # applying that name to a newer paper batch makes unrelated strategies look
    # identical.  A current batch must use the name frozen in its own journal.
    if "methods" in source:
        return name if name and name != rule else f"当前批次规则 {rule}"

    # The original inventory batches can still use their frozen application
    # registry names for legacy code-only accounts.
    registries = []
    try:
        from .candidates.inventory import REGISTRY as inventory_registry
        registries.append(inventory_registry)
    except (ImportError, AttributeError, TypeError):
        pass
    try:
        from .candidates.new_methods_registry import REGISTRY as new_registry
        registries.append(new_registry)
    except (ImportError, AttributeError, TypeError):
        pass
    for registry in registries:
        spec = next((item for item in registry.get("strategies", ()) if item.get("id") == rule), None)
        if spec and spec.get("name"):
            # Keep a deliberately customized human name if the journal has
            # one, but replace bare rule codes and stale code-only labels.
            if not name or name == rule or name.startswith(("H092-", "H093-", "H094-", "H095-")):
                return str(spec["name"])
            break
    return name or rule


def _cached_accounts(path: Path) -> tuple[dict[str, dict[str, Any]], int] | None:
    """Read latest account records from the journal's restart index.

    Paper engines already maintain ``startup-index-v1.json`` with one checked
    offset per account.  Reusing it avoids replaying millions of historical
    observations just to build a display index.  The unindexed append-only
    suffix is still read so a fresh account update is not missed.  Any cache
    mismatch returns ``None`` and the safe full replay path remains available.
    """
    sidecar = path.with_name("startup-index-v1.json")
    if not path.is_file() or not sidecar.is_file():
        return None
    try:
        envelope = json.loads(sidecar.read_text(encoding="utf-8"))
        cache = envelope["index"]
        if envelope.get("sha256") != hashlib.sha256(_canonical_json(cache)).hexdigest():
            return None
        stat = path.stat()
        saved = cache["source"]
        offset = int(cache["offset"])
        if offset < 0 or stat.st_size < offset or [stat.st_dev, stat.st_ino] != saved["identity"]:
            return None
        accounts: dict[str, dict[str, Any]] = {}
        with path.open("rb") as source:
            for ref in cache.get("accounts", {}).values():
                at, length, checksum = (int(ref[0]), int(ref[1]), str(ref[2]))
                if at < 0 or length <= 0 or at + length > offset or length > 2 * 1024 * 1024:
                    return None
                source.seek(at)
                raw = source.read(length)
                if not raw.endswith(b"\n") or hashlib.sha256(raw).hexdigest() != checksum:
                    return None
                row = json.loads(raw)
                account = row.get("account")
                account_id = row.get("accountId") or (account or {}).get("id")
                if isinstance(account, dict) and account_id:
                    accounts[str(account_id)] = dict(account)
            # The writer may have appended records after the sidecar was
            # written.  Only this short suffix needs to be replayed.
            source.seek(offset)
            while True:
                raw = source.readline()
                if not raw:
                    break
                row = json.loads(raw)
                account = row.get("account")
                account_id = row.get("accountId") or (account or {}).get("id")
                if isinstance(account, dict) and account_id:
                    accounts[str(account_id)] = dict(account)
        return accounts, stat.st_size
    except (OSError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError):
        return None


def _paper_account_rows(journals: dict[str, Path], progress=None) -> Iterable[dict[str, Any]]:
    """Yield the latest paper account snapshot for each account id.

    Prefer the engine-maintained restart index; only fall back to a complete
    NDJSON replay when that sidecar is absent or fails validation.
    """
    # Account ids are normally namespaced by the paper engine, but do not rely
    # on that: two independent source journals may legitimately reuse a local
    # id.  Keep the source as part of the read-model key so one batch can never
    # overwrite another batch's snapshot.
    accounts: dict[tuple[str, str], dict[str, Any]] = {}
    for source, raw_path in journals.items():
        path = Path(raw_path)
        paths = sorted(path.rglob("*.ndjson")) + sorted(path.rglob("*.ndjson.gz")) if path.is_dir() else [path]
        for item in paths:
            cached = _cached_accounts(item) if item.suffix == ".ndjson" else None
            if cached is not None:
                cached_accounts, bytes_read = cached
                for account_id, account in cached_accounts.items():
                    accounts[(str(source), str(account_id))] = account
                if progress:
                    progress(bytes_read, bytes_read, len(accounts), True)
                continue
            try:
                opener = gzip.open if item.suffix == ".gz" else open
                total = item.stat().st_size
                read_bytes = 0
                with opener(item, "rt", encoding="utf-8") as handle:
                    for line in handle:
                        read_bytes += len(line.encode("utf-8"))
                        try:
                            event = json.loads(line)
                        except (TypeError, ValueError):
                            continue
                        account = event.get("account")
                        account_id = event.get("accountId") or (account or {}).get("id")
                        if isinstance(account, dict) and account_id:
                            accounts[(str(source), str(account_id))] = dict(account)
                        if progress and (read_bytes == total or read_bytes % (1024 * 1024) < len(line)):
                            progress(read_bytes, total, len(accounts), False)
            except OSError:
                continue
    for (source, _account_id), account in accounts.items():
        rule = str(account.get("rule") or account.get("id") or "未命名策略")
        sizing = str(account.get("sizing") or "fixed")
        family_key = f"paper|{source}|{rule}"
        variant_key = f"{family_key}|{sizing}"
        wins = _integer(account.get("wins"), 0) or 0
        losses = _integer(account.get("losses"), 0) or 0
        trades = wins + losses
        winrate = wins / trades if trades else None
        yield {
            "variant_id": _stable_id("pv", variant_key), "family_id": _stable_id("pf", family_key),
            "core_id": _stable_id("pc", family_key), "rotation_family_id": _stable_id("pr", family_key),
            "mirror_family_id": _stable_id("pm", family_key),
            "minutes": _integer(account.get("period") or account.get("minutes")),
            "offset": _number(account.get("offset")), "ref": source, "word": rule, "mode": sizing,
            "delay_pair": "纸上账本", "n300": trades, "n1s": trades,
            "pnl300": _number(account.get("pnl"), 0.0), "pnl1s": _number(account.get("pnl"), 0.0),
            "winrate300": winrate, "winrate1s": winrate,
            "longest300": _integer(account.get("maxLossStreak"), 0) or 0,
            "longest1s": _integer(account.get("maxLossStreak"), 0) or 0,
            "across300": 0, "across1s": 0, "category": str(account.get("family") or source),
            "source_row": 0, "both_delay_pass": 1,
            "display_name": _strategy_display_name(account, rule, source), "paper_source": source,
            "paper_status": ("11档失败停止" if account.get("failureStopped") else
                             "余额停止" if account.get("stopped") else
                             "已有结算" if trades else "等待成交"),
            "max_drawdown": _number(account.get("maxDrawdown"), 0.0), "settled_trades": trades,
            # Keep the real paper account identity alongside the stable family
            # ids.  The family ids are read-model hashes and cannot be passed to
            # /api/paper-analytics or to the live-strategy export endpoint.
            "paper_account_id": str(account.get("id") or ""),
            "paper_cash": _number(account.get("cash")),
            "paper_wins": wins,
            "paper_losses": losses,
            "paper_initial_capital": _number(account.get("initialCapital")),
            "paper_started_us": _integer(account.get("startedUs") or account.get("enabledAtUs")),
            "paper_failures": _integer(account.get("capLossCycles"), 0) or 0,
            "paper_balance_status": str(account.get("balanceStatus") or ""),
            "paper_failure_stopped": bool(account.get("failureStopped")),
        }


class StrategyFamilyIndex:
    """Lazily-built SQLite read model for paper strategy families."""

    def __init__(self, data_dir: Path | None = None, source_path: Path | None = None,
                 project_root: Path | None = None, paper_journals: dict[str, Path] | None = None) -> None:
        self.data_dir = Path(data_dir).resolve() if data_dir else None
        self.project_root = Path(project_root).resolve() if project_root else Path(__file__).resolve().parents[3]
        # ``None`` means an explicit offline CSV/test mode.  An empty mapping
        # still means paper mode: the live dashboard must not silently fall
        # back to a bundled/local research candidate file when no journal is
        # available yet.
        self.paper_journals = {str(k): Path(v).resolve() for k, v in (paper_journals or {}).items()}
        self.paper_mode = paper_journals is not None
        self.source_path = Path(source_path).resolve() if source_path else (None if self.paper_mode else self._discover_source())
        root = self.data_dir or (self.project_root / "data")
        self.index_path = root / "derived" / ("paper_strategy_family.sqlite3" if self.paper_mode else "t123_strategy_family.sqlite3")
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._last_build_started = 0.0
        self._status: dict[str, Any] = {"status": "unavailable", "source": "纸上账本" if self.paper_mode else str(self.source_path) if self.source_path else None}
        self._refresh_status()

    def _discover_source(self) -> Path | None:
        candidates = [self.project_root / "configs" / "research" / name for name in DEFAULT_SOURCE_NAMES]
        candidates += [self.project_root / "outputs" / "T123" / name for name in DEFAULT_SOURCE_NAMES]
        candidates += [self.project_root.parent / "outputs" / "T123" / name for name in DEFAULT_SOURCE_NAMES]
        if self.data_dir:
            for name in DEFAULT_SOURCE_NAMES:
                candidates.extend([self.data_dir / "research" / "outputs" / "T123" / name,
                                   self.data_dir.parent / "outputs" / "T123" / name])
        return next((path.resolve() for path in candidates if path.is_file()), None)

    def _source_fingerprint(self) -> str | None:
        if self.paper_mode:
            parts = []
            for source, path in sorted(self.paper_journals.items()):
                try:
                    stat = path.stat()
                except OSError:
                    parts.append(f"{source}:missing")
                else:
                    parts.append(f"{source}:{stat.st_size}:{stat.st_mtime_ns}")
            return "|".join(parts) or None
        if not self.source_path or not self.source_path.is_file():
            return None
        stat = self.source_path.stat()
        digest = hashlib.sha256()
        with self.source_path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return f"{stat.st_size}:{stat.st_mtime_ns}:{digest.hexdigest()}"

    def _connect(self, path: Path | None = None) -> sqlite3.Connection:
        db = sqlite3.connect(str(path or self.index_path), timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def _read_metadata(self) -> dict[str, Any] | None:
        if not self.index_path.is_file():
            return None
        try:
            with self._connect() as db:
                row = db.execute("SELECT value FROM metadata WHERE key='source'").fetchone()
            return json.loads(row[0]) if row else None
        except (OSError, sqlite3.Error, json.JSONDecodeError):
            return None

    def _refresh_status(self) -> None:
        metadata = self._read_metadata()
        fingerprint = self._source_fingerprint()
        with self._lock:
            if fingerprint is None:
                self._status = {"status": "unavailable", "source": "纸上账本" if self.paper_mode else str(self.source_path) if self.source_path else None,
                                "error": "没有可读取的纸上交易账本" if self.paper_mode else "未找到离线研究文件"}
            elif metadata and metadata.get("schemaVersion") != INDEX_SCHEMA_VERSION:
                # Never query an older read-model schema: detail rows need the
                # real paper account id, so serving the old table would make
                # the family page look complete while silently disabling the
                # account-detail and export actions.  Rebuild before serving.
                self._status = {"status": "stale", "source": "纸上交易账本" if self.paper_mode else str(self.source_path),
                                "sourceHash": metadata.get("fingerprint"), "currentSourceHash": fingerprint,
                                "paperMode": self.paper_mode, "indexSchema": metadata.get("schemaVersion", 1),
                                "currentIndexSchema": INDEX_SCHEMA_VERSION}
            elif metadata and metadata.get("fingerprint") == fingerprint:
                self._status = {"status": "ready", "source": "纸上交易账本" if self.paper_mode else str(self.source_path),
                                "builtAt": metadata.get("builtAt", 0), "rows": metadata.get("rows", 0),
                                "families": metadata.get("families", 0), "sourceHash": fingerprint,
                                "paperMode": self.paper_mode, "indexSchema": INDEX_SCHEMA_VERSION}
            elif metadata:
                # Keep serving the last complete snapshot.  Journals are
                # expected to change continuously; a stale index is still far
                # more useful than an empty table while the replacement is
                # being built.
                self._status = {"status": "ready", "stale": True,
                                "source": "纸上交易账本" if self.paper_mode else str(self.source_path),
                                "builtAt": metadata.get("builtAt", 0), "rows": metadata.get("rows", 0),
                                "families": metadata.get("families", 0),
                                "sourceHash": metadata.get("fingerprint"),
                                "currentSourceHash": fingerprint, "paperMode": self.paper_mode,
                                "indexSchema": metadata.get("schemaVersion", 1), "currentIndexSchema": INDEX_SCHEMA_VERSION}
            else:
                self._status = {"status": "stale", "source": "纸上交易账本" if self.paper_mode else str(self.source_path),
                                "sourceHash": fingerprint, "paperMode": self.paper_mode}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def ensure(self) -> dict[str, Any]:
        self._refresh_status()
        with self._lock:
            status = self._status["status"]
            if status in {"ready", "unavailable"}:
                # Only a changing paper journal may continue to serve its last
                # snapshot. A replacement offline CSV can be a different cohort.
                has_snapshot = self.paper_mode and self.index_path.is_file() and bool(self._read_metadata())
                if not self._status.get("stale"):
                    return dict(self._status)
                if self._worker and self._worker.is_alive():
                    self._status = {**self._status, "rebuilding": has_snapshot, "status": "ready" if has_snapshot else "building"}
                    return dict(self._status)
                if time.time() - self._last_build_started < REBUILD_DEBOUNCE_SECONDS:
                    self._status = {**self._status, "rebuilding": has_snapshot}
                    return dict(self._status)
            else:
                has_snapshot = self.index_path.is_file() and bool(self._read_metadata())
            if self._worker and self._worker.is_alive():
                self._status = {**self._status, "status": "ready" if has_snapshot else "building",
                                "rebuilding": has_snapshot}
                return dict(self._status)
            self._last_build_started = time.time()
            self._status = {**self._status, "status": "ready" if has_snapshot else "queued",
                            "rebuilding": has_snapshot, "startedAt": self._last_build_started,
                            "rowsBuilt": 0}
            self._worker = threading.Thread(target=self._build_safe, name="paper-family-index", daemon=True)
            self._worker.start()
            return dict(self._status)

    def _build_safe(self) -> None:
        try:
            self._build()
        except Exception as exc:
            with self._lock:
                self._status = {**self._status, "status": "error", "error": str(exc)}

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        db.executescript("""
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE variants (
                variant_id TEXT PRIMARY KEY, family_id TEXT NOT NULL, core_id TEXT NOT NULL,
                rotation_family_id TEXT NOT NULL, mirror_family_id TEXT NOT NULL,
                minutes INTEGER, offset REAL, ref TEXT, word TEXT, mode TEXT,
                delay_pair TEXT, n300 INTEGER, n1s INTEGER, pnl300 REAL, pnl1s REAL,
                winrate300 REAL, winrate1s REAL, longest300 INTEGER, longest1s INTEGER,
                across300 INTEGER, across1s INTEGER, category TEXT, source_row INTEGER NOT NULL,
                both_delay_pass INTEGER NOT NULL DEFAULT 0, display_name TEXT DEFAULT '',
                paper_source TEXT DEFAULT '', paper_status TEXT DEFAULT '', max_drawdown REAL DEFAULT 0,
                settled_trades INTEGER DEFAULT 0,
                paper_account_id TEXT DEFAULT '', paper_cash REAL, paper_wins INTEGER DEFAULT 0,
                paper_losses INTEGER DEFAULT 0, paper_initial_capital REAL,
                paper_started_us INTEGER, paper_failures INTEGER DEFAULT 0,
                paper_balance_status TEXT DEFAULT '', paper_failure_stopped INTEGER DEFAULT 0
            );
            CREATE INDEX variants_mirror ON variants(mirror_family_id);
            CREATE INDEX variants_rotation ON variants(rotation_family_id);
            CREATE INDEX variants_core ON variants(core_id);
            CREATE INDEX variants_pass_mirror ON variants(both_delay_pass, mirror_family_id);
            CREATE INDEX variants_pass_rotation ON variants(both_delay_pass, rotation_family_id);
            CREATE INDEX variants_pass_core ON variants(both_delay_pass, core_id);
            CREATE INDEX variants_filters ON variants(n300, n1s, winrate300, winrate1s);
            CREATE INDEX variants_text ON variants(ref, word, mode, minutes, offset, display_name);
        """)

    def _build(self) -> None:
        fingerprint = self._source_fingerprint()
        if fingerprint is None:
            raise FileNotFoundError("没有可读取的纸上交易账本" if self.paper_mode else "未找到离线研究文件")
        target = self.index_path
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + f".{os.getpid()}.tmp")
        try:
            if temp.exists():
                temp.unlink()
            db = self._connect(temp)
            self._create_schema(db)
            columns = ["variant_id", "family_id", "core_id", "rotation_family_id", "mirror_family_id", "minutes", "offset",
                       "ref", "word", "mode", "delay_pair", "n300", "n1s", "pnl300", "pnl1s", "winrate300", "winrate1s",
                       "longest300", "longest1s", "across300", "across1s", "category", "source_row", "both_delay_pass",
                       "display_name", "paper_source", "paper_status", "max_drawdown", "settled_trades",
                       "paper_account_id", "paper_cash", "paper_wins", "paper_losses", "paper_initial_capital",
                       "paper_started_us", "paper_failures", "paper_balance_status"]
            columns.append("paper_failure_stopped")
            insert = "INSERT OR REPLACE INTO variants (" + ",".join(columns) + ") VALUES (" + ",".join("?" for _ in columns) + ")"
            if self.paper_mode:
                total_bytes = 0
                for raw_path in self.paper_journals.values():
                    path = Path(raw_path)
                    paths = sorted(path.rglob("*.ndjson")) + sorted(path.rglob("*.ndjson.gz")) if path.is_dir() else [path]
                    total_bytes += sum((item.stat().st_size for item in paths if item.exists()), 0)

                def progress(bytes_read, file_total, accounts, cached):
                    with self._lock:
                        current = self._status
                        self._status = {**current, "status": "ready" if self.index_path.is_file() else "building",
                                        "rebuilding": self.index_path.is_file(), "bytesRead": bytes_read,
                                        "totalBytes": total_bytes or file_total, "accountsSeen": accounts,
                                        "usingRestartIndex": bool(cached)}

                rows = _paper_account_rows(self.paper_journals, progress=progress)
            else:
                source = self.source_path
                opener = lzma.open if source.suffix == ".xz" else gzip.open if source.suffix == ".gz" else open
                def csv_rows():
                    with opener(source, "rt", encoding="utf-8-sig", newline="") as handle:
                        for source_row, raw in enumerate(csv.DictReader(handle), 2):
                            keys = family_keys(raw)
                            n300 = _integer(raw.get("n300"), 0) or 0
                            n1s = _integer(raw.get("n1s"), 0) or 0
                            yield {**keys, "family_id": keys["mirror_family_id"], "minutes": _integer(raw.get("minutes")),
                                   "offset": _number(raw.get("offset")), "ref": raw.get("ref", ""), "word": raw.get("word", ""),
                                   "mode": raw.get("mode", ""), "delay_pair": raw.get("delay_pair", ""), "n300": n300, "n1s": n1s,
                                   "pnl300": _number(raw.get("pnl300")), "pnl1s": _number(raw.get("pnl1s")),
                                   "winrate300": _number(raw.get("winrate300")), "winrate1s": _number(raw.get("winrate1s")),
                                   "longest300": _integer(raw.get("longest300")), "longest1s": _integer(raw.get("longest1s")),
                                   "across300": _integer(raw.get("across300")), "across1s": _integer(raw.get("across1s")),
                                   "category": raw.get("category", ""), "source_row": source_row,
                                   "both_delay_pass": int((n300 > 50 or (n300 > 10 and (_number(raw.get("winrate300"), 0) or 0) > .5)) and
                                                           (n1s > 50 or (n1s > 10 and (_number(raw.get("winrate1s"), 0) or 0) > .5))),
                                   "display_name": f"{raw.get('ref', '')} · {raw.get('word', '')} · {raw.get('minutes', '')}分钟",
                                   "paper_source": "", "paper_status": "历史研究", "max_drawdown": 0,
                                   "settled_trades": n300, "paper_account_id": "", "paper_cash": None,
                                   "paper_wins": None, "paper_losses": None, "paper_initial_capital": None,
                                   "paper_started_us": None, "paper_failures": None, "paper_balance_status": "",
                                   "paper_failure_stopped": 0}
                rows = csv_rows()
            count = 0
            for raw in rows:
                db.execute(insert, tuple(raw.get(column) for column in columns))
                count += 1
                if count % 500 == 0:
                    db.commit()
                    with self._lock:
                        self._status = {**self._status, "status": "building", "rowsBuilt": count}
            db.commit()
            families = db.execute("SELECT count(DISTINCT mirror_family_id) FROM variants").fetchone()[0]
            metadata = {"fingerprint": fingerprint, "builtAt": time.time(), "rows": count, "families": families,
                        "sourceRows": count, "paperMode": self.paper_mode, "schemaVersion": INDEX_SCHEMA_VERSION}
            db.execute("INSERT INTO metadata VALUES('source', ?)", (json.dumps(metadata, ensure_ascii=False),))
            db.commit()
            db.close()
            os.replace(temp, target)
            with self._lock:
                self._status = {"status": "ready", "source": "纸上交易账本" if self.paper_mode else str(self.source_path),
                                "builtAt": metadata["builtAt"], "rows": count, "families": families,
                                "sourceHash": fingerprint, "paperMode": self.paper_mode}
        finally:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass

    @staticmethod
    def _numeric_filter_sql(args: dict[str, str]) -> tuple[list[str], list[Any]]:
        clauses, values = [], []
        min_trades = _integer(args.get("minTrades"), None)
        min_win = _number(args.get("minWinRate"), None)
        category = args.get("category", "").strip()
        if min_trades is not None:
            clauses.append("n300 >= ? AND n1s >= ?")
            values.extend((min_trades, min_trades))
        if min_win is not None:
            clauses.append("winrate300 >= ? AND winrate1s >= ?")
            values.extend((min_win, min_win))
        if category:
            clauses.append("category = ?")
            values.append(category)
        paper_source = str(args.get("paperSource", "")).strip()
        if paper_source:
            if paper_source == "new-methods":
                clauses.append("paper_source LIKE ?")
                values.append("%methods%")
            else:
                clauses.append("paper_source = ?")
                values.append(paper_source)
        return clauses, values

    def _db_ready(self) -> sqlite3.Connection:
        if self.status().get("status") != "ready" or not self.index_path.is_file():
            raise RuntimeError("策略族索引尚未就绪")
        return self._connect()

    def _current_paper_source(self) -> str:
        """Return the newest configured methods journal for the current view.

        Journal order follows the enabled paper-batch configuration.  Keeping
        this resolution server-side gives the UI a stable ``current`` filter
        without exposing every historical methods batch by default.
        """
        for source in reversed(tuple(self.paper_journals)):
            if "methods" in str(source):
                return str(source)
        return next(reversed(tuple(self.paper_journals)), "") if self.paper_journals else ""

    def _resolve_filters(self, filters: dict[str, Any]) -> dict[str, Any]:
        resolved = dict(filters)
        if str(resolved.get("paperSource", "")).strip() == "current":
            resolved["paperSource"] = self._current_paper_source()
        return resolved

    def families(self, *, page=1, page_size=30, search="", sort="variants", group_mode="mirror", **filters) -> dict[str, Any]:
        group_mode = group_mode if group_mode in GROUP_MODES else "mirror"
        group_col = {"mirror": "mirror_family_id", "rotation": "rotation_family_id", "core": "core_id", "variant": "variant_id"}[group_mode]
        clauses, values = self._numeric_filter_sql(self._resolve_filters(filters))
        if not self.paper_mode and filters.get("bothDelayOnly", "1") != "0":
            clauses.append("both_delay_pass = 1")
        search = str(search or "").strip()
        if search:
            clauses.append("(display_name LIKE ? OR ref LIKE ? OR word LIKE ? OR mode LIKE ? OR " + group_col + " LIKE ?)")
            values.extend([f"%{search}%"] * 5)
        where = " AND ".join(f"({x})" for x in clauses) or "1=1"
        order_map = {"variants": "variant_count DESC", "winrate": "winrate_best_300 DESC", "pnl": "pnl_best_300 DESC",
                     "drawdown": "drawdown_best DESC", "name": "family_label ASC"}
        order = order_map.get(sort, order_map["variants"])
        size = min(100, max(1, int(page_size)))
        with self._db_ready() as db:
            total = db.execute(f"SELECT count(DISTINCT {group_col}) FROM variants WHERE {where}", values).fetchone()[0]
            pages = max(1, (total + size - 1) // size)
            current = min(pages, max(1, int(page)))
            rows = db.execute(f"""SELECT {group_col} AS family_id, min(display_name) AS family_label,
                       min(word) AS family_code,
                       min(paper_source) AS paper_source,
                       count(*) AS variant_count, count(DISTINCT core_id) AS core_count,
                       min(minutes) AS min_minutes, max(minutes) AS max_minutes,
                       max(pnl300) AS pnl_best_300, max(pnl1s) AS pnl_best_1s,
                       max(winrate300) AS winrate_best_300, max(winrate1s) AS winrate_best_1s,
                       min(n300) AS trades_min_300, min(n1s) AS trades_min_1s,
                       max(max_drawdown) AS drawdown_best,
                       sum(CASE WHEN n300 > 0 THEN 1 ELSE 0 END) AS passed_count
                FROM variants WHERE {where} GROUP BY {group_col}
                ORDER BY CASE
                    WHEN min(paper_source) LIKE '%methods%' THEN 0
                    WHEN min(paper_source) = 't121-v1' THEN 1
                    WHEN min(paper_source) = 'inventory' THEN 2
                    WHEN min(paper_source) = 'legacy' THEN 3
                    ELSE 4 END, {order}, family_label LIMIT ? OFFSET ?""", (*values, size, (current - 1) * size)).fetchall()
            source_options = db.execute("""SELECT paper_source AS source, count(*) AS variants
                                           FROM variants GROUP BY paper_source ORDER BY variants DESC, source""").fetchall()
        return {"ready": True, "rows": [dict(row) for row in rows], "total": total, "page": current,
                "pageSize": size, "totalPages": pages, "groupMode": group_mode,
                "sources": [dict(row) for row in source_options], "index": self.status()}

    def family(self, family_id: str, *, page=1, page_size=30, group_mode="mirror", include_failed=True, **filters) -> dict[str, Any]:
        group_mode = group_mode if group_mode in GROUP_MODES else "mirror"
        group_col = {"mirror": "mirror_family_id", "rotation": "rotation_family_id", "core": "core_id", "variant": "variant_id"}[group_mode]
        clauses, values = self._numeric_filter_sql(self._resolve_filters(filters))
        if not self.paper_mode and filters.get("bothDelayOnly", "1") != "0":
            clauses.append("both_delay_pass = 1")
        clauses.insert(0, f"{group_col} = ?")
        values.insert(0, family_id)
        where = " AND ".join(f"({x})" for x in clauses) or "1=1"
        if not include_failed:
            where += " AND n300 > 0"
        size = min(200, max(1, int(page_size)))
        with self._db_ready() as db:
            total = db.execute(f"SELECT count(*) FROM variants WHERE {where}", values).fetchone()[0]
            pages = max(1, (total + size - 1) // size)
            current = min(pages, max(1, int(page)))
            rows = db.execute(f"SELECT * FROM variants WHERE {where} ORDER BY display_name, mode, minutes, offset LIMIT ? OFFSET ?",
                              (*values, size, (current - 1) * size)).fetchall()
        return {"ready": True, "familyId": family_id, "variants": [dict(row) for row in rows], "total": total,
                "page": current, "pageSize": size, "totalPages": pages, "groupMode": group_mode, "index": self.status()}
