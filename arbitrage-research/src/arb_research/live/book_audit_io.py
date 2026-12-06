"""Read immutable prefixes of live logs without acquiring writer locks."""
from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import io
import json
import os
import zlib
from pathlib import Path
from typing import Callable, Iterator


@dataclass(frozen=True)
class InputFile:
    path: Path
    stream: str
    size: int
    mtime_ns: int
    device: int
    inode: int


class PrefixReader(io.RawIOBase):
    """Never follow a live writer past the file size seen at discovery."""
    def __init__(self, path: Path, size: int):
        super().__init__()
        self.handle = path.open("rb")
        self.remaining = size

    def readable(self):
        return True

    def readinto(self, target):
        if not self.remaining:
            return 0
        data = self.handle.read(min(len(target), self.remaining))
        target[:len(data)] = data
        self.remaining -= len(data)
        return len(data)

    def close(self):
        self.handle.close()
        super().close()


def discover(root: Path) -> list[InputFile]:
    """Only log streams used by this audit; no caches, locks or account writes."""
    result = []
    for stream in ("raw", "events", "signals", "sessions"):
        folder = root / stream
        if not folder.is_dir() or folder.is_symlink():
            continue
        for directory, children, names in os.walk(folder, followlinks=False):
            children[:] = sorted(name for name in children if not (Path(directory) / name).is_symlink())
            for name in sorted(names):
                path = Path(directory) / name
                if name.endswith((".ndjson", ".ndjson.gz", ".jsonl", ".jsonl.gz")) and not path.is_symlink():
                    info = path.stat()
                    if path.is_file():
                        result.append(InputFile(path, stream, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino))
    candidate_root = root / "candidates"
    families = ["v1", "inventory-v1"]
    batches = candidate_root / "batches"
    if not candidate_root.is_symlink() and batches.is_dir() and not batches.is_symlink():
        families += ["batches/" + path.name for path in sorted(batches.iterdir())
                     if path.is_dir() and not path.is_symlink()]
    for family in families if not candidate_root.is_symlink() else []:
        folder = root / "candidates" / family
        if folder.is_symlink():
            continue
        for name in ("accounts.ndjson", "accounts.ndjson.gz"):
            path = folder / name
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                result.append(InputFile(path, family, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino))
        if family.startswith("batches/"):
            path = folder / "manifest.json"
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                result.append(InputFile(path, "manifest/"+family, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino))
    return sorted(result, key=lambda item: str(item.path))


def prefix_sha256(item: InputFile) -> str:
    digest, remaining = hashlib.sha256(), item.size
    if item.path.is_symlink():
        raise OSError("input was replaced by a symbolic link")
    with item.path.open("rb") as handle:
        while remaining:
            data = handle.read(min(1024 * 1024, remaining))
            if not data:
                raise OSError("input shrank before its frozen prefix could be read")
            digest.update(data)
            remaining -= len(data)
    return digest.hexdigest()


def rows(item: InputFile, problem: Callable[[dict], None]) -> Iterator[tuple[int, dict]]:
    """Yield complete JSON lines, including complete lines in an active gzip."""
    number = 0
    try:
        with PrefixReader(item.path, item.size) as prefix:
            buffered = io.BufferedReader(prefix)
            stream = gzip.GzipFile(fileobj=buffered, mode="rb") if item.path.suffix == ".gz" else buffered
            try:
                for number, line in enumerate(stream, 1):
                    if not line.endswith(b"\n"):
                        problem(dict(path=str(item.path), line=number, code="incomplete_tail", detail="Frozen input ends before a newline; rerun after writer flushes."))
                        break
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("top-level log record is not an object")
                    except (ValueError, UnicodeDecodeError) as exc:
                        problem(dict(path=str(item.path), line=number, code="invalid_record", detail=str(exc)))
                        continue
                    yield number, row
            finally:
                stream.close()
    except (EOFError, OSError, zlib.error) as exc:
        problem(dict(path=str(item.path), line=number + 1, code="incomplete_or_invalid_stream", detail=str(exc)))


def check_input(item: InputFile, before: str) -> dict:
    result = dict(path=str(item.path), stream=item.stream, snapshotBytes=item.size,
                  snapshotMtimeNs=item.mtime_ns, sha256Before=before)
    try:
        if item.path.is_symlink():
            raise OSError("input was replaced by a symbolic link")
        after = item.path.stat()
        if (after.st_dev, after.st_ino) != (item.device, item.inode):
            result.update(status="replaced", sha256After=None)
        else:
            after_hash = prefix_sha256(item)
            result.update(sha256After=after_hash, currentBytes=after.st_size,
                          status=("prefix_changed" if after_hash != before else
                                  "appended_after_snapshot" if after.st_size > item.size else "unchanged"))
    except OSError as exc:
        result.update(status="unreadable_after_scan", error=str(exc))
    return result
