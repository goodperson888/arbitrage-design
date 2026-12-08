"""Local, cancellable data transfer jobs, isolated from trading and collectors."""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path
import platform
import shutil
import threading
import time
from uuid import uuid4

from .common import Cancelled, IDENTIFIER, MAX_PACKAGE_BYTES, canonical, selection, strict_json
from .exporter import export_package
from .registry import Registry
from .sources import ordinary_directory


class DataHub:
    def __init__(self, paper_dir=None, data_root=None, *, contexts=()):
        self.paper_dir = Path(paper_dir).absolute() if paper_dir else None
        self.data_root = Path(data_root).absolute() if data_root else (self.paper_dir.parent if self.paper_dir else None)
        self.directory = self.paper_dir / "data_hub" if self.paper_dir else None
        self.contexts = copy.deepcopy(contexts)
        self.registry = Registry(self.directory) if self.directory else None
        self._lock = threading.RLock()
        self._thread = None
        self._event = threading.Event()
        self._closed = False
        self._job = None

    def _ready(self):
        if self.directory is None:
            raise ValueError("未配置纸上数据目录，暂不能归集")
        # Refuse redirected storage; no files outside our configured tree are managed.
        for path in (self.paper_dir, self.directory, *(self.directory / name for name in (
                "exports", "uploads", "previews", "objects", "research-views"))):
            if path.exists() or path.is_symlink():
                if not ordinary_directory(path):
                    raise ValueError("归集目录不能是链接或非目录文件")
            else:
                path.mkdir(parents=True, exist_ok=True)
        for name in ("identity.json", "collection.sqlite3", "export-cursors.sqlite3"):
            path = self.directory / name
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError("归集存储文件类型无效")

    def _identity(self):
        self._ready()
        path = self.directory / "identity.json"
        machine = hashlib.sha256(platform.node().encode()).hexdigest()
        identity = strict_json(path.read_bytes()) if path.exists() else None
        if (not isinstance(identity, dict) or not IDENTIFIER.fullmatch(str(identity.get("id", "")))
                or not isinstance(identity.get("label"), str) or not 1 <= len(identity["label"]) <= 64):
            identity = dict(id=uuid4().hex, label="本机数据", machine=machine)
            self._save_identity(identity)
        elif identity.get("machine") != machine:
            # A copied ArbData directory on another computer becomes a new source.
            identity = dict(id=uuid4().hex, label=identity["label"] + "（副本）", machine=machine)
            identity["label"] = identity["label"][:64]
            self._save_identity(identity)
        return {key: identity[key] for key in ("id", "label")}

    def _save_identity(self, value):
        path = self.directory / "identity.json"
        temporary = self.directory / (uuid4().hex + ".identity.partial")
        try:
            with temporary.open("xb") as handle:
                handle.write(canonical(value))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            if temporary.is_file() and not temporary.is_symlink():
                temporary.unlink()

    def state(self):
        with self._lock:
            if self.directory is None:
                return dict(available=False, job=None)
            identity = self._identity()
            exports = []
            for path in (self.directory / "exports").glob("*.arbdata.zip"):
                package_id = path.name.removesuffix(".arbdata.zip")
                if IDENTIFIER.fullmatch(package_id) and path.is_file() and not path.is_symlink():
                    info = path.stat()
                    exports.append(dict(id=package_id, bytes=info.st_size, createdAtUs=info.st_mtime_ns // 1000))
            exports.sort(key=lambda row: row["createdAtUs"], reverse=True)
            return dict(available=True, identity=identity, directory=str(self.directory), job=copy.deepcopy(self._job), exports=exports[:10])

    def source(self, label):
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 64 or any(ord(c) < 32 for c in label):
            raise ValueError("设备名称请填写1–64个可见字符")
        with self._lock:
            self._idle()
            identity = self._identity()
            value = strict_json((self.directory / "identity.json").read_bytes())
            value["label"] = label.strip()
            self._save_identity(value)
            return dict(id=identity["id"], label=value["label"])

    def _idle(self):
        if self._closed:
            raise RuntimeError("归集服务正在关闭")
        if self._job and self._job["status"] in {"running", "cancelling"}:
            raise RuntimeError("已有归集任务，请等待完成或先取消")

    def _begin(self, kind):
        with self._lock:
            self._idle()
            self._ready()
            self._event = threading.Event()
            self._job = dict(id=uuid4().hex, kind=kind, status="running", startedAtUs=time.time_ns() // 1000, progress={})
            return copy.deepcopy(self._job)

    def _check(self):
        if self._event.is_set():
            raise Cancelled("归集任务已取消，现有账本不受影响")

    def _progress(self, **values):
        with self._lock:
            if self._job:
                self._job["progress"].update(values)

    def _run(self, worker):
        try:
            self._check()
            result = worker()
            status, error = "completed", None
        except Cancelled as exc:
            result, status, error = None, "cancelled", str(exc)
        except Exception as exc:
            result, status, error = None, "failed", str(exc)
        with self._lock:
            self._job.update(status=status, result=result, error=error, finishedAtUs=time.time_ns() // 1000)

    def _dispatch(self, worker):
        with self._lock:
            self._thread = threading.Thread(target=self._run, args=(worker,), daemon=True, name="paper-data-hub")
            self._thread.start()
            return copy.deepcopy(self._job)

    def export(self, body):
        selected = selection(body)
        with self._lock:
            identity = self._identity()
            self._begin("export")
            return self._dispatch(lambda: export_package(self.paper_dir, self.data_root, self.directory,
                identity, selected, self._check, self._progress, contexts=self.contexts))

    def upload(self, stream, length):
        if type(length) is not int or not 0 < length <= MAX_PACKAGE_BYTES:
            raise ValueError("数据包大小无效，单包最多64GiB；可缩小日期范围分批传输")
        with self._lock:
            job = self._begin("preview")
        upload_id = job["id"]
        path = self.directory / "uploads" / (upload_id + ".arbdata.zip")
        try:
            if shutil.disk_usage(self.directory).free < length + 64 * 1024 ** 2:
                raise ValueError("归集磁盘剩余空间不足，请缩小日期范围或清理其他文件")
            received = 0
            with path.open("xb") as handle:
                while received < length:
                    self._check()
                    block = stream.read(min(1024 * 1024, length - received))
                    if not block:
                        raise ValueError("上传提前中断，请重新选择完整数据包")
                    handle.write(block)
                    received += len(block)
                    self._progress(uploadedBytes=received, totalBytes=length)
            def preview():
                try:
                    return self.registry.preview(path, upload_id, self._check, self._progress)
                except Exception:
                    self._discard(upload_id)
                    raise
            return self._dispatch(preview)
        except Exception as exc:
            with self._lock:
                self._job.update(status="cancelled" if isinstance(exc, Cancelled) else "failed", error=str(exc))
            if path.is_file() and not path.is_symlink():
                path.unlink()
            raise

    def confirm(self, preview_id):
        with self._lock:
            self._ready()
            if not isinstance(preview_id, str) or not IDENTIFIER.fullmatch(preview_id):
                raise ValueError("预览标识无效")
            archive = self.directory / "uploads" / (preview_id + ".arbdata.zip")
            staged = self.directory / "previews" / (preview_id + ".sqlite3")
            if not archive.is_file() or archive.is_symlink() or not staged.is_file() or staged.is_symlink():
                raise ValueError("找不到完整预览，请重新上传")
            self._begin("import")
            def commit():
                result = self.registry.commit(archive, preview_id, self._check, self._progress)
                try:
                    self._discard(preview_id)
                except OSError:
                    result["cleanupWarning"] = "归集已提交；上传临时副本暂未清理，可稍后放弃预览清理"
                return result
            return self._dispatch(commit)

    def _discard(self, preview_id):
        for path in (self.directory / "uploads" / (preview_id + ".arbdata.zip"),
                     self.directory / "previews" / (preview_id + ".sqlite3")):
            if path.is_file() and not path.is_symlink():
                path.unlink()

    def discard(self, preview_id):
        if not isinstance(preview_id, str) or not IDENTIFIER.fullmatch(preview_id):
            raise ValueError("预览标识无效")
        with self._lock:
            self._idle()
            self._ready()
            self._discard(preview_id)
            return dict(discarded=True)

    def materialize(self, source_id):
        if not isinstance(source_id, str) or not IDENTIFIER.fullmatch(source_id):
            raise ValueError("来源标识无效")
        with self._lock:
            self._begin("materialize")
            return self._dispatch(lambda: self.registry.materialize(source_id, self._check, self._progress))

    def query(self, **kwargs):
        with self._lock:
            self._ready()
        return self.registry.query(**kwargs)

    def undo(self, package_id):
        if not isinstance(package_id, str) or not IDENTIFIER.fullmatch(package_id):
            raise ValueError("归集标识无效")
        with self._lock:
            self._idle()
            self._ready()
            return self.registry.undo(package_id)

    def cancel(self, job_id):
        with self._lock:
            if not self._job or self._job["id"] != job_id:
                raise ValueError("任务已改变，请刷新")
            if self._job["status"] == "running":
                self._event.set()
                self._job["status"] = "cancelling"
            return copy.deepcopy(self._job)

    def download(self, package_id):
        if not isinstance(package_id, str) or not IDENTIFIER.fullmatch(package_id):
            raise ValueError("导出标识无效")
        with self._lock:
            self._ready()
        path = self.directory / "exports" / (package_id + ".arbdata.zip")
        if not path.is_file() or path.is_symlink():
            raise ValueError("找不到已完成数据包")
        return path

    def stop(self):
        with self._lock:
            self._closed = True
            self._event.set()
            thread = self._thread
        if thread:
            thread.join(timeout=3)
