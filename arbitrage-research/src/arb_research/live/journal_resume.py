"""Disposable restart index over an authoritative, append-only account journal.

Money is never loaded from this index: it contains offsets and hashes of the
original account records. Missing/stale/corrupt indexes fall back to full replay.
Only the sole journal writer may maintain this index.
"""
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import time

from .startup import report_startup


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class JournalResume:
    VERSION = 1
    SAMPLE_BYTES = 64 * 1024
    MAX_CACHE_BYTES = 4 * 1024 * 1024

    def __init__(self, journal: Path, model: str):
        self.journal, self.model = journal, model
        self.path = journal.with_name("startup-index-v1.json")
        self.offset = 0
        self.accounts, self.special = {}, {}
        self.recent = deque(maxlen=80)
        self.first = None
        self.validated = False
        self.last_saved = time.monotonic()
        self.diagnostics = dict(mode="full", recordsRead=0, bytesRead=0)

    def _anchor(self, source, offset):
        source.seek(0)
        head = source.read(min(offset, self.SAMPLE_BYTES))
        source.seek(max(0, offset - self.SAMPLE_BYTES))
        tail = source.read(min(offset, self.SAMPLE_BYTES))
        return hashlib.sha256(head + b"\0" + tail).hexdigest()

    def _cached_rows(self, source):
        if self.path.is_symlink() or self.path.stat().st_size > self.MAX_CACHE_BYTES:
            raise ValueError("unsafe restart index")
        envelope = json.loads(self.path.read_bytes())
        cache = envelope["index"]
        if (envelope["sha256"] != hashlib.sha256(canonical(cache)).hexdigest()
                or cache["version"] != self.VERSION or cache["model"] != self.model):
            raise ValueError("restart index version/checksum mismatch")
        saved, current = cache["source"], os.fstat(source.fileno())
        offset = cache["offset"]
        if (type(offset) is not int or offset < 0 or current.st_size < offset
                or [current.st_dev, current.st_ino] != saved["identity"]
                or (current.st_size == offset and current.st_mtime_ns != saved["mtimeNs"])
                or current.st_mtime_ns < saved["mtimeNs"]
                or self._anchor(source, offset) != saved["anchor"]):
            raise ValueError("journal changed outside the indexed append-only suffix")
        references = [*cache["accounts"].values(), *cache["special"].values(), *cache["recent"]]
        if cache["first"]:
            references.append(cache["first"][1])
        rows = []
        for at, length, checksum in sorted({tuple(ref) for ref in references}):
            if at < 0 or length <= 0 or at + length > offset or length > 2 * 1024 * 1024:
                raise ValueError("restart index record outside journal")
            source.seek(at)
            raw = source.read(length)
            if not raw.endswith(b"\n") or hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError("indexed journal record changed")
            rows.append(json.loads(raw))
            self.diagnostics["bytesRead"] += length
        self.offset = offset
        self.accounts, self.special = cache["accounts"], cache["special"]
        self.recent = deque(cache["recent"], maxlen=80)
        self.first = cache["first"]
        return rows

    def note(self, row, offset, raw):
        if offset != self.offset:
            raise ValueError("restart index writer offset mismatch")
        ref = [offset, len(raw), hashlib.sha256(raw).hexdigest()]
        self.offset += len(raw)
        if row.get("account") is not None:
            self.accounts[row["account"]["id"]] = ref
        if row.get('type') == 'GAP_CONTROL':
            self.special['keep:'+row['parent']] = ref
        if row.get("type") == "CHECKPOINT":
            self.special["checkpoint"] = ref
        if "coverage" in row:
            self.special["coverage"] = ref
        if row.get("type") not in {"CHECKPOINT", "OBSERVATION"}:
            self.recent.append(ref)
        at = row["atUs"]
        if self.first is None or at < self.first[0]:
            self.first = [at, ref]

    def rows(self):
        started = last_report = time.monotonic()
        if not self.journal.exists():
            return
        with self.journal.open("rb") as source:
            try:
                retained = self._cached_rows(source)
            except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
                self.offset, self.accounts, self.special, self.first = 0, {}, {}, None
                self.recent.clear()
                retained = []
            else:
                self.diagnostics["mode"] = "indexed"
            for row in retained:
                self.diagnostics["recordsRead"] += 1
                yield row
            source.seek(self.offset)
            while True:
                at = source.tell()
                raw = source.readline()
                if not raw:
                    break
                row = json.loads(raw)  # Original corruption still fails closed.
                self.note(row, at, raw)
                self.diagnostics["recordsRead"] += 1
                self.diagnostics["bytesRead"] += len(raw)
                yield row
                if time.monotonic() - last_report >= 2:
                    report_startup("恢复账户账本", file=str(self.journal),
                                   readBytes=self.offset, totalBytes=os.fstat(source.fileno()).st_size)
                    last_report = time.monotonic()
        self.diagnostics["elapsedMs"] = round((time.monotonic() - started) * 1000, 1)
        report_startup("账户账本恢复完成", file=str(self.journal), **self.diagnostics)

    def save(self, *, force=False):
        if not self.validated or (not force and time.monotonic() - self.last_saved < 60):
            return False
        temporary = self.path.with_suffix(".json.tmp")
        try:
            if self.path.is_symlink() or temporary.is_symlink():
                return False
            with self.journal.open("rb") as source:
                stat = os.fstat(source.fileno())
                if stat.st_size != self.offset:
                    return False
                index = dict(version=self.VERSION, model=self.model, offset=self.offset,
                    source=dict(identity=[stat.st_dev, stat.st_ino], mtimeNs=stat.st_mtime_ns,
                                anchor=self._anchor(source, self.offset)),
                    accounts=self.accounts, special=self.special, recent=list(self.recent), first=self.first)
                body = canonical(dict(index=index, sha256=hashlib.sha256(canonical(index)).hexdigest()))
            with temporary.open("wb") as target:
                target.write(body)
                target.flush()
                os.fsync(target.fileno())
            temporary.replace(self.path)
            self.last_saved = time.monotonic()
            return True
        except (OSError, ValueError):
            # A cache problem must never change money or pause collection.
            return False
