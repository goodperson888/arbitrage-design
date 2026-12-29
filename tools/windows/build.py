"""Build an offline Windows x64 ZIP using official, checksum-pinned runtimes."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_layout import copy_runtime_packages
from distribution import copy_application
import update

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_SPEC = json.loads((ROOT / "tools/windows/runtime-spec.json").read_text(encoding="utf-8"))
PYTHON_URL, PYTHON_SHA256 = (RUNTIME_SPEC["python"][key] for key in ("url", "sha256"))
NODE_URL, NODE_SHA256 = (RUNTIME_SPEC["node"][key] for key in ("url", "sha256"))


def download(url: str, target: Path, expected: str) -> None:
    with urllib.request.urlopen(url, timeout=90) as response, target.open("xb") as output:
        shutil.copyfileobj(response, output)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    if digest != expected:
        raise ValueError(f"Runtime checksum mismatch: {target.name}")


def extract(archive: Path, target: Path) -> None:
    with zipfile.ZipFile(archive) as source:
        for info in source.infolist():
            relative = PurePosixPath(info.filename)
            if relative.is_absolute() or ".." in relative.parts or "\\" in info.filename or ":" in info.filename:
                raise ValueError("Unsafe archive entry")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Archive must not contain symbolic links")
        source.extractall(target)


def write_packages(app: Path, info: dict, number: int) -> Path:
    """Produce both downloads from the same finalized application tree."""
    destination = app.parent
    tools = ROOT / 'tools/windows'
    info = dict(info, application=update.APP_ID, updateProtocol=update.PROTOCOL,
                releaseNumber=number, runtimeProfile=update.RUNTIME, dataProfile=update.DATA,
                runtimeDigest=update.runtime_digest(app/'runtime'))
    (app / 'build-info.json').write_text(json.dumps(info, indent=2), encoding='utf-8')
    # Batch files must work from Explorer and from paths with spaces/non-ASCII.
    for path in app.rglob('*.cmd'):
        value = path.read_text(encoding='utf-8').replace('\n', '\r\n')
        path.write_bytes(value.encode('utf-8'))
    names = sorted(update.image(app))
    archive = destination / 'ArbitrageDesign-Windows-x64.zip'
    small = destination / 'ArbitrageDesign-Update-x64.zip'
    with zipfile.ZipFile(archive, 'x', zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for path in sorted(app.rglob('*')):
            if path.is_file():
                output.write(path, path.relative_to(destination))
    with tempfile.TemporaryDirectory() as tmp:
        program = Path(tmp) / 'program.zip'
        with zipfile.ZipFile(program, 'x', zipfile.ZIP_DEFLATED, compresslevel=6) as payload:
            for name in names:
                payload.write(app/name, name)
        script = (tools/'update.ps1').read_text(encoding='utf-8-sig')
        for token, path in (('@UPDATER@', tools/'update.py'), ('@PROGRAM@', program),
                            ('@PYTHON@', app/'runtime/python.exe')):
            if script.count(token) != 1:
                raise RuntimeError(f'Missing unique checksum placeholder: {token}')
            script = script.replace(token, update.digest(path))
        prefix = 'ArbitrageDesign-Update/'
        with zipfile.ZipFile(small, 'x', zipfile.ZIP_DEFLATED) as out:
            cmd = (tools/'update.cmd').read_text(encoding='utf-8').replace('\n', '\r\n')
            out.writestr(prefix+'一键更新.cmd', cmd.encode('utf-8'))
            out.writestr(prefix+'update.ps1', script.encode('utf-8-sig'))
            out.write(tools/'update.py', prefix+'update.py')
            out.write(program, prefix+'program.zip', compress_type=zipfile.ZIP_STORED)
    with (destination / 'SHA256SUMS.txt').open('x', encoding='ascii', newline='\n') as checks:
        for path in (archive, small):
            checks.write(f'{update.digest(path)}  {path.name}\n')
            print(f'Built {path.name} ({path.stat().st_size / 1048576:.2f} MiB); commit {info["commit"]}')
    return archive


def build(destination: Path) -> Path:
    if sys.platform != "win32":
        raise RuntimeError("Build on Windows x64; use the GitHub Windows package workflow")
    if destination.exists():
        raise ValueError("Use a new output directory; the builder never removes existing files")
    destination.mkdir(parents=True)
    app = destination / "ArbitrageDesign"
    app.mkdir()
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    manifest = copy_application(ROOT, app, files)
    (app / "application-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime = app / "runtime"
    runtime.mkdir()
    with tempfile.TemporaryDirectory(prefix="arb-build-") as scratch:
        scratch = Path(scratch)
        python_zip, node_zip = scratch / "python.zip", scratch / "node.zip"
        download(PYTHON_URL, python_zip, PYTHON_SHA256)
        extract(python_zip, runtime)
        download(NODE_URL, node_zip, NODE_SHA256)
        with zipfile.ZipFile(node_zip) as source:
            for name in ("node.exe", "LICENSE"):
                target = runtime / "node" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read(f"node-v24.22.3-win-x64/{name}"))
        wheels = scratch / "wheels"
        subprocess.run([sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                        "--dest", str(wheels), "-r", str(ROOT / "tools/windows/requirements.txt")], check=True)
        packages = scratch / "installed-packages"
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-index", "--no-compile",
                        "--find-links", str(wheels), "--target", str(packages),
                        "-r", str(ROOT / "tools/windows/requirements.txt")], check=True)
        lock = {"wheels": [{"file": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                           for p in sorted(wheels.glob("*.whl"))]}
        lock["versions"] = json.loads(subprocess.check_output(
            [sys.executable, "-m", "pip", "list", "--path", str(packages), "--format=json"]))
        layout = copy_runtime_packages(packages, runtime / "Lib/site-packages")
    (runtime / "python312._pth").write_text(
        "python312.zip\n.\nLib/site-packages\n../arbitrage-research/src\nimport site\n", encoding="utf-8")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    (app / "dependency-lock.json").write_text(json.dumps(lock, indent=2), encoding="utf-8")
    (runtime / "dependency-layout.json").write_text(json.dumps(layout, indent=2), encoding="utf-8")
    info = {"commit": commit, "python": "3.12.10", "node": "24.22.3",
            "pythonSha256": PYTHON_SHA256, "nodeSha256": NODE_SHA256, "platform": "windows-x64"}
    return write_packages(app, info, int(os.environ.get('GITHUB_RUN_NUMBER', '0')))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output.resolve())
