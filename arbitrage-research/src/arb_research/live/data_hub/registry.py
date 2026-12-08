"""Independent import index. Imported accounts never enter a running engine."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from ...platform_io import sync_directory
from .archives import object_rows, validated_archive
from .common import IDENTIFIER, MAX_ROW_BYTES, canonical, digest, timestamp

ACCOUNT_FIELDS = ("id", "rule", "sizing", "startedUs", "cash", "pnl", "spent", "fees", "wins", "losses", "initialCash",
                  "fills", "step", "maxLossStreak", "maxSegmentLossStreak", "maxDrawdown", "cyclePnl",
                  "completedPnl", "completedRounds", "gapPnl", "gapRounds", "failurePnl", "capLossCycles",
                  "negativeWinCycles", "stopped", "failureStopped", "stopReason")


def describe(row):
    account = row.get("account")
    summary = None
    if isinstance(account, dict) and isinstance(account.get("id"), str):
        summary = {k: account[k] for k in ACCOUNT_FIELDS if k in account}
        summary.update(fingerprint=row.get("fingerprint"), metadata=row.get("metadata", {}),
                       snapshotAtUs=timestamp(row), scope="source_cumulative_snapshot")
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    version = digest(dict(fingerprint=row.get("fingerprint"), accountStartedUs=account.get("startedUs") if isinstance(account, dict) else None,
                          versions={key: metadata.get(key) for key in (
        "batchId", "definitionVersion", "executionModelVersion", "feeModelVersion", "executionPolicyVersion")}))
    if summary is not None:
        summary["versionKey"] = version
    market = row.get("market") if isinstance(row.get("market"), dict) else {}
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    market_id = row.get("marketId") or row.get("marketSlug") or market.get("slug") or market.get("marketId") or payload.get("marketId") or payload.get("slug")
    return (summary.get("id") if summary else None,
            version,
            str(market_id) if market_id else None,
            canonical(summary).decode() if summary else None)


class Registry:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "collection.sqlite3"

    @contextmanager
    def connect(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript("""
          CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, label TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS imports (id TEXT PRIMARY KEY, content_hash TEXT UNIQUE, source TEXT,
              kind TEXT, at_us INTEGER, active INTEGER, manifest TEXT, added INTEGER, duplicates INTEGER);
          CREATE TABLE IF NOT EXISTS records (source TEXT, stream TEXT, line INTEGER, hash TEXT,
              object_hash TEXT, object_row INTEGER, period INTEGER, category TEXT, at_us INTEGER,
              account_id TEXT, fingerprint TEXT, market_id TEXT, summary TEXT,
              PRIMARY KEY(source,stream,line));
          CREATE TABLE IF NOT EXISTS refs (import_id TEXT, source TEXT, stream TEXT, line INTEGER,
              PRIMARY KEY(import_id,source,stream,line));
          CREATE INDEX IF NOT EXISTS record_accounts ON records(source,account_id,fingerprint);
          CREATE INDEX IF NOT EXISTS record_latest ON records(source,stream,account_id,fingerprint,line);
          CREATE INDEX IF NOT EXISTS refs_origin ON refs(source,stream,line);
            """)
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def active_sql():
        return "EXISTS(SELECT 1 FROM refs x JOIN imports i ON i.id=x.import_id WHERE i.active=1 AND x.source=r.source AND x.stream=r.stream AND x.line=r.line)"

    def preview(self, archive_path, preview_id, check, progress):
        if not IDENTIFIER.fullmatch(preview_id):
            raise ValueError("预览标识无效")
        staging_path = self.directory / "previews" / f"{preview_id}.sqlite3"
        staging_path.parent.mkdir(parents=True, exist_ok=True)
        staged = sqlite3.connect(staging_path)
        counts = dict(newRecords=0, duplicateRecords=0, conflicts=0, records=0)
        conflict_examples = []
        try:
            staged.execute("CREATE TABLE staged (stream TEXT,line INTEGER,hash TEXT,object_hash TEXT,object_row INTEGER,period INTEGER,category TEXT,at_us INTEGER,account_id TEXT,fingerprint TEXT,market_id TEXT,summary TEXT,PRIMARY KEY(stream,line))")
            staged.execute("CREATE TABLE metadata (content_hash TEXT, can_import INTEGER)")
            with validated_archive(archive_path) as (archive, manifest), self.connect() as db:
                source_id = manifest["source"]["id"]
                for index, entry in enumerate(manifest["entries"]):
                    check()
                    for object_index, (number, row) in enumerate(object_rows(archive, entry)):
                        if counts["records"] % 500 == 0:
                            check()
                            progress(objects=index, totalObjects=len(manifest["entries"]), **counts)
                        counts["records"] += 1
                        sha = digest(row)
                        previous = staged.execute("SELECT hash FROM staged WHERE stream=? AND line=?", (entry["stream"], number)).fetchone()
                        if previous is not None:
                            counts["duplicateRecords" if previous[0] == sha else "conflicts"] += 1
                            if previous[0] != sha and len(conflict_examples) < 20:
                                conflict_examples.append(dict(stream=entry["stream"], line=number))
                            continue
                        account_id, fingerprint, market_id, summary = describe(row)
                        staged.execute("INSERT INTO staged VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                       (entry["stream"], number, sha, entry["sha256"], object_index,
                                        entry["period"], entry["category"], timestamp(row), account_id,
                                        fingerprint, market_id, summary))
                        old = db.execute("SELECT r.hash," + self.active_sql() + " AS active FROM records r WHERE source=? AND stream=? AND line=?",
                                         (source_id, entry["stream"], number)).fetchone()
                        if old is not None and old["hash"] != sha:
                            counts["conflicts"] += 1
                            if len(conflict_examples) < 20:
                                conflict_examples.append(dict(stream=entry["stream"], line=number))
                        elif old is not None and old["active"]:
                            counts["duplicateRecords"] += 1
                        else:
                            counts["newRecords"] += 1
                check()
                staged.execute("INSERT INTO metadata VALUES (?,?)", (manifest["contentHash"], int(counts["conflicts"] == 0)))
                staged.commit()
                progress(objects=len(manifest["entries"]), totalObjects=len(manifest["entries"]), rows=counts["records"], **counts)
                result = dict(previewId=preview_id, packageId=manifest["packageId"], source=manifest["source"],
                              selection=manifest["selection"], warnings=manifest["warnings"],
                              warningCount=manifest["warningCount"], missing=manifest["missing"],
                              conflictExamples=conflict_examples, canImport=counts["conflicts"] == 0, **counts)
                return result
        finally:
            staged.close()

    def commit(self, archive_path, preview_id, check, progress):
        if not IDENTIFIER.fullmatch(preview_id):
            raise ValueError("预览标识无效")
        staged = sqlite3.connect((self.directory / 'previews' / (preview_id + '.sqlite3')).resolve().as_uri() + "?mode=ro", uri=True)
        added = duplicates = 0
        try:
            with validated_archive(archive_path) as (archive, manifest), self.connect() as db:
                source_id, package_id = manifest["source"]["id"], manifest["packageId"]
                metadata = staged.execute("SELECT * FROM metadata").fetchone()
                if not metadata or metadata[0] != manifest["contentHash"] or not metadata[1]:
                    raise ValueError("预览已失效、与文件不符或包含冲突，请重新预览")
                previous = db.execute("SELECT id,active,content_hash FROM imports WHERE id=? OR content_hash=?",
                                      (package_id, manifest["contentHash"])).fetchone()
                if previous and (previous["id"] != package_id or previous["content_hash"] != manifest["contentHash"]):
                    raise ValueError("数据包标识冲突，已拒绝覆盖原归集记录")
                check()
                if previous and previous["active"]:
                    return dict(packageId=previous["id"], newRecords=0, alreadyImported=True)
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO sources VALUES (?,?) ON CONFLICT(id) DO UPDATE SET label=excluded.label",
                           (source_id, manifest["source"]["label"]))
                objects = self.directory / "objects"
                objects.mkdir(exist_ok=True)
                for index, entry in enumerate(manifest["entries"]):
                    check()
                    target = objects / (entry["sha256"] + ".ndjson.gz")
                    if not target.exists():
                        raw = archive.read(f"objects/{entry['sha256']}.ndjson")
                        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                            raise ValueError("分块在预览后改变，已拒绝归集")
                        temporary = objects / (uuid4().hex + ".partial")
                        try:
                            with temporary.open("xb") as handle:
                                handle.write(gzip.compress(raw, compresslevel=3, mtime=0))
                                handle.flush()
                                os.fsync(handle.fileno())
                            temporary.replace(target)
                        finally:
                            if temporary.is_file():
                                temporary.unlink()
                    elif target.is_symlink():
                        raise ValueError("归集对象目录包含链接")
                    else:
                        with gzip.open(target, "rb") as handle:
                            raw = handle.read(MAX_ROW_BYTES * 2 + 1)
                        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                            raise ValueError("已有归集对象损坏，请先核对归集存储")
                    progress(objects=index + 1, totalObjects=len(manifest["entries"]))
                sync_directory(objects)
                for index, row in enumerate(staged.execute("SELECT * FROM staged ORDER BY stream,line")):
                    if index % 500 == 0:
                        check()
                        progress(rows=index)
                    stream, number, sha = row[:3]
                    old = db.execute("SELECT r.hash," + self.active_sql() + " AS active FROM records r WHERE source=? AND stream=? AND line=?",
                                     (source_id, stream, number)).fetchone()
                    if old is not None and old["hash"] != sha:
                        raise ValueError("同一来源同一位置出现不同历史，已拒绝覆盖；请核对设备来源")
                    duplicates += int(old is not None and bool(old["active"]))
                    added += int(old is None or not old["active"])
                    db.execute("INSERT OR IGNORE INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (source_id, *row))
                    db.execute("INSERT OR IGNORE INTO refs VALUES (?,?,?,?)", (package_id, source_id, stream, number))
                check()
                progress(rows=added + duplicates)
                db.execute("INSERT INTO imports VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET active=1,at_us=excluded.at_us,added=excluded.added,duplicates=excluded.duplicates",
                           (package_id, manifest["contentHash"], source_id, manifest["selection"]["kind"],
                            time.time_ns() // 1000, 1, canonical(manifest).decode(), added, duplicates))
                return dict(packageId=package_id, newRecords=added, duplicateRecords=duplicates, alreadyImported=False)
        finally:
            staged.close()

    def undo(self, package_id):
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM imports WHERE id=?", (package_id,)).fetchone():
                raise ValueError("未找到这次归集")
            db.execute("UPDATE imports SET active=0 WHERE id=?", (package_id,))
        return dict(packageId=package_id, active=False)

    def query(self, *, source="", search="", sizing="", page=1, page_size=30):
        page, page_size = int(page), int(page_size)
        if page < 1 or page_size not in (30, 50, 100) or len(search) > 160 or sizing not in {"", "fixed", "martin11"}:
            raise ValueError("筛选或分页参数无效")
        if source and not IDENTIFIER.fullmatch(source):
            raise ValueError("来源标识无效")
        with self.connect() as db:
            active = self.active_sql()
            sources = [dict(row) for row in db.execute("SELECT s.id,s.label,COUNT(*) AS records,COUNT(DISTINCT r.market_id) AS markets,MIN(r.at_us) AS firstUs,MAX(r.at_us) AS lastUs FROM records r JOIN sources s ON s.id=r.source WHERE " + active + " GROUP BY s.id,s.label ORDER BY s.label")]
            imports = [dict(row) for row in db.execute("SELECT id,source,kind,at_us AS atUs,active,added,duplicates FROM imports ORDER BY at_us DESC LIMIT 100")]
            where, parameters = "", []
            if source:
                where += " AND r.source=?"
                parameters.append(source)
            sql = ("SELECT r.source,r.stream,r.summary,r.line FROM records r WHERE r.summary IS NOT NULL AND " + active + where
                   + " AND NOT EXISTS(SELECT 1 FROM records n WHERE n.source=r.source AND n.stream=r.stream AND n.account_id=r.account_id AND n.fingerprint=r.fingerprint AND n.line>r.line AND "
                   + active.replace("r.", "n.") + ") ORDER BY r.source,r.account_id,r.fingerprint")
            accounts = []
            for record in db.execute(sql, parameters):
                value = json.loads(record["summary"])
                if sizing and value.get("sizing") != sizing:
                    continue
                if search and search.casefold() not in (str(value.get("rule", "")) + " " + str(value.get("id", ""))).casefold():
                    continue
                value.update(sourceId=record["source"], stream=record["stream"])
                accounts.append(value)
            total = len(accounts)
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            return dict(sources=sources, imports=imports, accounts=accounts[(page-1)*page_size:page*page_size],
                        pagination=dict(page=page, pageSize=page_size, total=total, totalPages=pages),
                        summary=dict(records=sum(row["records"] for row in sources), sources=len(sources),
                                     uniqueMarkets=db.execute("SELECT COUNT(DISTINCT market_id) FROM records r WHERE " + active).fetchone()[0]),
                        accountingScope="source_cumulative_snapshot")

    def materialize(self, source_id, check, progress):
        """Produce ordinary NDJSON in a NEW research-only tree, never live data."""
        if not IDENTIFIER.fullmatch(source_id):
            raise ValueError("来源标识无效")
        target = self.directory / "research-views" / uuid4().hex
        target.mkdir(parents=True)
        cache = OrderedDict()
        with self.connect() as db:
            source = db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
            if source is None:
                raise ValueError("未找到归集来源")
            rows = db.execute("SELECT r.* FROM records r WHERE r.source=? AND " + self.active_sql() + " ORDER BY stream,line", (source_id,))
            handle = None
            current_stream = None
            count = 0
            try:
                for record in rows:
                    if count % 500 == 0:
                        check()
                        progress(rows=count)
                    stream = record["stream"]
                    if stream != current_stream:
                        if handle:
                            handle.close()
                        path = target / stream
                        path.parent.mkdir(parents=True, exist_ok=True)
                        handle = path.open("xb")
                        current_stream = stream
                    object_hash = record["object_hash"]
                    if object_hash not in cache:
                        with gzip.open(self.directory / "objects" / (object_hash + ".ndjson.gz"), "rb") as source_file:
                            raw = source_file.read(MAX_ROW_BYTES * 2 + 1)
                        if hashlib.sha256(raw).hexdigest() != object_hash:
                            raise ValueError("已归集分块损坏，请重新核对数据包")
                        cache[object_hash] = raw.splitlines()
                        if len(cache) > 4:
                            cache.popitem(last=False)
                    row = json.loads(cache[object_hash][record["object_row"]])["value"]
                    handle.write(canonical(row) + (b"" if stream.endswith(".json") else b"\n"))
                    count += 1
                check()
                progress(rows=count)
            finally:
                if handle:
                    handle.close()
            note = dict(format="research-view", source=dict(source), records=count, complete=True,
                        purpose="仅用于研究回测；保留各来源，禁止作为合并实时账户恢复目录")
            (target / "COLLECTION.json").write_bytes(canonical(note))
        return dict(path=str(target), records=count, sourceId=source_id)
