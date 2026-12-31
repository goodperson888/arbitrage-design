"""Read-only, derived index for the large T123 strategy candidate pool.

This module deliberately does not touch paper-trading journals.  The CSV is the
research source of truth; SQLite only stores compact rows and presentation
keys so family filtering never sends hundreds of thousands of variants to the
browser.  A source fingerprint is kept in ``metadata`` and a changed source
causes an atomic rebuild in the background.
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
from typing import Any


DEFAULT_SOURCE_NAMES = (
    "T123_strategy_candidates.csv.xz",
    "T123_strategy_candidates.csv.gz",
    "T123_分类候选_两延迟交集.csv",
)
GROUP_MODES = {"mirror", "rotation", "core", "variant"}


def _rotation(word: str) -> str:
    word = str(word or "")
    return min((word[i:] + word[:i] for i in range(len(word))), default=word)


def _mirror(word: str) -> str:
    inverse = str(word or "").translate(str.maketrans("AB", "BA"))
    return min(_rotation(word), _rotation(inverse))


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}_{hashlib.sha1(value.encode('utf-8')).hexdigest()[:16]}"


def family_keys(row: dict[str, str]) -> dict[str, str]:
    ref = str(row.get("ref", ""))
    mode = str(row.get("mode", ""))
    word = str(row.get("word", ""))
    variant = "|".join(str(row.get(k, "")) for k in ("minutes", "offset", "ref", "word", "mode"))
    core = "|".join((ref, mode, word))
    rotation = "|".join((ref, mode, _rotation(word)))
    mirror = "|".join((ref, mode, _mirror(word)))
    return {
        "variant_id": _stable_id("v", variant),
        "core_id": _stable_id("c", core),
        "rotation_family_id": _stable_id("r", rotation),
        "mirror_family_id": _stable_id("m", mirror),
    }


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


class StrategyFamilyIndex:
    """Lazily-built SQLite read model for T123 strategy families."""

    def __init__(self, data_dir: Path | None = None, source_path: Path | None = None,
                 project_root: Path | None = None) -> None:
        self.data_dir = Path(data_dir).resolve() if data_dir else None
        self.project_root = Path(project_root).resolve() if project_root else Path(__file__).resolve().parents[3]
        self.source_path = Path(source_path).resolve() if source_path else self._discover_source()
        root = self.data_dir or (self.project_root / "data")
        self.index_path = root / "derived" / "t123_strategy_family.sqlite3"
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._status: dict[str, Any] = {"status": "unavailable", "source": str(self.source_path) if self.source_path else None}
        self._refresh_status()

    def _discover_source(self) -> Path | None:
        candidates = [self.project_root / "configs" / "research" / name for name in DEFAULT_SOURCE_NAMES]
        candidates += [self.project_root / "outputs" / "T123" / name for name in DEFAULT_SOURCE_NAMES]
        candidates += [self.project_root.parent / "outputs" / "T123" / name for name in DEFAULT_SOURCE_NAMES]
        if self.data_dir:
            for name in DEFAULT_SOURCE_NAMES:
                candidates.extend([
                    self.data_dir / "research" / "outputs" / "T123" / name,
                    self.data_dir.parent / "outputs" / "T123" / name,
                ])
        for path in candidates:
            if path.is_file():
                return path.resolve()
        return None

    def _source_fingerprint(self) -> str | None:
        if not self.source_path or not self.source_path.is_file():
            return None
        stat = self.source_path.stat()
        # Hashing the 50MB research CSV is done only when the index is checked,
        # never in a request that waits for the build.  It prevents stale rows
        # after a research rerun with the same filename.
        digest = hashlib.sha256()
        with self.source_path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return f"{stat.st_size}:{stat.st_mtime_ns}:{digest.hexdigest()}"

    def _source_signature(self) -> str | None:
        if not self.source_path or not self.source_path.is_file():
            return None
        stat = self.source_path.stat()
        return f"{stat.st_size}:{stat.st_mtime_ns}"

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
                row = db.execute("SELECT value FROM metadata WHERE key='source' ").fetchone()
            return json.loads(row[0]) if row else None
        except (OSError, sqlite3.Error, json.JSONDecodeError):
            return None

    def _refresh_status(self) -> None:
        metadata = self._read_metadata()
        signature = self._source_signature()
        with self._lock:
            previous = dict(self._status)
        if previous.get("status") in {"queued", "building"} and signature:
            old_hash = str(previous.get("sourceHash", ""))
            if old_hash.startswith(signature + ":"):
                return
        # A normal status poll must stay cheap.  Only hash the CSV when its
        # size/mtime differs from the fingerprint already stored in SQLite.
        fingerprint = None
        if signature and metadata and str(metadata.get("fingerprint", "")).startswith(signature + ":"):
            fingerprint = metadata["fingerprint"]
        elif signature and metadata:
            # Only an existing index with a changed stat needs a full hash to
            # distinguish a rewrite from a harmless mtime update.  A first
            # run remains instant and lets the background builder do the work.
            fingerprint = self._source_fingerprint()
        with self._lock:
            if not self.source_path or signature is None:
                self._status = {"status": "unavailable", "source": str(self.source_path) if self.source_path else None,
                                "error": "未找到 T123 两延迟候选 CSV"}
            elif metadata and metadata.get("fingerprint") == fingerprint:
                self._status = {"status": "ready", "source": str(self.source_path),
                                "builtAt": metadata.get("builtAt", 0), "rows": metadata.get("rows", 0),
                                "families": metadata.get("families", 0), "sourceHash": fingerprint}
            else:
                self._status = {"status": "stale", "source": str(self.source_path),
                                "sourceHash": fingerprint, "sourceSignature": signature}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def ensure(self) -> dict[str, Any]:
        """Start at most one background build and return immediately."""
        self._refresh_status()
        with self._lock:
            status = self._status["status"]
            if status == "ready":
                return dict(self._status)
            if status == "unavailable":
                return dict(self._status)
            if self._worker and self._worker.is_alive():
                self._status = {**self._status, "status": "building"}
                return dict(self._status)
            self._status = {**self._status, "status": "queued", "startedAt": time.time()}
            self._worker = threading.Thread(target=self._build_safe, name="t123-family-index", daemon=True)
            self._worker.start()
            return dict(self._status)

    def _build_safe(self) -> None:
        try:
            self._build()
        except Exception as exc:  # keep the dashboard alive if a research file is malformed
            with self._lock:
                self._status = {**self._status, "status": "error", "error": str(exc)}

    def _build(self) -> None:
        source = self.source_path
        if source is None or not source.is_file():
            raise FileNotFoundError("未找到 T123 两延迟候选 CSV")
        fingerprint = self._source_fingerprint()
        if fingerprint is None:
            raise FileNotFoundError(str(source))
        target = self.index_path
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + f".{os.getpid()}.tmp")
        try:
            if temp.exists():
                temp.unlink()
            db = self._connect(temp)
            db.executescript("""
                CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE variants (
                    variant_id TEXT PRIMARY KEY, family_id TEXT NOT NULL,
                    core_id TEXT NOT NULL, rotation_family_id TEXT NOT NULL, mirror_family_id TEXT NOT NULL,
                    minutes INTEGER, offset REAL, ref TEXT, word TEXT, mode TEXT,
                    delay_pair TEXT, n300 INTEGER, n1s INTEGER, pnl300 REAL, pnl1s REAL,
                    winrate300 REAL, winrate1s REAL, longest300 INTEGER, longest1s INTEGER,
                    across300 INTEGER, across1s INTEGER, category TEXT, source_row INTEGER NOT NULL
                    ,both_delay_pass INTEGER NOT NULL DEFAULT 0
                );
            """)
            columns = ["variant_id", "family_id", "core_id", "rotation_family_id", "mirror_family_id",
                       "minutes", "offset", "ref", "word", "mode", "delay_pair", "n300", "n1s",
                       "pnl300", "pnl1s", "winrate300", "winrate1s", "longest300", "longest1s",
                       "across300", "across1s", "category", "source_row", "both_delay_pass"]
            insert = "INSERT INTO variants (" + ",".join(columns) + ") VALUES (" + ",".join("?" for _ in columns) + ") " \
                     "ON CONFLICT(variant_id) DO UPDATE SET category = " \
                     "CASE WHEN variants.category = '' THEN excluded.category " \
                     "WHEN excluded.category = '' OR instr('|' || variants.category || '|', '|' || excluded.category || '|') > 0 " \
                     "THEN variants.category ELSE variants.category || '|' || excluded.category END"
            count = 0
            opener = (lzma.open if source.suffix == ".xz" else gzip.open if source.suffix == ".gz" else open)
            with opener(source, "rt", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                for source_row, raw in enumerate(reader, 2):
                    keys = family_keys(raw)
                    family_id = keys["mirror_family_id"]
                    n300 = _integer(raw.get("n300"), 0) or 0
                    n1s = _integer(raw.get("n1s"), 0) or 0
                    both_pass = int((n300 > 50 or (n300 > 10 and (_number(raw.get("winrate300"), 0) or 0) > .5)) and
                                    (n1s > 50 or (n1s > 10 and (_number(raw.get("winrate1s"), 0) or 0) > .5)))
                    row = (
                        keys["variant_id"], family_id, keys["core_id"], keys["rotation_family_id"], keys["mirror_family_id"],
                        _integer(raw.get("minutes")), _number(raw.get("offset")), raw.get("ref", ""), raw.get("word", ""), raw.get("mode", ""),
                        raw.get("delay_pair", ""), n300, n1s, _number(raw.get("pnl300")), _number(raw.get("pnl1s")),
                        _number(raw.get("winrate300")), _number(raw.get("winrate1s")), _integer(raw.get("longest300")), _integer(raw.get("longest1s")),
                        _integer(raw.get("across300")), _integer(raw.get("across1s")), raw.get("category", ""), source_row, both_pass,
                    )
                    db.execute(insert, row)
                    count += 1
                    if count % 5000 == 0:
                        db.commit()
                        with self._lock:
                            self._status = {**self._status, "status": "building", "rowsBuilt": count}
            db.commit()
            db.executescript("""
                CREATE INDEX variants_mirror ON variants(mirror_family_id);
                CREATE INDEX variants_rotation ON variants(rotation_family_id);
                CREATE INDEX variants_core ON variants(core_id);
                CREATE INDEX variants_pass_mirror ON variants(both_delay_pass, mirror_family_id);
                CREATE INDEX variants_pass_rotation ON variants(both_delay_pass, rotation_family_id);
                CREATE INDEX variants_pass_core ON variants(both_delay_pass, core_id);
                CREATE INDEX variants_filters ON variants(n300, n1s, winrate300, winrate1s);
                CREATE INDEX variants_text ON variants(ref, word, mode, minutes, offset);
            """)
            unique_count = db.execute("SELECT count(*) FROM variants").fetchone()[0]
            families = db.execute("SELECT count(DISTINCT mirror_family_id) FROM variants").fetchone()[0]
            metadata = {"fingerprint": fingerprint, "builtAt": time.time(), "rows": unique_count,
                        "sourceRows": count, "families": families}
            db.execute("INSERT INTO metadata VALUES('source', ?)", (json.dumps(metadata, ensure_ascii=False),))
            db.commit()
            db.close()
            os.replace(temp, target)
            with self._lock:
                self._status = {"status": "ready", "source": str(source), "builtAt": metadata["builtAt"],
                                "rows": count, "families": families, "sourceHash": fingerprint}
        finally:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass

    @staticmethod
    def _numeric_filter_sql(args: dict[str, str]) -> tuple[list[str], list[Any]]:
        clauses, values = [], []
        both_delay = args.get("bothDelayOnly", "1") != "0"
        min_trades = _integer(args.get("minTrades"), None)
        min_win = _number(args.get("minWinRate"), None)
        category = args.get("category", "").strip()
        if both_delay:
            clauses.append("both_delay_pass = 1")
        if min_trades is not None:
            clauses.append("n300 >= ? AND n1s >= ?")
            values.extend((min_trades, min_trades))
        if min_win is not None:
            clauses.append("winrate300 >= ? AND winrate1s >= ?")
            values.extend((min_win, min_win))
        if category:
            clauses.append("category = ?")
            values.append(category)
        return clauses, values

    def _db_ready(self) -> sqlite3.Connection:
        if self.status().get("status") != "ready" or not self.index_path.is_file():
            raise RuntimeError("策略族索引尚未就绪")
        return self._connect()

    def families(self, *, page=1, page_size=30, search="", sort="variants", group_mode="mirror", **filters) -> dict[str, Any]:
        group_mode = group_mode if group_mode in GROUP_MODES else "mirror"
        group_col = {"mirror": "mirror_family_id", "rotation": "rotation_family_id", "core": "core_id", "variant": "variant_id"}[group_mode]
        clauses, values = self._numeric_filter_sql(filters)
        search = str(search or "").strip()
        if search:
            clauses.append("(ref LIKE ? OR word LIKE ? OR mode LIKE ? OR CAST(minutes AS TEXT) LIKE ? OR " + group_col + " LIKE ?)")
            needle = f"%{search}%"
            values.extend([needle] * 5)
        where = " AND ".join(f"({x})" for x in clauses) or "1=1"
        order_map = {"variants": "variant_count DESC", "winrate": "winrate_median DESC", "pnl": "pnl_best DESC", "drawdown": "variant_count DESC", "name": "family_id ASC"}
        order = order_map.get(sort, order_map["variants"])
        size = min(100, max(1, int(page_size)))
        with self._db_ready() as db:
            total = db.execute(f"SELECT count(DISTINCT {group_col}) FROM variants WHERE {where}", values).fetchone()[0]
            pages = max(1, (total + size - 1) // size)
            current = min(pages, max(1, int(page)))
            rows = db.execute(f"""
                SELECT {group_col} AS family_id, count(*) AS variant_count,
                       count(DISTINCT core_id) AS core_count,
                       min(minutes) AS min_minutes, max(minutes) AS max_minutes,
                       max(pnl300) AS pnl_best_300, max(pnl1s) AS pnl_best_1s,
                       max(winrate300) AS winrate_best_300, max(winrate1s) AS winrate_best_1s,
                       min(n300) AS trades_min_300, min(n1s) AS trades_min_1s,
                       sum(CASE WHEN (n300 > 50 OR (n300 > 10 AND winrate300 > .5)) AND (n1s > 50 OR (n1s > 10 AND winrate1s > .5)) THEN 1 ELSE 0 END) AS passed_count
                FROM variants WHERE {where} GROUP BY {group_col}
                ORDER BY {order}, family_id LIMIT ? OFFSET ?
            """, (*values, size, (current - 1) * size)).fetchall()
        return {"ready": True, "rows": [dict(row) for row in rows], "total": total, "page": current,
                "pageSize": size, "totalPages": pages, "groupMode": group_mode, "index": self.status()}

    def family(self, family_id: str, *, page=1, page_size=30, group_mode="mirror", include_failed=True, **filters) -> dict[str, Any]:
        group_mode = group_mode if group_mode in GROUP_MODES else "mirror"
        group_col = {"mirror": "mirror_family_id", "rotation": "rotation_family_id", "core": "core_id", "variant": "variant_id"}[group_mode]
        clauses, values = self._numeric_filter_sql(filters)
        clauses.insert(0, f"{group_col} = ?")
        values.insert(0, family_id)
        where = " AND ".join(f"({x})" for x in clauses) or "1=1"
        if not include_failed:
            where += " AND n300 > 10 AND n1s > 10"
        size = min(200, max(1, int(page_size)))
        with self._db_ready() as db:
            total = db.execute(f"SELECT count(*) FROM variants WHERE {where}", values).fetchone()[0]
            pages = max(1, (total + size - 1) // size)
            current = min(pages, max(1, int(page)))
            rows = db.execute(f"SELECT * FROM variants WHERE {where} ORDER BY minutes, offset, word, mode LIMIT ? OFFSET ?",
                              (*values, size, (current - 1) * size)).fetchall()
        return {"ready": True, "familyId": family_id, "variants": [dict(row) for row in rows], "total": total,
                "page": current, "pageSize": size, "totalPages": pages, "groupMode": group_mode, "index": self.status()}
