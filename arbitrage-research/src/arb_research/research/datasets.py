"""Content fingerprints and isolated incremental indexes for offline experiments."""
from __future__ import annotations

import hashlib
import gzip
import json
from pathlib import Path
import sqlite3


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def file_hash(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def fingerprint_files(paths: list[Path], cache: Path, *, verify: bool = False) -> list[dict]:
    """Hash each changed file once. --verify-data also rehashes unchanged metadata."""
    if not paths:
        raise ValueError("没有找到输入数据；不会生成空数据成功报告")
    cache.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(cache)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS fingerprints(path TEXT PRIMARY KEY, "
                           "size INTEGER, mtime INTEGER, ctime INTEGER, sha TEXT)")
        result = []
        for path in sorted(set(p.resolve() for p in paths)):
            before = path.stat()
            stamp = (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            old = connection.execute("SELECT size,mtime,ctime,sha FROM fingerprints WHERE path=?",
                                     (str(path),)).fetchone()
            sha = old[3] if not verify and old and tuple(old[:3]) == stamp else file_hash(path)
            after = path.stat()
            if stamp != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError(f"数据正在写入，请在文件稳定后复验: {path}")
            connection.execute("INSERT OR REPLACE INTO fingerprints VALUES(?,?,?,?,?)", (str(path), *stamp, sha))
            result.append({"path": str(path), "size": before.st_size, "sha256": sha})
        connection.commit()
        return result
    finally:
        connection.close()


def event_index(events: Path, sources: list[dict], cache: Path):
    """Reuse unchanged files. Rebuild on replacement/removal; invalidate added markets.

    Caches are private to this runner, never the collector's existing SQLite index.
    New hourly partitions are incremental; a rewritten partition needs a clean index
    so removed/corrected events cannot survive INSERT OR IGNORE.
    """
    from ..experiments.live_strategy_cache import connect_cache, _ingest_row

    connection = connect_cache(cache)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS research_sources(path TEXT PRIMARY KEY, sha TEXT)")
        previous = dict(connection.execute("SELECT path,sha FROM research_sources"))
        current = {row["path"]: row["sha256"] for row in sources}
        rebuild = any(current.get(path) != sha for path, sha in previous.items())
        if rebuild:
            # Only this runner's derived tables; no recorded files are touched.
            for table in ("case_results", "case_specs", "snapshots", "trades", "markets", "source_files"):
                connection.execute(f"DELETE FROM {table}")
        connection.execute("CREATE TEMP TABLE dirty_markets(market_id TEXT PRIMARY KEY)")
        for table in ("snapshots", "trades", "markets"):
            for operation in ("INSERT", "UPDATE"):
                connection.execute(f"CREATE TEMP TRIGGER dirty_{table}_{operation} AFTER {operation} ON main.{table} "
                                   "BEGIN INSERT INTO dirty_markets SELECT NEW.market_id "
                                   "WHERE NOT EXISTS (SELECT 1 FROM dirty_markets WHERE market_id=NEW.market_id); END")
        refresh = {"filesScanned": 0, "filesSkipped": 0, "rowsRead": 0}
        for row in sources:
            path = Path(row["path"])
            if not rebuild and previous.get(str(path)) == row["sha256"]:
                refresh["filesSkipped"] += 1
                continue
            refresh["filesScanned"] += 1
            opener = gzip.open if path.suffix == ".gz" else open
            # A truncated compressed partition fails, rather than becoming a
            # seemingly complete historical sample.
            with opener(path, "rt", encoding="utf-8") as stream:
                for line in stream:
                    if line.strip():
                        _ingest_row(connection, json.loads(line))
                        refresh["rowsRead"] += 1
        dirty = connection.execute("SELECT COUNT(*) FROM dirty_markets").fetchone()[0]
        connection.execute("DELETE FROM case_results WHERE market_id IN (SELECT market_id FROM dirty_markets)")
        connection.execute("DELETE FROM research_sources")
        connection.executemany("INSERT INTO research_sources VALUES(?,?)", current.items())
        connection.commit()
        return connection, {**refresh, "indexRebuilt": rebuild, "dirtyMarkets": dirty}
    except BaseException:
        connection.close()
        raise
