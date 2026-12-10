"""Window ownership must not stop prior services or a later process generation."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('test_console_session_module', ROOT / 'tools/windows/console_session.py')
session = importlib.util.module_from_spec(spec)
spec.loader.exec_module(session)


def test_close_requests_only_matching_boots_and_never_terminates(tmp_path):
    calls = []
    states = dict(paper=dict(boot='ours', status='running'), cross=dict(boot='new', status='running'),
                  cross15=dict(boot='same', status='stopped'), gate=dict(boot='old', status='running'))
    owned = session.request_owned_stops(dict(workers=dict(paper='ours', cross='old', cross15='same')),
        tmp_path, lambda _, name: states[name], lambda *args, **kwargs: calls.append(args))
    assert owned == ['paper']
    assert [call[1] for call in calls] == ['paper']
    assert '自动保存' in calls[0][2]


def test_guardian_detects_closed_owner_during_partial_startup(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1.)
    monkeypatch.setattr(session.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(session.time, 'sleep', lambda seconds: setattr(clock, 'now', clock.now + seconds))
    control = tmp_path / '.control'
    control.mkdir()
    path = control / 'window-fixture.json'
    session.session_write(path, dict(ownerPid=42, ownerBirth=123, workers=dict(paper='ours')))
    calls = []

    @contextmanager
    def witness(pid, birth):
        assert (pid, birth) == (42, 123)
        yield birth, lambda: True

    def state(_, name):
        # Owner closed between registering a boot and publishing worker state.
        return dict(boot='ours', status='starting') if clock.now >= 2 else {}

    session.watch_window(path, tmp_path, process_witness=witness, service_state=state,
        request_stop=lambda *args, **kwargs: calls.append(args), is_running=lambda *_: clock.now < 3)
    assert calls and all(call[1] == 'paper' for call in calls)
    assert clock.now < 10


def test_registration_and_normal_finish_use_the_same_owned_boot(tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(session.subprocess, 'Popen', lambda command, **kwargs: spawned.append((command, kwargs)))
    window = session.ConsoleSession(tmp_path, ROOT / 'tools/windows/manager.py')
    session.register_worker(window.path, 'paper', 'boot')
    assert json.loads(window.path.read_text())['workers'] == dict(paper='boot')
    stops = []
    assert window.finish(tmp_path, lambda *_: dict(boot='boot', status='running'),
        lambda *args, **kwargs: None, lambda *args, **kwargs: stops.append(args) or True)
    assert stops == [(tmp_path, 'paper')]
    assert json.loads(window.path.read_text())['finished']
    assert spawned[0][0][-2:] == ['--session', str(window.path)]
    assert Path(spawned[0][1]['cwd']) == Path(session.tempfile.gettempdir())
    assert Path(spawned[0][1]['cwd']) != tmp_path


def test_guardian_waits_for_a_slow_worker_to_publish_state(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1.)
    monkeypatch.setattr(session.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(session.time, 'sleep', lambda seconds: setattr(clock, 'now', clock.now + seconds))
    control = tmp_path / '.control'
    control.mkdir()
    path = control / 'window-slow.json'
    session.session_write(path, dict(ownerPid=42, workers=dict(paper='slow')))
    calls = []

    @contextmanager
    def witness(*_):
        yield None, lambda: True

    session.watch_window(path, tmp_path, process_witness=witness,
        service_state=lambda *_: dict(boot='slow', status='starting') if clock.now >= 12 else {},
        request_stop=lambda *args, **kwargs: calls.append(args),
        is_running=lambda *_: clock.now < 13)
    assert calls and clock.now >= 18


def test_finish_does_not_disable_guardian_for_unpublished_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(session.subprocess, 'Popen', lambda *args, **kwargs: None)
    window = session.ConsoleSession(tmp_path, ROOT / 'tools/windows/manager.py')
    session.register_worker(window.path, 'paper', 'not-published')
    assert not window.finish(tmp_path, lambda *_: {}, lambda *args, **kwargs: None,
                             lambda *args, **kwargs: True)
    assert not json.loads(window.path.read_text())['finished']
