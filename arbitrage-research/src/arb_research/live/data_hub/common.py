from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

BEIJING = timezone(timedelta(hours=8))
FORMAT = "arbitrage.paper-data"
VERSION = 1
CHUNK_BYTES = 2 * 1024 * 1024
MAX_ROW_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_PACKAGE_BYTES = 64 * 1024 ** 3
MAX_EXPANDED_BYTES = 256 * 1024 ** 3
HEX = re.compile(r"[0-9a-f]{64}\Z")
IDENTIFIER = re.compile(r"[0-9a-f]{32}\Z")
SENSITIVE = re.compile(r"private.?key|api.?key|api.?secret|passphrase|password|credential|authorization|cookie|secret|access.?token|refresh.?token|^proxy$", re.I)


class Cancelled(RuntimeError):
    pass


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def strict_json(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("数据包含重复JSON字段")
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda _v: (_ for _ in ()).throw(ValueError("数据包含非有限数值")))


def redact(value, depth=0):
    if depth > 40:
        raise ValueError("记录嵌套过深")
    if isinstance(value, dict):
        return {key: "[已移除凭据]" if SENSITIVE.search(key) else redact(item, depth + 1)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, depth + 1) for item in value]
    if isinstance(value, str):
        return re.sub(r"(https?://)[^\s/@:]+:[^\s/@]+@", r"\1[已移除凭据]@", value)
    return value


def timestamp(row):
    for key in ("atUs", "receivedTimeUs", "receivedUs", "timestampUs", "observedAtUs"):
        value = row.get(key)
        if isinstance(value, bool):
            continue
        try:
            result = int(value)
            if 0 < result < 2 ** 63:
                return result
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def date_us(value, *, end=False):
    if not value:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("日期须为YYYY-MM-DD，按北京时间筛选")
    try:
        day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=BEIJING)
    except ValueError as exc:
        raise ValueError("日期无效") from exc
    return int((day + (timedelta(days=1) if end else timedelta())).timestamp() * 1_000_000)


def selection(body):
    if not isinstance(body, dict) or set(body) - {"kind", "from", "to", "periods", "incremental"}:
        raise ValueError("仅允许包类型、日期、市场周期和增量选项")
    kind, periods = body.get("kind", "statistics"), body.get("periods", [5, 15])
    if kind not in {"statistics", "market"}:
        raise ValueError("请选择统计包或行情包")
    if not isinstance(periods, list) or not periods or any(type(p) is not int or p not in (5, 15) for p in periods):
        raise ValueError("市场周期仅支持5分钟和15分钟")
    start, end = date_us(body.get("from", "")), date_us(body.get("to", ""), end=True)
    if start is not None and end is not None and start >= end:
        raise ValueError("开始日期不能晚于结束日期")
    incremental = body.get("incremental", True)
    if type(incremental) is not bool:
        raise ValueError("增量选项需要布尔值")
    return dict(kind=kind, **{"from": body.get("from", ""), "to": body.get("to", "")},
                periods=sorted(set(periods)), incremental=incremental)


def within(row, selected):
    at = timestamp(row)
    # Definitions / manifests without a timestamp are retained as context.
    if at is None:
        return True
    start, end = date_us(selected["from"]), date_us(selected["to"], end=True)
    return (start is None or at >= start) and (end is None or at < end)
