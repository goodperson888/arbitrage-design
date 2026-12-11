"""Disposable, JSON-only restart caches for read-only journal observers.

These caches are never used by an execution account. A missing, incompatible or
damaged cache falls back to the original append-only journal.
"""
from collections import Counter, defaultdict, deque
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time


# Only one historical reader receives a CPU slice at a time. Live account
# workers never acquire this gate.
HISTORY_GATE = threading.Lock()
HISTORY_SLICE_SECONDS = .04


def _pack(value):
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite checkpoint value")
        return value
    if isinstance(value, Decimal):
        return ["decimal", str(value)]
    if isinstance(value, deque):
        return ["deque", value.maxlen, [_pack(item) for item in value]]
    if isinstance(value, dict):
        return ["counter" if isinstance(value, Counter) else "map",
                [[_pack(key), _pack(item)] for key, item in value.items()]]
    if isinstance(value, (list, tuple, set)):
        return ["tuple" if isinstance(value, tuple) else "set" if isinstance(value, set) else "list",
                [_pack(item) for item in value]]
    raise ValueError(f"unsupported checkpoint type: {type(value).__name__}")


def _unpack(value, depth=0):
    if depth > 64:
        raise ValueError("checkpoint nesting limit")
    if value is None or type(value) in (str, int, bool, float):
        return value
    if not isinstance(value, list) or not value:
        raise ValueError("invalid checkpoint value")
    kind = value[0]
    decode = lambda item: _unpack(item, depth + 1)
    if kind == "decimal" and len(value) == 2:
        result = Decimal(value[1])
        if not result.is_finite():
            raise ValueError("non-finite checkpoint decimal")
        return result
    if kind == "deque" and len(value) == 3:
        if value[1] is not None and (type(value[1]) is not int or not 0 <= value[1] <= 10000):
            raise ValueError("invalid checkpoint deque")
        return deque((decode(item) for item in value[2]), maxlen=value[1])
    if len(value) != 2:
        raise ValueError("invalid checkpoint container")
    if kind in {"map", "counter"}:
        result = {decode(key): decode(item) for key, item in value[1]}
        return Counter(result) if kind == "counter" else result
    values = [decode(item) for item in value[1]]
    if kind == "tuple":
        return tuple(values)
    if kind == "set":
        return set(values)
    if kind == "list":
        return values
    raise ValueError("unknown checkpoint container")


def restore_fields(target, values, fields):
    if not isinstance(values, dict) or set(values) != set(fields):
        raise ValueError("checkpoint fields changed")
    for key in fields:
        before, value = getattr(target, key), values[key]
        if isinstance(before, defaultdict):
            if not isinstance(value, dict):
                raise ValueError("invalid checkpoint mapping")
            value = defaultdict(before.default_factory, value)
        elif before is not None and not isinstance(value, type(before)):
            raise ValueError(f"invalid checkpoint field: {key}")
        setattr(target, key, value)


class AnalysisCheckpoint:
    MAX_BYTES = 64 * 1024 * 1024
    SAMPLE_BYTES = 64 * 1024

    def __init__(self, journal: Path, kind: str, model):
        self.journal = Path(journal)
        self.path = self.journal.with_name(f"analysis-{kind}-v1.json")
        self.model = hashlib.sha256(json.dumps(model, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.attempted = False
        self.mode = "full"
        self.last_saved = time.monotonic()
        self.last_attempt = None
        self.error = None
        self.saved = False

    def due(self, ready=False):
        return (ready and not self.saved and self.last_attempt is None) or time.monotonic() - (
            self.last_attempt if self.last_attempt is not None else self.last_saved) >= 60

    def _anchor(self, handle, offset):
        handle.seek(0)
        head = handle.read(min(offset, self.SAMPLE_BYTES))
        handle.seek(max(0, offset - self.SAMPLE_BYTES))
        return hashlib.sha256(head + b"\0" + handle.read(min(offset, self.SAMPLE_BYTES))).hexdigest()

    def load(self):
        self.attempted = True
        try:
            if self.path.is_symlink() or self.path.stat().st_size > self.MAX_BYTES:
                return None
            envelope = json.loads(self.path.read_bytes())
            payload = envelope["payload"]
            raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
            if envelope["sha256"] != hashlib.sha256(raw).hexdigest() or payload["model"] != self.model:
                return None
            offset, saved = payload["offset"], payload["source"]
            with self.journal.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                if (type(offset) is not int or offset <= 0 or stat.st_size < offset
                        or [stat.st_dev, stat.st_ino] != saved["identity"]
                        or stat.st_mtime_ns < saved["mtimeNs"]
                        or (stat.st_size == offset and stat.st_mtime_ns != saved["mtimeNs"])
                        or self._anchor(handle, offset) != saved["anchor"]):
                    return None
            state = _unpack(payload["state"])
            self.saved = True
            return offset, state
        except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError, OverflowError):
            return None

    def save(self, offset, state, *, force=False):
        if offset <= 0 or (not force and not self.due()):
            return False
        self.last_attempt = time.monotonic()
        temporary = self.path.with_suffix(".json.tmp")
        try:
            if self.path.is_symlink() or temporary.is_symlink():
                return False
            with self.journal.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                if stat.st_size < offset:
                    return False
                source = dict(identity=[stat.st_dev, stat.st_ino], mtimeNs=stat.st_mtime_ns,
                              anchor=self._anchor(handle, offset))
            payload = dict(model=self.model, offset=offset, source=source, state=_pack(state))
            raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
            body = json.dumps(dict(payload=payload, sha256=hashlib.sha256(raw).hexdigest()),
                              separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
            if len(body) > self.MAX_BYTES:
                self.error = "分析缓存超过64MiB上限，继续使用原账本"
                return False
            temporary.write_bytes(body)
            temporary.replace(self.path)
            self.last_saved = time.monotonic()
            self.error = None
            self.saved = True
            return True
        except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"[:300]
            return False
