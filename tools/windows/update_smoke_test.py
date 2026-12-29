"""Exercise the two public ZIPs, the real CMD/PowerShell entry and an offline worker."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile

import update

# A lock holder with the same boot + process identity as a paper worker, no feeds.
WORKER = '''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'tools/windows'))
import manager
control = manager.control_dir(Path(manager.load_settings()['data_root']))
boot = 'a' * 32
with manager.exclusive_lock(control / 'paper.lock'):
    with manager.windows_process_witness(os.getpid()) as (birth, _):
        manager.write_json(control/'paper.json', dict(pid=os.getpid(), processCreatedTicks=birth, boot=boot))
    print('ready', flush=True)
    until = time.monotonic() + 120
    while not (control/f'paper-{boot}.stop').exists():
        if time.monotonic() > until: sys.exit(1)
        time.sleep(0.1)
'''


def smoke(directory):
    full = directory / 'ArbitrageDesign-Windows-x64.zip'
    small = directory / 'ArbitrageDesign-Update-x64.zip'
    assert (directory/'SHA256SUMS.txt').read_text(encoding='ascii').splitlines() == [
        f'{update.digest(p)}  {p.name}' for p in (full, small)]
    assert small.stat().st_size < full.stat().st_size / 10
    with tempfile.TemporaryDirectory(prefix='Arb Update 中文 ') as tmp:
        base = Path(tmp)
        for path in (full, small):
            with zipfile.ZipFile(path) as z:
                assert z.testzip() is None
                z.extractall(base)
        root = base / 'ArbitrageDesign'
        patch = base / 'ArbitrageDesign-Update'
        expected = update.image(root)
        python = root / 'runtime/python.exe'
        original = python.stat().st_mtime_ns
        data = base / '外部数据'
        data.mkdir()
        settings = base / 'launcher.json'
        settings.write_text(json.dumps({'data_root':str(data), 'proxy':''}), encoding='utf-8')
        config = settings.read_bytes()
        ledger = data / 'mock.ndjson'
        ledger.write_bytes(b'preserve')
        env = dict(os.environ, ARB_NO_PAUSE='1', ARB_SETTINGS_FILE=str(settings))

        def button():
            subprocess.run(f'"{patch / "一键更新.cmd"}" "{root}"', shell=True, cwd=patch,
                           env=env, input=b'Y\r\n', check=True, timeout=160)

        # A previous image lacking new files and still carrying a retired module.
        info = update.read(root, 'build-info.json')
        assert info['releaseNumber'] > 50
        # Captured independently from the shipped 45, 48 and 50 full ZIPs.
        # Do not publish a supposedly compatible R1 built with drifting wheels.
        if info['runtimeProfile'] == 'R1':
            lock = json.dumps(update.read(root, 'dependency-lock.json'), sort_keys=True).encode()
            assert hashlib.sha256(lock).hexdigest() == (
                '9bf9a07769b051123edaae38113c471f904442dc471da3c6a18388bb4c1cae49'), 'R1 lock drift'
            assert info['runtimeDigest'] == (
                '104bace35dbfdc559960464cef91f2da5abfb2544eb1c47cad3fa96edaf6f441'), 'R1 runtime drift'
        for key in ('application', 'releaseNumber', 'runtimeProfile', 'dataProfile', 'updateProtocol', 'runtimeDigest'):
            info.pop(key)
        info['commit'] = next(k for k, number in update.LEGACY.items() if number == 45)
        (root/'build-info.json').write_text(json.dumps(info), encoding='utf-8')
        manifest = update.read(root, 'application-manifest.json')
        retired = 'arbitrage-research/src/arb_research/live/retired.py'
        html = 'arbitrage-research/src/arb_research/live/static/index.html'
        (root/html).rename(root/retired)
        manifest['files'].remove(html)
        manifest['files'].append(retired)
        (root/'application-manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        with subprocess.Popen([str(python), '-B', '-c', WORKER], env=env, cwd=root,
                              stdout=subprocess.PIPE) as worker:
            try:
                assert worker.stdout.readline().strip() == b'ready'
                button()
                assert worker.wait(timeout=10) == 0
            finally:
                if worker.poll() is None:
                    worker.terminate()  # Only our synthetic fixture, never an app service.
        assert update.image(root) == expected and not (root/retired).exists()
        assert len(list(root.glob('.arb-backup-*/previous/'+retired))) == 1
        button()  # Same image is a no-op, not another stop or backup.
        assert len(list(root.glob('.arb-backup-*'))) == 1
        assert python.stat().st_mtime_ns == original
        assert settings.read_bytes() == config and ledger.read_bytes() == b'preserve'
        print('WINDOWS OFFLINE UPDATE PASSED: worker drained, full image restored, data/runtime retained')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    smoke(parser.parse_args().directory.resolve())
