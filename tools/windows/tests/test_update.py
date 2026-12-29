"""Synthetic portable installs only. No account, production services or downloads."""
from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build
import update


def write(path, obj):
    path.write_text(json.dumps(obj), encoding='utf-8')


def make_app(root, commit, *, old=False):
    (root/'runtime').mkdir(parents=True)
    (root/'runtime/python.exe').write_bytes(b'python')
    files = [*update.BUTTONS, '使用说明.md', 'tools/windows/manager.py',
             'arbitrage-research/src/pkg/'+('obsolete.py' if old else 'current.py')]
    for name in files:
        target = root/name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'old' if old else b'new')
    write(root/update.META[0], dict(schemaVersion=1, files=files, keptFiles=len(files)))
    write(root/update.META[2], dict(versions=[], wheels=[]))
    info = dict(platform='windows-x64', commit=commit, python='3.12.10', node='24.22.3',
                pythonSha256='python', nodeSha256='node')
    write(root/update.META[1], info)
    return info


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    root = base/'客户 中文'
    old = make_app(root, next(iter(update.LEGACY)), old=True)
    app = base/'new'/'ArbitrageDesign'
    info = make_app(app, 'c'*40)
    full = build.write_packages(app, info, 58)
    patch = full.with_name('ArbitrageDesign-Update-x64.zip')
    with zipfile.ZipFile(patch) as z:
        z.extractall(base)
    archive = base/'ArbitrageDesign-Update'/'program.zip'
    expected = update.digest(archive)
    calls = []
    manager = SimpleNamespace(exclusive_lock=lambda path:nullcontext(),
                              settings_path=lambda:base/'no-settings')
    monkeypatch.setattr(update, 'load_manager', lambda stage: manager)
    monkeypatch.setattr(update, 'probe', lambda root, program: calls.append('installed' if root==program else 'stage'))
    monkeypatch.setattr('builtins.input', lambda _: 'Y')
    return SimpleNamespace(base=base, root=root, old=old, app=app, full=full, patch=patch,
                           archive=archive, calls=calls, manager=manager,
                           run=lambda: update.update(root, archive, expected))


def test_two_releases_same_payload_and_bound_checksums(bundle):
    b = bundle
    assert (b.full.parent/'SHA256SUMS.txt').read_text().splitlines() == [
        update.digest(p)+'  '+p.name for p in (b.full,b.patch)]
    with zipfile.ZipFile(b.full) as full, zipfile.ZipFile(b.archive) as z:
        expected = {name.split('/',1)[1] for name in full.namelist() if '/runtime/' not in name}
        assert set(z.namelist()) == expected
        assert all(z.read(n)==full.read('ArbitrageDesign/'+n) for n in expected)
    folder = b.archive.parent
    script = (folder/'update.ps1').read_text(encoding='utf-8-sig')
    assert all(update.digest(f) in script for f in (b.archive,folder/'update.py',b.root/'runtime/python.exe'))
    assert 'Get-FileHash' not in script and 'ComputeHash($stream)' in script
    assert all(f'(Read-Sha256 ${name}) -ne' in script for name in ('python', 'script'))
    assert (folder/'update.ps1').read_bytes().startswith(b'\xef\xbb\xbf')
    assert b'\r\n' in (folder/'一键更新.cmd').read_bytes()


@pytest.mark.parametrize('commit', update.LEGACY)
def test_skip_releases_without_leftovers_and_repeat_is_noop(bundle, commit):
    b=bundle
    write(b.root/update.META[1], dict(b.old,commit=commit))
    (b.root/'保留.txt').write_bytes(b'user')
    directory=b.root/'outputs'
    directory.mkdir()
    (directory/'report.json').write_bytes(b'report')
    cache=b.root/'arbitrage-research/src/pkg/__pycache__'
    cache.mkdir()
    (cache/'old.pyc').write_bytes(b'old')
    before=update.image(b.root)
    python=b.root/'runtime/python.exe'
    stamp=python.stat().st_mtime_ns
    b.run()
    assert update.image(b.root)==update.image(b.app)
    assert update.image(next(b.root.glob('.arb-backup-*/previous')))==before
    assert not cache.exists() and not (b.root/'arbitrage-research/src/pkg/obsolete.py').exists()
    assert (b.root/'保留.txt').read_bytes()==b'user' and (directory/'report.json').read_bytes()==b'report'
    assert python.stat().st_mtime_ns==stamp
    b.run()
    assert b.calls==['stage','installed'] and len(list(b.root.glob('.arb-backup-*')))==1


@pytest.mark.parametrize('problem', ['python','lock','unknown','downgrade','sameNumber','runtime','extra','missing','data','corrupt'])
def test_refuses_before_service_stop(bundle, problem, monkeypatch):
    b=bundle
    def no_stop(*args):
        pytest.fail('must not stop services')
    monkeypatch.setattr(update,'idle',no_stop)
    if problem=='python': (b.root/'runtime/python.exe').write_bytes(b'other')
    if problem=='lock': write(b.root/update.META[2],{})
    if problem=='unknown': write(b.root/update.META[1],dict(b.old,commit='f'*40))
    if problem in ('runtime','data','downgrade','sameNumber'):
        info=update.read(b.app,update.META[1])
        info.update(commit='d'*40,releaseNumber={'downgrade':60,'sameNumber':58}.get(problem,51))
        if problem in ('runtime','data'): info[problem+'Profile']='incompatible'
        write(b.root/update.META[1],info)
    if problem=='extra': (b.root/'tools/windows/notes.txt').write_bytes(b'preserve')
    if problem=='missing': (b.root/update.BUTTONS[1]).unlink()
    if problem=='corrupt': b.archive.write_bytes(b'unreadable')
    with pytest.raises((ValueError,FileNotFoundError)):
        b.run()
    assert not b.calls and not list(b.root.glob('.arb-*'))
    assert (b.root/'tools/windows/manager.py').read_bytes()==b'old'


def test_cancel_and_probe_failure_never_request_stop(bundle,monkeypatch):
    b=bundle
    monkeypatch.setattr(update,'idle',lambda *a:pytest.fail('must not stop services'))
    monkeypatch.setattr('builtins.input',lambda _:'n')
    b.run()
    assert b.calls==['stage']
    monkeypatch.setattr(update,'probe',lambda *a: (_ for _ in ()).throw(RuntimeError('probe')))
    with pytest.raises(RuntimeError,match='probe'): b.run()
    assert not list(b.root.glob('.arb-*'))


@pytest.mark.parametrize('after', [1,len(update.UNITS),len(update.UNITS)+2,2*len(update.UNITS),None])
def test_rolls_back_rename_error_or_post_install_probe(bundle,monkeypatch,after):
    b=bundle
    saved=update.image(b.root)
    original=update.move
    count=0
    def fail(src,dst,name):
        nonlocal count
        count+=1
        if count==after: raise OSError('blocked')
        original(src,dst,name)
    def probe(root,program):
        if root==program: raise OSError('blocked')
    monkeypatch.setattr(update,'move',fail)
    monkeypatch.setattr(update,'probe',probe)
    with pytest.raises(OSError,match='blocked'): b.run()
    assert update.image(b.root)==saved and not (b.root/update.ACTIVE).exists()


def test_abrupt_exit_retry_only_recovers_then_can_upgrade(bundle):
    b=bundle
    before=update.image(b.root)
    update.begin(b.root,b.base,before)
    previous=b.root/update.ACTIVE/'previous'
    for unit in update.UNITS: update.move(b.root,previous,unit)
    for unit in update.TREES: update.move(b.app,b.root,unit)
    b.run()
    assert update.image(b.root)==before and not b.calls
    b.run()
    assert update.read(b.root,update.META[1])['releaseNumber']==58


@pytest.mark.parametrize('name',['../bad','runtime/python.exe','tools/windows/../bad','tools/windows/test:stream',
                                 'tools/windows/CON.txt','tools/windows/x.','tools/windows/X/../../bad','/bin/x'])
def test_bad_payload_path(name):
    with pytest.raises(ValueError): update.check_name(name)


def test_refuse_link_in_program_tree(bundle):
    b=bundle
    try: (b.root/'tools/windows/link').symlink_to(b.app, target_is_directory=True)
    except OSError: pytest.skip('no symlink privileges')
    with pytest.raises(ValueError,match='链接'): b.run()


@pytest.mark.parametrize('mode',['stop','timeout','foreign'])
def test_service_lock_and_boot_ownership(bundle,monkeypatch,mode):
    b=bundle
    data=b.base/'data'; data.mkdir()
    ledger=data/'ledger'; ledger.write_bytes(b'original')
    settings=b.base/'launcher.json'; settings.write_text('{}')
    service=b.manager
    service.settings_path=lambda:settings
    service.load_settings=lambda create_data: {'data_root':str(data)}
    service.SERVICES=('paper','gate')
    service.manager_lock=lambda path:nullcontext()
    service.control_dir=lambda path:path
    service.service_state=lambda *args:dict(boot='a'*32)
    service.is_running=lambda path,name:name=='paper'
    service.request_service_stop=lambda path,name,reason,expected_boot:b.calls.append((name,expected_boot))
    service.stop_one=lambda *args,**kwargs:mode!='timeout'
    monkeypatch.setattr(update,'worker_owned',lambda *args:mode!='foreign')
    before=update.image(b.root)
    if mode=='stop':
        b.run()
        assert b.calls==['stage',('paper','a'*32),'installed']
    else:
        with pytest.raises(ValueError): b.run()
        assert update.image(b.root)==before
        if mode=='foreign': assert b.calls==['stage']
    assert ledger.read_bytes()==b'original' and settings.read_text()=='{}'


def test_interrupted_recovery_refuses_damaged_backup(bundle):
    b = bundle
    update.begin(b.root, b.base, update.image(b.root))
    previous = b.root/update.ACTIVE/'previous'
    update.move(b.root, previous, update.BUTTONS[0])
    (previous/update.BUTTONS[0]).write_bytes(b'damaged')
    with pytest.raises(ValueError, match='备份不完整'):
        b.run()
    assert (b.root/update.ACTIVE).is_dir() and not (b.root/update.BUTTONS[0]).exists()


def test_profile_ignores_startup_cache_not_required_runtime_code(bundle):
    b = bundle
    runtime = b.root/'runtime'
    (runtime/'startup-check-v1.json').write_bytes(b'old')
    (runtime/'dependency-layout.json').write_bytes(b'old')
    cache = runtime/'__pycache__'
    cache.mkdir()
    (cache/'module.pyc').write_bytes(b'old')
    assert update.compatible(b.root, b.app) == (43, 58)
    (runtime/'module.py').write_bytes(b'unknown')
    with pytest.raises(ValueError, match='环境文件'):
        update.compatible(b.root, b.app)
