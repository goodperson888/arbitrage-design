"""Check/prepare a private runtime; never install into the user's system Python."""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_layout import copy_runtime_packages

ROOT = Path(__file__).resolve().parents[2]
DEPENDENCIES = ("httpx", "requests", "websockets", "python_socks", "pyarrow",
                "tzdata")


def _signature(path):
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def check(runtime: Path, *, fast=False) -> None:
    marker = runtime / 'startup-check-v1.json'
    requirements = ROOT / 'tools/windows/requirements.txt'
    model = hashlib.sha256(requirements.read_bytes()).hexdigest()
    if fast:
        try:
            state = json.loads(marker.read_text(encoding='utf-8'))
            if (state['version'] == 1 and state['requirements'] == model
                    and state['python'] == _signature(runtime / 'python.exe')
                    and state['node'] == _signature(runtime / 'node/node.exe')
                    and state['files'] and all(_signature(runtime / name) == sig
                                              for name, sig in state['files'].items())):
                print('运行环境已验证，复用检查结果')
                return
        except (OSError, ValueError, KeyError, TypeError):
            pass
    for name in DEPENDENCIES:
        importlib.import_module(name)
    from zoneinfo import ZoneInfo
    ZoneInfo("Asia/Shanghai")
    subprocess.run([str(runtime / "node/node.exe"), "--version"], check=True, stdout=subprocess.DEVNULL)
    files = {}
    for module in list(sys.modules.values()):
        file = getattr(module, '__file__', None)
        if file:
            path = Path(file)
            try:
                relative = path.relative_to(runtime)
            except ValueError:
                continue
            if path.is_file():
                files[relative.as_posix()] = _signature(path)
    try:
        temporary = marker.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(dict(version=1, requirements=model,
            python=_signature(runtime / 'python.exe'), node=_signature(runtime / 'node/node.exe'), files=files)),
            encoding='utf-8')
        temporary.replace(marker)
    except OSError:
        pass  # A read-only installation can still run after the full check.


def ensure_idle() -> None:
    spec = importlib.util.spec_from_file_location("arb_windows_manager", ROOT / "tools/windows/manager.py")
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)
    if manager.settings_path().exists():
        config = manager.load_settings()
        if any(manager.is_running(Path(config["data_root"]), name) for name in manager.SERVICES):
            raise RuntimeError("Stop all services before repairing the runtime. Existing data is preserved.")


def install(runtime: Path, downloads: Path) -> None:
    if runtime.resolve() != Path(sys.executable).resolve().parent:
        raise ValueError("Setup must use its own staged Python")
    wheels = downloads / "wheels"
    command = [sys.executable, "-m", "pip", "--isolated", "download", "--only-binary=:all:",
               "--dest", str(wheels), "-r", str(ROOT / "tools/windows/requirements.txt")]
    proxy = os.environ.get("ARB_SETUP_PROXY", "")
    if proxy:
        command += ["--proxy", proxy]
    subprocess.run(command, check=True)
    packages = downloads / "installed-packages"
    subprocess.run([sys.executable, "-m", "pip", "--isolated", "install", "--no-index", "--no-compile",
                    "--find-links", str(wheels), "--target", str(packages),
                    "-r", str(ROOT / "tools/windows/requirements.txt")], check=True)
    layout = copy_runtime_packages(packages, runtime / "Lib/site-packages")
    (runtime / "dependency-layout.json").write_text(json.dumps(layout, indent=2), encoding="utf-8")
    # New process so imports see the freshly installed packages.
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "check", str(runtime)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("check", "check-fast", "install", "idle"))
    parser.add_argument("runtime", type=Path)
    parser.add_argument("downloads", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        if args.action in {"check", "check-fast"}:
            check(args.runtime, fast=args.action == 'check-fast')
        elif args.action == "idle":
            ensure_idle()
        else:
            install(args.runtime, args.downloads)
    except Exception as exc:
        print(f"Runtime setup: {exc}", file=sys.stderr)
        raise SystemExit(1)
