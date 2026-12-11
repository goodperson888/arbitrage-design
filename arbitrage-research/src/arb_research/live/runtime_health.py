"""Small independent watchdog; it never acquires an account or market lock."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback


def memory_usage():
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (key, ctypes.c_size_t) for key in ("PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
            value = Counters()
            value.cb = ctypes.sizeof(value)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            query = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
            query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            if query(kernel.GetCurrentProcess(), ctypes.byref(value), value.cb):
                return round(value.WorkingSetSize / 1048576, 1), "working_set"
        else:
            import resource
            value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return round(value / (1048576 if sys.platform == "darwin" else 1024), 1), "peak_rss"
    except (OSError, ValueError, AttributeError, ImportError):
        pass
    return None, "unavailable"


class RuntimeHealth:
    def __init__(self, directory: Path):
        self.directory = Path(directory) / "state"
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.started = time.monotonic()
        self.beat_at = None
        self.phase = "restoring"
        self.stage = "恢复账户"
        self.details = {}
        self.metrics = {}
        self.last_dump = None

    def update(self, phase=None, stage=None, **details):
        with self.lock:
            if phase is not None:
                self.phase = phase
            if stage is not None:
                self.stage = stage
            self.details.update(details)

    def heartbeat(self, lag_ms=0):
        with self.lock:
            self.beat_at = time.monotonic()
            self.metrics["eventLoopLagMs"] = round(max(0, lag_ms), 1)

    def snapshot(self):
        now = time.monotonic()
        with self.lock:
            age = None if self.beat_at is None else max(0, now - self.beat_at)
            return dict(pid=os.getpid(), phase=self.phase, stage=self.stage,
                processUptimeSeconds=round(now - self.started, 1), heartbeatAgeSeconds=None if age is None else round(age, 1),
                responsive=age is not None and age < 5, stale=age is not None and age >= 5,
                accountsReady=self.phase not in {"restoring", "restore_failed"},
                **self.metrics, **self.details)

    def _write(self):
        state = self.snapshot()
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / "runtime-health.json.tmp"
        target = self.directory / "runtime-health.json"
        if temporary.is_symlink() or target.is_symlink():
            return
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temporary.replace(target)
        if state["stale"] and state["heartbeatAgeSeconds"] >= 15 and (
                self.last_dump is None or time.monotonic() - self.last_dump >= 300):
            # A bounded latest dump explains a blocked file write / account lock
            # without creating an ever-growing watchdog log.
            frames = sys._current_frames()
            traces = []
            for thread in threading.enumerate()[:24]:
                frame = frames.get(thread.ident)
                if frame is not None:
                    traces.append(thread.name + "\n" + "".join(traceback.format_stack(frame, limit=12)))
            path = self.directory / "last-stall.txt"
            if not path.is_symlink():
                body = "\n".join(traces).encode("utf-8")[:48_000].decode("utf-8", errors="ignore")
                path.write_text(body, encoding="utf-8")
            self.last_dump = time.monotonic()
            print(f"[运行诊断] 主循环心跳延迟 {state['heartbeatAgeSeconds']} 秒；堆栈已保存到 {path}", flush=True)

    def start(self):
        if self.thread is not None:
            return
        def watch():
            last_cpu, last_at = time.process_time(), time.monotonic()
            while not self.stop_event.is_set():
                at, cpu = time.monotonic(), time.process_time()
                memory, kind = memory_usage()
                with self.lock:
                    self.metrics.update(cpuPercent=round(max(0, cpu-last_cpu) / max(.001, at-last_at) * 100, 1),
                                        memoryMB=memory, memoryKind=kind)
                last_cpu, last_at = cpu, at
                try:
                    self._write()
                except OSError as exc:
                    with self.lock:
                        self.metrics["diagnosticWriteError"] = f"{type(exc).__name__}: {exc}"[:300]
                self.stop_event.wait(5)
        self.thread = threading.Thread(target=watch, daemon=True, name="runtime-watchdog")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
            if not self.thread.is_alive():
                try:
                    self._write()
                except OSError:
                    pass
