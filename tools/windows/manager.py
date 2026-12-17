"""Portable launcher. Owns only its workers; never kills by name or PID."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import time
from uuid import uuid4
import webbrowser
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
for project in ("arbitrage-research",):
    sys.path.insert(0, str(ROOT / project / "src"))

from arb_research.platform_io import exclusive_lock

COLLECTORS = ("paper", "cross", "cross15", "gate")
SERVICES = COLLECTORS
PORTS = {"paper": 8765}
STARTUP_TIMEOUTS = {"paper": 300}


def settings_path() -> Path:
    return Path(os.environ.get("ARB_SETTINGS_FILE") or
                Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local/share"))) /
                "ArbitrageDesign" / "launcher.json")


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with temporary.open("x", encoding="utf-8") as target:
        json.dump(value, target, ensure_ascii=False, indent=2)
        target.flush()
        os.fsync(target.fileno())
    os.replace(temporary, path)


def validate_settings(config: dict, *, create_data: bool = True) -> dict:
    config = dict(config)
    directory = Path(config["data_root"]).expanduser()
    if not directory.is_absolute() or directory == Path(directory.anchor):
        raise ValueError("数据目录必须是绝对路径，并且不能是磁盘根目录")
    # Don't let an upgrade replace the data together with the application.
    if directory.resolve().is_relative_to(ROOT):
        raise ValueError("数据必须保存在程序目录以外，例如 D:\\ArbData")
    for current in (directory, *directory.parents):
        if current.exists() and (current.is_symlink() or
                getattr(current.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("数据目录不能经过符号链接或 junction")
    if create_data:
        directory.mkdir(parents=True, exist_ok=True)
    config["data_root"] = str(directory.resolve())
    proxy = str(config.get("proxy", ""))
    config["proxy"] = parse_proxy(proxy)
    return config


def load_settings(*, create_data: bool = True) -> dict:
    path = settings_path()
    if not path.exists():
        raise ValueError("尚未配置，请双击 开启.cmd 完成首次设置。")
    return validate_settings(json.loads(path.read_text(encoding="utf-8-sig")), create_data=create_data)


def parse_proxy(value: str) -> str:
    value = value.strip()
    if value.lower() in {"", "0", "none", "direct"}:
        return ""
    if value.isascii() and value.isdigit():
        value = f"http://127.0.0.1:{value}"
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        raise ValueError("请输入代理端口（1–65535），或完整 http(s)/socks5 地址；0 表示直连")
    if parsed.port is None or not 1 <= parsed.port <= 65535 or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("代理需要有效端口（1–65535），且不能含路径、查询或片段")
    return value


def prompt_proxy(default: str = "http://127.0.0.1:7890") -> str:
    display = default.removeprefix("http://127.0.0.1:") or "0"
    while True:
        try:
            return parse_proxy(input(f"本机代理端口 [{display}]，0=不使用代理: ").strip() or default)
        except ValueError as exc:
            print(exc)


def configure() -> None:
    path = settings_path()
    current = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    default = current.get("data_root", str(path.parent / "data"))
    directory = input(f"数据目录 [{default}]: ").strip().strip('"') or default
    # The downloader already asked when preparing a missing portable runtime.
    setup_proxy = os.environ.get("ARB_SETUP_PROXY", "") if os.environ.get("ARB_SETUP_PROXY_SET") else None
    proxy = parse_proxy(setup_proxy) if setup_proxy is not None else prompt_proxy(current.get("proxy", "http://127.0.0.1:7890"))
    if path.exists():
        old = load_settings()
        if any(is_running(Path(old["data_root"]), name) for name in SERVICES):
            raise ValueError("请先停止全部服务，再修改数据目录或代理")
    config = validate_settings({"data_root": directory, "proxy": proxy})
    write_json(path, config)
    print(f"配置已保存：{path}\n数据：{config['data_root']}\n代理：{proxy or '直连'}")


def check_local_proxy(config: dict) -> dict:
    """Check the configured listener, not access to any particular exchange."""
    while config.get("proxy"):
        parsed = urlsplit(config["proxy"])
        if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            break
        try:
            with socket.create_connection((parsed.hostname, parsed.port), timeout=2):
                pass
            break
        except OSError:
            print(f"本机代理端口 {parsed.port} 未连接。请先开启代理软件，或填写正确端口。")
            if any(is_running(Path(config["data_root"]), name) for name in SERVICES):
                raise ValueError("已有服务使用当前配置；请先双击 停止.cmd，再修改代理")
            config = dict(config, proxy=prompt_proxy(config["proxy"]))
            write_json(settings_path(), config)
    return config


def control_dir(directory: Path) -> Path:
    target = directory / ".control"
    if target.exists() and (target.is_symlink() or getattr(target.lstat(), "st_file_attributes", 0) & 0x400):
        raise ValueError("控制目录不能是符号链接或 junction")
    target.mkdir(parents=True, exist_ok=True)
    return target


def is_running(directory: Path, name: str) -> bool:
    try:
        lock = exclusive_lock(control_dir(directory) / f"{name}.lock")
    except BlockingIOError:
        return True
    lock.close()
    return False


def service_state(directory: Path, name: str) -> dict:
    try:
        state = json.loads((control_dir(directory) / f"{name}.json").read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def service_port(directory: Path, name: str, state: dict | None = None) -> int | None:
    state = service_state(directory, name) if state is None else state
    boot = state.get("boot")
    if isinstance(boot, str) and len(boot) == 32 and all(c in "0123456789abcdef" for c in boot):
        ready = control_dir(directory) / f"{name}-{boot}.port"
        try:
            port = int(ready.read_text(encoding="ascii"))
            if 1 <= port <= 65535:
                return port
        except (OSError, ValueError):
            pass
    port = state.get("port")
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        return port
    return None


def service_url(directory: Path, name: str) -> str:
    if name not in PORTS:
        raise ValueError("该服务没有网页，请选择 paper")
    port = service_port(directory, name)
    if port is None:
        raise ValueError(f"{name} 尚未报告实际网页端口，请查看启动进度或日志")
    return f"http://127.0.0.1:{port}/"


def web_ready(url: str) -> bool:
    import urllib.request
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=2) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def request_service_stop(directory: Path, name: str, reason: str, *, expected_boot: str | None = None) -> None:
    state = service_state(directory, name)
    if expected_boot is not None and state.get('boot') != expected_boot:
        return
    boot = expected_boot or state.get('boot')
    paths = [] if expected_boot is not None else [control_dir(directory) / f'{name}.stop']
    if boot:
        paths.append(control_dir(directory) / f'{name}-{boot}.stop')
    for path in paths:
        if not path.exists():
            write_json(path, dict(reason=reason, requestedAt=datetime.now(timezone.utc).isoformat(), boot=boot))


def stop_reason(directory: Path, name: str, boot: str) -> str | None:
    path = control_dir(directory) / f"{name}-{boot}.stop"
    if not path.exists():
        path = control_dir(directory) / f"{name}.stop"
    if not path.exists():
        return None
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(request, dict) and request.get("boot") in (None, boot):
            return str(request.get("reason") or "收到停止请求")[:1000]
    except (OSError, ValueError):
        pass
    return "收到停止请求（旧版未记录原因）"


def service_stopping(directory: Path, name: str) -> bool:
    boot = service_state(directory, name).get('boot')
    return ((control_dir(directory) / f'{name}.stop').exists()
            or bool(boot and (control_dir(directory) / f'{name}-{boot}.stop').exists()))


@contextmanager
def windows_process_witness(pid: int, expected_birth: int | None = None):
    """Wait on a verified process handle, never a possibly reused PID."""
    if os.name != "nt":
        yield None, lambda: True
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, pid)  # SYNCHRONIZE + query, no terminate rights
    if not handle:
        yield None, lambda: True
        return
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            raise OSError("无法确认服务进程身份，请稍后重试停止")
        birth = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        if expected_birth is not None and birth != expected_birth:
            yield None, lambda: True
        else:
            yield birth, lambda: kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def worker_exit_witness(directory: Path, name: str):
    try:
        state = json.loads((control_dir(directory) / f"{name}.json").read_text(encoding="utf-8"))
        pid, birth = int(state["pid"]), int(state["processCreatedTicks"])
    except (OSError, ValueError, KeyError, TypeError):
        yield lambda: True
        return
    with windows_process_witness(pid, birth) as (_, exited):
        # A paired worker can finish and unlock one period while the other
        # continues. Wait for process exit when the last period is stopping.
        peer = state.get('pairedWith')
        if peer in ('cross', 'cross15') and service_state(directory, peer).get('boot') == state.get('boot'):
            yield lambda: exited() or (is_running(directory, peer) and not service_stopping(directory, peer))
        else:
            yield exited


def command_for(name: str, directory: Path, proxy: str, stop: Path) -> tuple[list[str], Path]:
    research = ROOT / "arbitrage-research"
    common = ["--stop-file", str(stop)]
    if name in {"paper", "cross", "cross15"}:
        script, subdir = {
            "paper": ("run_research_paper_monitor.py", "live_monitor"),
            "cross": ("run_cross_market_5m_validation.py", "cross_market_validation"),
            "cross15": ("run_cross_market_15m_validation.py", "cross_market_validation_15m"),
        }[name]
        command = [str(research / "scripts/monitor" / script), "--data-dir", str(directory / subdir), *common]
        if name == "paper":
            command += ["--data-root", str(directory), "--port", str(PORTS[name]),
                        "--audit-reports-dir", str(ROOT / "outputs/book_audit")]
        if proxy:
            command += ["--proxy", proxy]
        return command, research
    if name == "gate":
        node = ROOT / "runtime/node/node.exe"
        binary = str(node) if node.exists() else shutil.which("node")
        if not binary:
            raise ValueError("未找到 Node.js；请使用完整 Windows 便携包")
        command = [binary, str(research / "scripts/monitor/run_gate_direct_monitor.mjs"),
                "--data-dir", str(directory / "gate_monitor"),
                "--live-state", str(directory / "live_monitor/state/latest.json"),
                "--snapshot-seconds", "10", "--max-levels", "3", *common]
        if os.environ.get("ARB_GATE_WS_URL"):
            command += ["--websocket-url", os.environ["ARB_GATE_WS_URL"]]
        return command, research
    raise ValueError(f"未知服务：{name}")


@contextmanager
def manager_lock(directory: Path):
    try:
        handle = exclusive_lock(control_dir(directory) / "manager.lock")
    except BlockingIOError:
        raise ValueError("另一个启动/停止操作正在进行，请稍后重试") from None
    with handle:
        yield


def start_one(config: dict, name: str) -> bool:
    directory = Path(config["data_root"])
    if is_running(directory, name):
        if (service_stopping(directory, name)
                or (name in PORTS and (service_port(directory, name) is None
                                       or not web_ready(service_url(directory, name))))):
            raise RuntimeError(f"{name} 后台进程尚未就绪或正在停止；未重复启动。请查看 status 和最新日志")
        print(f"{name} 已运行，不重复启动")
        return False
    # Check prerequisites before starting a detached worker.
    command_for(name, directory, config.get("proxy", ""), control_dir(directory) / f"{name}.stop")
    paired = (name == 'cross' and config.get('_pair_cross') and not is_running(directory, 'cross15'))
    members = ('cross', 'cross15') if paired else (name,)
    stop = control_dir(directory) / f"{name}.stop"
    for member in members:
        (control_dir(directory) / f"{member}.stop").unlink(missing_ok=True)
    boot = uuid4().hex
    boot_stop = control_dir(directory) / f'{name}-{boot}.stop'
    ready = control_dir(directory) / f"{name}-{boot}.port"
    starting = control_dir(directory) / f"{name}-{boot}.starting"
    if config.get('_window_session'):
        from console_session import register_worker
        for member in members:
            register_worker(Path(config['_window_session']), member, boot)
    logs = directory / "launcher_logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"{name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{boot[:8]}.log"
    env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    env["ARB_WORKER_LOG"] = str(log)
    if name in PORTS:
        env["ARB_WEB_READY_FILE"] = str(ready)
        env["ARB_WEB_STARTING_FILE"] = str(starting)
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    with log.open("ab") as target:
        process = subprocess.Popen([sys.executable, "-X", "utf8", "-u", str(Path(__file__).resolve()),
                                    "worker", name, *(["--pair-cross"] if paired else []), "--boot", boot], cwd=str(ROOT), env=env,
                                   stdout=target, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                   creationflags=flags, start_new_session=os.name != "nt")
    timeout = STARTUP_TIMEOUTS.get(name, 25)
    started = time.monotonic()
    deadline = started + timeout
    next_progress = started
    progress_opened = False
    print(f"{name} 正在启动，最多等待{timeout}秒；恢复历史账本可能需要较长时间。日志：{log}", flush=True)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{name} 启动失败，查看日志：{log}")
        if stop.exists() or boot_stop.exists():
            raise RuntimeError(f"{name} 启动期间收到停止请求，正在等待后台收尾；日志：{log}")
        if is_running(directory, name):
            if name not in PORTS:
                time.sleep(0.5)
                if process.poll() is not None:
                    raise RuntimeError(f"{name} 初始化失败，查看日志：{log}")
                for member in members:
                    state_path = control_dir(directory) / f"{member}.json"
                    state = service_state(directory, member)
                    if (state.get("boot") != boot or state.get('status') == 'stopped'
                            or service_stopping(directory, member) or not is_running(directory, member)):
                        for sibling in members:
                            request_service_stop(directory, sibling, '启动未完成，停止本次采集', expected_boot=boot)
                        raise RuntimeError(f"{member} 启动标识变化或收到停止请求；日志：{log}")
                    if not paired:
                        write_json(state_path, dict(state, status="running",
                                                   readyAt=datetime.now(timezone.utc).isoformat()))
                break
            try:
                if not progress_opened and config.get('_open_startup') and starting.exists():
                    progress_port = int(starting.read_text(encoding='ascii'))
                    if 1 <= progress_port <= 65535:
                        webbrowser.open(f'http://127.0.0.1:{progress_port}/')
                        progress_opened = True
                port = int(ready.read_text(encoding="ascii"))
                if not 1 <= port <= 65535:
                    raise ValueError("服务返回的端口无效")
                if web_ready(f"http://127.0.0.1:{port}/"):
                    state_path = control_dir(directory) / f"{name}.json"
                    state = service_state(directory, name)
                    if state.get("boot") != boot:
                        raise RuntimeError("服务启动标识发生变化")
                    if process.poll() is not None or stop.exists() or boot_stop.exists():
                        raise RuntimeError(f"{name} 已退出或收到停止请求，未标记启动成功；日志：{log}")
                    write_json(state_path, dict(state, status="running", port=port,
                                               readyAt=datetime.now(timezone.utc).isoformat()))
                    break
            except (OSError, ValueError):
                pass
        current = time.monotonic()
        if current >= next_progress:
            print(f"{name} 已等待{int(current - started)}秒，正在恢复账户或等待网页响应；尚未判定启动完成。", flush=True)
            next_progress = current + 5
        time.sleep(0.1)
    else:
        reason = f"启动等候超过{timeout}秒，网页或进程未通过就绪检查"
        request_service_stop(directory, name, reason)
        if paired:
            request_service_stop(directory, 'cross15', reason, expected_boot=boot)
        with log.open("a", encoding="utf-8") as target:
            target.write(f"\n[启动器] {reason}；已请求正常停止，未修改账本。\n")
        raise RuntimeError(f"{name} {reason}，已请求正常停止；日志：{log}")
    print(f"{name} 已启动；日志：{log}")
    if name in PORTS:
        print(f"页面：{service_url(directory, name)}（默认端口被占用时自动换用空闲端口）")
    return progress_opened


def stop_one(directory: Path, name: str, timeout: float = 60, *, expected_boot: str | None = None) -> bool:
    with worker_exit_witness(directory, name) as exited:
        if not is_running(directory, name) and exited():
            print(f"{name} 已停止")
            return True
        request_service_stop(directory, name, "用户请求正常停止", expected_boot=expected_boot)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if expected_boot is not None and service_state(directory, name).get('boot') != expected_boot:
                return True
            if not is_running(directory, name) and exited():
                print(f"{name} 已正常停止，数据保留")
                return True
            time.sleep(0.2)
    print(f"{name} 仍在收尾；已请求停止，未强制终止。稍后再检查状态。")
    return False


def paired_worker(config: dict, boot: str) -> int:
    """One public feed process with two separately releasable writer locks."""
    import asyncio
    directory = Path(config['data_root'])
    control = control_dir(directory)
    names = ('cross', 'cross15')
    stops = {name: control / f'{name}-{boot}.stop' for name in names}
    states = {}
    with ExitStack() as stack:
        locks = {name: stack.enter_context(exclusive_lock(control / f'{name}.lock')) for name in names}

        def finished(name, error):
            state = states.pop(name)
            reason = str(error) if error else stop_reason(directory, name, boot) or '程序正常返回'
            state.update(status='stopped', stoppedAt=datetime.now(timezone.utc).isoformat(),
                         exitCode=int(error is not None), stopReason=reason)
            write_json(control / f'{name}.json', state)
            locks[name].close()
            print(f'[启动器] {name} 已停止，{reason}', flush=True)

        failure = None
        try:
            with windows_process_witness(os.getpid()) as (birth, _):
                for name, peer in (names, names[::-1]):
                    state = dict(service=name, pid=os.getpid(), boot=boot, pairedWith=peer,
                                 startedAt=datetime.now(timezone.utc).isoformat(), status='running',
                                 logFile=os.environ.get('ARB_WORKER_LOG', ''))
                    if birth is not None:
                        state['processCreatedTicks'] = birth
                    states[name] = state
                    write_json(control / f'{name}.json', state)
            sys.path.insert(0, str(ROOT / 'arbitrage-research/scripts/monitor'))
            from run_cross_market_5m_validation import run_pair
            print('[启动器] 5分钟和15分钟验证共用外部行情，分别保存数据。', flush=True)
            asyncio.run(run_pair(directory, config.get('proxy'), stops, finished))
        except BaseException as exc:
            failure = exc
            raise
        finally:
            for name in list(states):
                finished(name, failure)
    return 0


def worker(config: dict, name: str, boot: str) -> int:
    directory = Path(config["data_root"])
    control = control_dir(directory)
    ready = control / f"{name}-{boot}.port"
    if name in PORTS:
        os.environ["ARB_WEB_READY_FILE"] = str(ready)
    command, cwd = command_for(name, directory, config.get("proxy", ""), control / f"{name}-{boot}.stop")
    with exclusive_lock(control / f"{name}.lock"):
        state = {"service": name, "pid": os.getpid(), "boot": boot,
                 "startedAt": datetime.now(timezone.utc).isoformat(), "status": "starting",
                 "logFile": os.environ.get("ARB_WORKER_LOG", "")}
        with windows_process_witness(os.getpid()) as (birth, _):
            if birth is not None:
                state["processCreatedTicks"] = birth
        write_json(control / f"{name}.json", state)
        previous = Path.cwd()
        exit_code, exit_reason = 0, "程序正常返回"
        try:
            os.chdir(cwd)
            if name == "gate":
                exit_code = subprocess.call(command)
                exit_reason = f"采集子进程返回 {exit_code}"
                return exit_code
            sys.argv = command
            if command[0] == "-m":
                sys.argv = [command[1], *command[2:]]
                runpy.run_module(command[1], run_name="__main__")
            else:
                runpy.run_path(command[0], run_name="__main__")
            return 0
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
            exit_reason = f"程序返回 {exit_code}"
            raise
        except BaseException as exc:
            exit_code = 130 if isinstance(exc, KeyboardInterrupt) else 1
            exit_reason = f"{type(exc).__name__}: {exc}"[:1000]
            raise
        finally:
            os.chdir(previous)
            if name in PORTS:
                try:
                    state["port"] = int(ready.read_text(encoding="ascii"))
                except (OSError, ValueError):
                    pass
            requested = stop_reason(directory, name, boot)
            state.update(status="stopped", stoppedAt=datetime.now(timezone.utc).isoformat(),
                         exitCode=exit_code, stopReason=exit_reason if exit_code else requested or exit_reason)
            print(f"[启动器] {name} 已停止；退出码={exit_code}；原因：{state['stopReason']}", flush=True)
            write_json(control / f"{name}.json", state)
            if name in PORTS:
                ready.unlink(missing_ok=True)
                (control / f'{name}-{boot}.starting').unlink(missing_ok=True)


def status(config: dict) -> None:
    directory = Path(config["data_root"])
    print(f"数据目录：{directory}\n代理：{config.get('proxy') or '直连'}")
    for name in SERVICES:
        running = is_running(directory, name)
        state = service_state(directory, name)
        label, url = "已停止", ""
        if running:
            if service_stopping(directory, name):
                label = "正在停止（等待后台收尾）"
            elif name not in PORTS:
                label = "后台运行中（联网状态另查行情快照）"
            elif service_port(directory, name, state) is None:
                label = "启动中（尚未报告实际端口）"
            else:
                url = " " + service_url(directory, name)
                label = "网页可访问" if web_ready(url.strip()) else "后台存在，但网页未响应"
        print(f"{name:8} {label}{url}")
        if not running and state.get("stopReason"):
            print(f"  最近停止原因：{state['stopReason']}")
    for name, folder in (("paper", "live_monitor"), ("cross", "cross_market_validation"), ("cross15", "cross_market_validation_15m")):
        path = directory / folder / "state/latest.json"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                service = data.get("service", {})
                print(f"  {name} 上次行情快照={service.get('status', '?')} 保存距今={max(0, time.time()-path.stat().st_mtime):.1f}秒")
            except (OSError, ValueError):
                print(f"  {name} 状态文件更新中，稍后重试")


def doctor(config: dict) -> None:
    import importlib
    for name in ("httpx", "requests", "websockets", "python_socks", "pyarrow", "tzdata"):
        importlib.import_module(name)
        print(f"依赖正常：{name}")
    from zoneinfo import ZoneInfo
    ZoneInfo("Asia/Shanghai")
    for name in SERVICES:
        command_for(name, Path(config["data_root"]), config.get("proxy", ""), Path(config["data_root"]) / ".control" / f"{name}.stop")
    print(f"检查完成；数据目录：{config['data_root']}。联网状态请启动后在页面查看。")


def main() -> int:
    parser = argparse.ArgumentParser(description="Arbitrage Design Windows 便携版管理器")
    parser.add_argument("action", choices=("launch", "configure", "start", "stop", "status", "doctor", "open", "worker", "audit-data", "watch-window"))
    parser.add_argument("service", nargs="?", choices=SERVICES + ("all",), default="all")
    parser.add_argument("--boot", default="")
    parser.add_argument("--pair-cross", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--session", type=Path)
    parser.add_argument('--window', action='store_true', help='Keep this console as owner of newly started workers')
    parser.add_argument("--output-dir", type=Path, help="New directory for an offline paper audit report")
    parser.add_argument("--start", help="First audit date (Asia/Shanghai, YYYY-MM-DD)")
    parser.add_argument("--end", help="Last audit date (Asia/Shanghai, YYYY-MM-DD)")
    args = parser.parse_args()
    window = None
    try:
        if args.action == "configure":
            configure()
            return 0
        if args.action == "stop" and not settings_path().exists():
            print("尚未配置启动，无需停止。")
            return 0
        if args.action == "launch" and not settings_path().exists():
            configure()
        config = load_settings(create_data=False) if args.action == "audit-data" else load_settings()
        if args.action == 'watch-window':
            from console_session import watch_window
            watch_window(args.session, Path(config['data_root']), process_witness=windows_process_witness,
                         service_state=service_state, request_stop=request_service_stop, is_running=is_running)
            return 0
        if args.action == "audit-data":
            from arb_research.live.book_audit import main as audit_main
            data_root = Path(config["data_root"])
            output = args.output_dir or ROOT / "outputs" / "book_audit" / (
                "book-audit-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6])
            audit_args = ["--data-dir", str(data_root / "live_monitor"), "--output-dir", str(output)]
            if args.start:
                audit_args += ["--start", args.start]
            if args.end:
                audit_args += ["--end", args.end]
            audit_main(audit_args)
            return 0
        launching = args.action == "launch"
        if launching:
            config = check_local_proxy(config)
            # PowerShell already validated the runtime. Avoid loading all
            # native libraries twice before any worker starts.
            config['_open_startup'] = True
            if os.name == 'nt' and args.window and os.environ.get('ARB_NO_PAUSE') != '1':
                from console_session import ConsoleSession
                with windows_process_witness(os.getpid()) as (birth, _):
                    window = ConsoleSession(Path(config['data_root']), Path(__file__).resolve(), owner_birth=birth)
                config['_window_session'] = str(window.path)
            args.action = "start"
        if args.action == "worker":
            if args.service == 'cross' and args.pair_cross:
                return paired_worker(config, args.boot)
            return worker(config, args.service, args.boot)
        if args.action == "status":
            status(config)
        elif args.action == "doctor":
            doctor(config)
        elif args.action == "open":
            directory = Path(config["data_root"])
            name = "paper" if args.service == "all" else args.service
            if not is_running(directory, name) or service_stopping(directory, name):
                raise ValueError(f"{name} 已停止或正在停止，请先正常启动")
            url = service_url(directory, name)
            if not web_ready(url):
                raise ValueError(f"{name} 网页尚未响应，请查看启动进度和日志：{url}")
            webbrowser.open(url)
        else:
            directory = Path(config["data_root"])
            names = (COLLECTORS if args.action == "start" else SERVICES) if args.service == "all" else (args.service,)
            if args.action == "start":
                with manager_lock(directory):
                    config['_pair_cross'] = args.service == 'all'
                    if launching and args.service == 'paper':
                        other = [name for name in COLLECTORS if name != 'paper' and is_running(directory, name)]
                        if other:
                            print(f"提示：{', '.join(other)} 仍在采集并消耗流量。本次不会关闭已有任务。"
                                  '如需切换为仅纸上模式，先运行停止.cmd，再运行仅开启纸上策略.cmd。', flush=True)
                        else:
                            print('仅开启纸上策略，跨市场验证与 Gate 监控不会启动。', flush=True)
                    cancelled = control_dir(directory) / "startup.cancel"
                    cancelled.unlink(missing_ok=True)
                    for name in names:
                        if cancelled.exists():
                            raise RuntimeError("启动已收到停止请求，未继续启动后续服务")
                        progress_opened = start_one(config, name)
                        if cancelled.exists():
                            raise RuntimeError("启动已收到停止请求，未继续启动后续服务")
                        if launching and name == "paper" and not progress_opened:
                            webbrowser.open(service_url(directory, "paper"))
            else:
                # Stops must remain available while startup holds its lock.
                # Request every stop first so shutdown runs concurrently.
                write_json(control_dir(directory) / "startup.cancel",
                           dict(requestedAt=datetime.now(timezone.utc).isoformat()))
                for name in names:
                    request_service_stop(directory, name, "用户请求正常停止服务")
                results = [stop_one(directory, name) for name in names]
                if not all(results):
                    return 1
            if launching:
                status(config)
                if window is not None:
                    input('服务运行中：保留此窗口。按回车停止，或关闭此窗口自动停止。\n')
        return 0
    except (OSError, ValueError, RuntimeError, EOFError, KeyError, KeyboardInterrupt) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    finally:
        if window is not None:
            window.finish(Path(config['data_root']), service_state, request_service_stop, stop_one)


if __name__ == "__main__":
    raise SystemExit(main())
