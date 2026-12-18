"""Incremental portable snapshots. Cursors advance only after a complete ZIP."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from uuid import uuid4
import zipfile

from ...platform_io import sync_directory
from .common import CHUNK_BYTES, FORMAT, VERSION, MAX_MANIFEST_BYTES, MAX_ROW_BYTES, canonical, digest, redact, within
from .archives import validate_entry_stream
from .sources import discover, records


def export_package(paper_dir, data_root, directory, identity, selected, check, progress, *, contexts=()):
    package_id = uuid4().hex
    output = directory / "exports" / f"{package_id}.arbdata.zip"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".partial")
    profile = digest(dict(source=identity["id"], selection={k: v for k, v in selected.items() if k != "incremental"}))
    cursor_db = None
    entries, seen_objects, changes, problems = [], set(), [], []
    count = warning_count = 0
    missing = []
    sources = discover(paper_dir, data_root, selected)
    for period, name in ((5, "cross_market_validation"), (15, "cross_market_validation_15m")):
        if period in selected["periods"] and (data_root is None or not (data_root / name).is_dir()):
            missing.append(f"{period}分钟跨市场采集目录未找到")
        elif period in selected["periods"] and not any(source.period == period for source in sources):
            missing.append(f"{period}分钟没有找到符合本次包类型和日期范围的数据文件")

    def problem(path, line, message):
        nonlocal warning_count
        warning_count += 1
        if len(problems) < 100:
            problems.append(dict(stream=path, line=line, message=message))

    try:
        cursor_db = sqlite3.connect(directory / "export-cursors.sqlite3")
        cursor_db.execute("CREATE TABLE IF NOT EXISTS cursors (profile TEXT, stream TEXT, signature TEXT, last_line INTEGER, chain TEXT, PRIMARY KEY(profile,stream))")
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as archive:
            def put(stream, period, category, payload, rows):
                validate_entry_stream(stream, period, category)
                sha = hashlib.sha256(payload).hexdigest()
                if sha not in seen_objects:
                    archive.writestr(f"objects/{sha}.ndjson", payload)
                    seen_objects.add(sha)
                entries.append(dict(stream=stream, period=period, category=category,
                                    sha256=sha, bytes=len(payload), rows=rows))

            if 5 in selected['periods']:
                from .candle_export import export_candles
                count += export_candles(paper_dir,selected,cursor_db,profile,changes,put,check)

            for index, source in enumerate(sources):
                check()
                item = source.item
                if source.context:
                    for _, definition in records(source, problem, check):
                        safe = redact(dict(kind="collector-manifest", sourceStream=source.stream, manifest=definition))
                        raw = canonical(dict(line=1, value=safe)) + b"\n"
                        if len(raw) > MAX_ROW_BYTES:
                            raise ValueError("策略清单过大，未生成数据包")
                        put("context/" + digest(safe) + ".json", 5, "context", raw, 1)
                    progress(files=index + 1, totalFiles=len(sources), rows=count, stream=source.stream)
                    continue
                signature = json.dumps([item.size, item.mtime_ns, item.device, item.inode])
                previous = cursor_db.execute("SELECT signature,last_line,chain FROM cursors WHERE profile=? AND stream=?",
                                             (profile, source.stream)).fetchone() if selected["incremental"] else None
                # Closed, unchanged partitions need no decompression or hashing.
                if previous and previous[0] == signature:
                    progress(files=index + 1, totalFiles=len(sources), rows=count, stream=source.stream)
                    continue
                previous_line = previous[1] if previous else 0
                chain, last_line, checked_prefix = hashlib.sha256(), 0, not previous or previous_line == 0
                payload, chunk_rows = bytearray(), 0
                before_problems = warning_count
                for number, row in records(source, problem, check):
                    encoded = canonical(dict(line=number, value=redact(row))) + b"\n"
                    if len(encoded) > MAX_ROW_BYTES:
                        raise ValueError("标准化后的单条记录过大，未生成数据包")
                    chain.update(encoded)
                    last_line = number
                    if number == previous_line:
                        if chain.hexdigest() != previous[2]:
                            raise ValueError(f"{source.stream} 的已导出历史发生变化；请先核对来源，不能作为普通增量覆盖")
                        checked_prefix = True
                    if number <= previous_line or not within(row, selected):
                        continue
                    if payload and len(payload) + len(encoded) > CHUNK_BYTES:
                        put(source.stream, source.period, source.category, bytes(payload), chunk_rows)
                        payload, chunk_rows = bytearray(), 0
                    payload.extend(encoded)
                    chunk_rows += 1
                    count += 1
                    if count % 500 == 0:
                        progress(files=index, totalFiles=len(sources), rows=count, stream=source.stream)
                if previous and not checked_prefix:
                    raise ValueError(f"{source.stream} 的历史缩短或源记录改变，已停止增量导出")
                if payload:
                    put(source.stream, source.period, source.category, bytes(payload), chunk_rows)
                # An unfinished gzip may grow without changing the last complete
                # record. Do not fast-skip it on the next export.
                stable_signature = signature if warning_count == before_problems else ""
                changes.append((profile, source.stream, stable_signature, last_line, chain.hexdigest()))
                progress(files=index + 1, totalFiles=len(sources), rows=count, stream=source.stream)
            for context in contexts:
                check()
                safe = redact(context)
                raw = canonical(dict(line=1, value=safe)) + b"\n"
                if len(raw) > MAX_ROW_BYTES:
                    raise ValueError("策略定义过大，未生成数据包")
                put("context/" + digest(safe) + ".json", 5, "context", raw, 1)
            manifest = dict(format=FORMAT, version=VERSION, packageId=package_id,
                            source=dict(id=identity["id"], label=identity["label"]),
                            createdAtUs=time.time_ns() // 1000, selection=selected,
                            entries=entries, recordCount=count,
                            warningCount=warning_count, warnings=problems, missing=missing,
                            semantics="independent-source-records; not a merged live account")
            manifest["contentHash"] = digest(manifest)
            manifest_bytes = canonical(manifest)
            if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                raise ValueError("文件过多，请缩小日期范围分批导出")
            archive.writestr("manifest.json", manifest_bytes)
        check()
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        temporary.replace(output)
        sync_directory(output.parent)
        cursor_db.executemany("INSERT OR REPLACE INTO cursors VALUES (?,?,?,?,?)", changes)
        cursor_db.commit()
        return dict(packageId=package_id, filename=f"ArbData-{selected['kind']}-{package_id[:8]}.arbdata.zip",
                    path=str(output), bytes=output.stat().st_size, records=count,
                    contextRecords=sum(entry["rows"] for entry in entries if entry["category"] == "context"),
                    objects=len(seen_objects), warningCount=warning_count, warnings=problems, missing=missing,
                    periods=selected["periods"], kind=selected["kind"], incremental=selected["incremental"])
    finally:
        if cursor_db is not None:
            cursor_db.close()
        # This is our unique, unfinished output, never a user input directory.
        if temporary.is_file() and not temporary.is_symlink():
            temporary.unlink()
