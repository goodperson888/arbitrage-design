"""Explicit public-data allowlist, frozen prefixes and bounded record reads."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
import io
import os
from pathlib import Path
import re
import stat
import zlib

from ..book_audit_io import InputFile, PrefixReader
from ...platform_io import open_regular
from .common import MAX_ROW_BYTES, strict_json

MARKET_STREAMS = {"raw", "events", "signals", "paper", "markets", "labels", "features",
                  "venue_snapshots", "lead_lag", "polymarket_snapshots", "polymarket_trades",
                  "health", "sessions", "quality", "execution_metadata"}
STAT_STREAMS = {"paper", "quality"}


def ordinary_directory(path):
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
    except FileNotFoundError:
        return False


class FrozenReader(PrefixReader):
    def __init__(self, item):
        io.RawIOBase.__init__(self)
        self.handle = os.fdopen(open_regular(item.path, os.O_RDONLY), "rb")
        info = os.fstat(self.handle.fileno())
        if (info.st_dev, info.st_ino) != (item.device, item.inode) or info.st_size < item.size:
            self.handle.close()
            raise ValueError("采集文件已替换或缩短，请重新导出")
        self.remaining = item.size


@dataclass(frozen=True)
class SourceFile:
    item: InputFile
    stream: str
    period: int
    category: str
    context: bool = False


def _safe_walk(folder):
    if not ordinary_directory(folder):
        return
    for directory, children, names in os.walk(folder, followlinks=False):
        children[:] = sorted(n for n in children if not n.startswith(".") and ordinary_directory(Path(directory) / n))
        for name in sorted(names):
            path = Path(directory) / name
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and not path.is_symlink()
                    and not getattr(info, "st_file_attributes", 0) & 0x400):
                yield path, info


def discover(paper_dir, data_root, selected):
    roots = [("live_monitor", paper_dir, 5)]
    if data_root is not None:
        roots += [("cross_market_validation", data_root / "cross_market_validation", 5),
                  ("cross_market_validation_15m", data_root / "cross_market_validation_15m", 15)]
    result = []
    for family, root, period in roots:
        if period not in selected["periods"] or root is None or not ordinary_directory(root):
            continue
        allowed = MARKET_STREAMS if selected["kind"] == "market" else STAT_STREAMS | {"labels", "markets"}
        for stream in sorted(allowed | ({"candidates"} if family == "live_monitor" else set())):
            folder = root / stream
            for path, info in _safe_walk(folder):
                relative = path.relative_to(root)
                is_log = path.name.endswith((".ndjson", ".ndjson.gz", ".jsonl", ".jsonl.gz"))
                context = path.name == "manifest.json" and stream == "candidates"
                if stream == "candidates":
                    accounts = path.name in {"accounts.ndjson", "accounts.ndjson.gz"}
                    observations = "observations" in relative.parts and selected["kind"] == "market"
                    if not (accounts or context or observations):
                        continue
                if not is_log and not context:
                    continue
                # Date partitions are UTC. Include every UTC day touching the
                # selected Beijing date range; rows are filtered exactly later.
                match = re.search(r"(?:date=|/)(\d{4}-\d{2}-\d{2})(?:/|$)", "/" + relative.as_posix())
                if match:
                    day = datetime.strptime(match[1], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    from .common import date_us
                    start, end = date_us(selected["from"]), date_us(selected["to"], end=True)
                    if ((start is not None and int((day + timedelta(days=1)).timestamp()*1e6) <= start)
                            or (end is not None and int(day.timestamp()*1e6) >= end)):
                        continue
                key = family + "/" + relative.as_posix().removesuffix(".gz")
                result.append(SourceFile(InputFile(path, stream, info.st_size, info.st_mtime_ns,
                                                  info.st_dev, info.st_ino), key, period,
                                         "account" if path.name.startswith("accounts.") else stream, context))
    if len({source.stream for source in result}) != len(result):
        raise ValueError("同一数据流同时存在压缩和未压缩文件，请等归档完成后再导出")
    return sorted(result, key=lambda source: (source.stream, str(source.item.path)))


def records(source, problem, check):
    item = source.item
    if item.path.is_symlink():
        raise ValueError("采集文件被替换为链接，已停止导出")
    before = item.path.stat()
    if (before.st_dev, before.st_ino) != (item.device, item.inode) or before.st_size < item.size:
        raise ValueError("采集文件已替换或缩短，请重新导出")
    if source.context:
        if item.size > MAX_ROW_BYTES:
            raise ValueError("策略清单超过允许大小")
        with FrozenReader(item) as prefix:
            row = strict_json(prefix.read())
        if not isinstance(row, dict):
            raise ValueError("策略清单不是JSON对象")
        yield 1, row
        after = item.path.stat()
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (item.device, item.inode, item.size, item.mtime_ns):
            raise ValueError("策略清单在导出时改变，请重试")
        return
    with FrozenReader(item) as prefix:
        buffered = io.BufferedReader(prefix)
        stream = gzip.GzipFile(fileobj=buffered, mode="rb") if item.path.suffix == ".gz" else buffered
        number = 0
        try:
            while True:
                check()
                line = stream.readline(MAX_ROW_BYTES + 1)
                if not line:
                    break
                number += 1
                if len(line) > MAX_ROW_BYTES:
                    raise ValueError("单条采集记录过大，已停止导出")
                if not line.endswith(b"\n"):
                    problem(source.stream, number, "未完成尾行，留待下次导出")
                    break
                if not line.strip():
                    continue
                try:
                    row = strict_json(line)
                    if not isinstance(row, dict):
                        raise ValueError("不是JSON对象")
                except (ValueError, UnicodeError, RecursionError):
                    problem(source.stream, number, "无效记录，未打包")
                    continue
                yield number, row
        except EOFError:
            problem(source.stream, number, "压缩流尚未结束或尾部损坏；仅导出已解码完整行")
        except (gzip.BadGzipFile, zlib.error) as exc:
            raise ValueError("压缩采集文件损坏，未生成可导入包") from exc
        finally:
            stream.close()
    after = item.path.stat()
    if (after.st_dev, after.st_ino) != (item.device, item.inode) or after.st_size < item.size:
        raise ValueError("采集文件在导出时被替换或缩短，请重试")
