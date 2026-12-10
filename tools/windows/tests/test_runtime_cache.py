"""Reuse successful dependency checks, invalidate on runtime or file changes."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('runtime_cache_test', ROOT / 'tools/windows/runtime_setup.py')
runtime_setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime_setup)


def test_fast_environment_check_skips_imports_until_file_changes(tmp_path, monkeypatch):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'node').mkdir()
    (runtime / 'python.exe').write_bytes(b'python')
    (runtime / 'node/node.exe').write_bytes(b'node')
    module_file = runtime / 'dependency.py'
    module_file.write_text('code')
    monkeypatch.setitem(sys.modules, 'fixture_runtime_module', SimpleNamespace(__file__=str(module_file)))
    imports, commands = [], []
    original_import = runtime_setup.importlib.import_module
    def import_dependency(name, package=None):
        if name in runtime_setup.DEPENDENCIES:
            imports.append(name)
            return None
        # Windows loads timezone resources through importlib too. Mock only
        # the explicit dependency probes, not the timezone package loader.
        return original_import(name, package)
    monkeypatch.setattr(runtime_setup.importlib, 'import_module', import_dependency)
    monkeypatch.setattr(runtime_setup.subprocess, 'run', lambda *args, **kwargs: commands.append(args))
    runtime_setup.check(runtime)
    assert imports == list(runtime_setup.DEPENDENCIES)
    imports.clear()
    commands.clear()
    runtime_setup.check(runtime, fast=True)
    assert imports == commands == []
    module_file.write_text('changed')
    runtime_setup.check(runtime, fast=True)
    assert imports == list(runtime_setup.DEPENDENCIES)
    imports.clear()
    runtime_setup.check(runtime, fast=True)
    assert not imports
    (runtime / 'startup-check-v1.json').write_text('broken')
    runtime_setup.check(runtime, fast=True)
    assert imports
