"""Validate data-only ZIPs without extracting caller-controlled paths."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import PurePosixPath
import stat
import re
import zipfile

from .common import (FORMAT, VERSION, HEX, IDENTIFIER, MAX_EXPANDED_BYTES,
                     MAX_MANIFEST_BYTES, MAX_ROW_BYTES, canonical, digest, selection, strict_json)
from .sources import MARKET_STREAMS


def validate_stream(value):
    if not isinstance(value, str) or len(value) > 500:
        raise ValueError("数据流路径无效")
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or path.as_posix() != value or ".." in path.parts
            or any(p.startswith(".") for p in path.parts) or "\\" in value or ":" in value
            or any(p.endswith((".", " ")) or re.search(r'[<>"|?*\x00-\x1f]', p)
                   or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", p, re.I) for p in path.parts)
            or path.parts[0] not in {"live_monitor", "cross_market_validation", "cross_market_validation_15m", "context"}):
        raise ValueError("数据包包含不允许的路径")
    if path.parts[0] == "context":
        allowed = len(path.parts) == 2 and path.suffix == ".json" and HEX.fullmatch(path.stem)
    else:
        allowed = (len(path.parts) >= 3 and path.parts[1] in MARKET_STREAMS
                   and value.endswith((".ndjson", ".jsonl")))
        if len(path.parts) >= 4 and path.parts[:2] == ("live_monitor", "candidates"):
            allowed = (path.name in {"manifest.json", "accounts.ndjson"}
                       or ("observations" in path.parts and value.endswith((".ndjson", ".jsonl"))))
    if not allowed:
        raise ValueError("数据包只接受已知账本、策略清单和行情数据流")
    return value


def validate_entry_stream(stream, period, category):
    validate_stream(stream)
    parts = PurePosixPath(stream).parts
    expected_period = 15 if parts[0] == "cross_market_validation_15m" else 5
    expected_category = ("context" if parts[0] == "context" else "account"
                         if parts[-1] == "accounts.ndjson" else parts[1])
    if period != expected_period or category != expected_category:
        raise ValueError("数据流的市场周期或分类不符")


@contextmanager
def validated_archive(path):
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError("不是完整有效的ArbData归集ZIP") from exc
    try:
        names = archive.namelist()
        if len(names) != len(set(names)) or len(names) > 100_000 or "manifest.json" not in names:
            raise ValueError("ZIP目录重复、过大或缺少清单")
        total = 0
        for info in archive.infolist():
            mode = info.external_attr >> 16
            if (info.flag_bits & 1 or info.is_dir() or stat.S_ISLNK(mode)
                    or info.file_size < 0 or info.file_size > MAX_ROW_BYTES * 2):
                raise ValueError("不接受加密、链接、目录或超大分块")
            total += info.file_size
        if total > MAX_EXPANDED_BYTES:
            raise ValueError("归集包解压后超过允许大小")
        info = archive.getinfo("manifest.json")
        if info.file_size > MAX_MANIFEST_BYTES:
            raise ValueError("清单过大")
        manifest = strict_json(archive.read(info))
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
            raise ValueError("不支持此归集包格式或版本")
        if set(manifest) != {"format", "version", "packageId", "source", "createdAtUs", "selection", "entries",
                             "recordCount", "warningCount", "warnings", "missing", "semantics", "contentHash"}:
            raise ValueError("归集包清单字段不完整或含未知字段")
        if not isinstance(manifest["packageId"], str) or not IDENTIFIER.fullmatch(manifest["packageId"]):
            raise ValueError("归集包标识无效")
        source = manifest["source"]
        if (not isinstance(source, dict) or set(source) != {"id", "label"}
                or not isinstance(source["id"], str) or not IDENTIFIER.fullmatch(source["id"]) or not isinstance(source["label"], str)
                or not 1 <= len(source["label"]) <= 64):
            raise ValueError("数据来源标识无效")
        if selection(manifest["selection"]) != manifest["selection"]:
            raise ValueError("数据包筛选范围无效")
        if (type(manifest["createdAtUs"]) is not int or manifest["createdAtUs"] <= 0
                or type(manifest["recordCount"]) is not int or manifest["recordCount"] < 0
                or type(manifest["warningCount"]) is not int or manifest["warningCount"] < 0
                or not isinstance(manifest["warnings"], list) or len(manifest["warnings"]) > 100
                or not isinstance(manifest["missing"], list) or len(manifest["missing"]) > 10
                or not all(isinstance(s, str) and len(s) <= 500 for s in manifest["missing"])
                or manifest["semantics"] != "independent-source-records; not a merged live account"):
            raise ValueError("数据包元数据无效")
        for warning in manifest["warnings"]:
            if (not isinstance(warning, dict) or set(warning) != {"stream", "line", "message"}
                    or not isinstance(warning["stream"], str) or len(warning["stream"]) > 500
                    or type(warning["line"]) is not int or warning["line"] < 0
                    or not isinstance(warning["message"], str) or len(warning["message"]) > 500):
                raise ValueError("数据包质量提示无效")
        if digest({key: value for key, value in manifest.items() if key != "contentHash"}) != manifest["contentHash"]:
            raise ValueError("归集包清单校验失败")
        entries = manifest["entries"]
        if not isinstance(entries, list) or len(entries) > 100_000:
            raise ValueError("归集包分块清单无效")
        expected = {"manifest.json"}
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"stream", "period", "category", "sha256", "bytes", "rows"}:
                raise ValueError("归集分块字段无效")
            validate_stream(entry["stream"])
            validate_entry_stream(entry["stream"], entry["period"], entry["category"])
            if (manifest["selection"]["kind"] == "statistics"
                    and entry["category"] not in {"account", "paper", "quality", "markets", "labels", "context"}
                    and not entry["stream"].endswith("/manifest.json")):
                raise ValueError("统计包中包含行情包专属数据流")
            if entry["category"] != "context" and entry["period"] not in manifest["selection"]["periods"]:
                raise ValueError("数据包包含所选周期之外的数据")
            if (type(entry["period"]) is not int or entry["period"] not in (5, 15)
                    or not isinstance(entry["category"], str) or len(entry["category"]) > 40
                    or not HEX.fullmatch(str(entry["sha256"]))
                    or type(entry["bytes"]) is not int or not 0 < entry["bytes"] <= MAX_ROW_BYTES * 2
                    or type(entry["rows"]) is not int or not 0 < entry["rows"] <= 200_000):
                raise ValueError("归集分块参数无效")
            name = f"objects/{entry['sha256']}.ndjson"
            expected.add(name)
            if name not in names or archive.getinfo(name).file_size != entry["bytes"]:
                raise ValueError("归集分块缺失或长度不符")
        if set(names) != expected:
            raise ValueError("归集包包含清单以外的文件")
        if sum(e["rows"] for e in entries if e["category"] != "context") != manifest["recordCount"]:
            raise ValueError("清单记录总数不符")
        yield archive, manifest
    except (KeyError, TypeError, RecursionError, UnicodeError, zipfile.BadZipFile) as exc:
        raise ValueError("归集包内容损坏或不完整") from exc
    finally:
        archive.close()


def object_rows(archive, entry):
    raw = archive.read(f"objects/{entry['sha256']}.ndjson")
    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise ValueError("归集分块内容校验失败")
    lines = raw.splitlines(keepends=True)
    if len(lines) != entry["rows"]:
        raise ValueError("归集分块记录数不符")
    for line in lines:
        if not line.endswith(b"\n") or len(line) > MAX_ROW_BYTES:
            raise ValueError("分块包含不完整或过大的记录")
        row = strict_json(line)
        if (not isinstance(row, dict) or set(row) != {"line", "value"}
                or type(row["line"]) is not int or not 1 <= row["line"] < 2 ** 63 or not isinstance(row["value"], dict)):
            raise ValueError("分块记录格式无效")
        if entry["stream"].endswith(".json") and row["line"] != 1:
            raise ValueError("JSON清单只能包含一个版本快照")
        # Require canonical encoding so row hashes do not depend on transport whitespace.
        if canonical(row) + b"\n" != line:
            raise ValueError("分块记录不是标准编码")
        yield row["line"], row["value"]
