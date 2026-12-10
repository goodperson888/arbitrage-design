"""Exercise slow restoration and lifecycle reporting without exchange traffic."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("startup_windows_manager", ROOT / "tools/windows/manager.py")
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)
BOOT = "a" * 32


def fake_startup(tmp_path, monkeypatch, *, ready_after=None, exit_after=None):
    directory = tmp_path / "ArbData"
    directory.mkdir()
    ledger = directory / "original.ndjson"
    ledger.write_bytes(b'{"old":"unchanged"}\n')
    clock = SimpleNamespace(now=0., spawned=False, ready=None, boot=None, urls=[])
    monkeypatch.setattr(manager.time, "monotonic", lambda: clock.now)

    def sleep(seconds):
        clock.now += seconds
        if ready_after is not None and clock.spawned and clock.now >= ready_after:
            clock.ready.write_text("63442", encoding="ascii")

    monkeypatch.setattr(manager.time, "sleep", sleep)
    monkeypatch.setattr(manager, "is_running", lambda *_: clock.spawned)
    monkeypatch.setattr(manager, "command_for", lambda *_: ([], ROOT))

    def spawn(command, **kwargs):
        clock.spawned = True
        clock.boot = command[-1]
        name = command[command.index("worker") + 1]
        clock.ready = manager.control_dir(directory) / f"{name}-{clock.boot}.port"
        manager.write_json(manager.control_dir(directory) / f"{name}.json",
                           dict(boot=clock.boot, status="starting"))
        return SimpleNamespace(poll=lambda: 7 if exit_after is not None and clock.now >= exit_after else None)

    monkeypatch.setattr(manager.subprocess, "Popen", spawn)
    monkeypatch.setattr(manager, "web_ready", lambda url: clock.urls.append(url) or True)
    return directory, ledger, clock


def test_slow_paper_restore_can_take_more_than_old_25_second_limit(tmp_path, monkeypatch, capsys):
    directory, ledger, clock = fake_startup(tmp_path, monkeypatch, ready_after=45)
    manager.start_one(dict(data_root=str(directory)), "paper")
    assert 45 <= clock.now < 46
    state = manager.service_state(directory, "paper")
    assert state["status"] == "running" and state["port"] == 63442
    assert not (directory / ".control/paper.stop").exists()
    assert clock.urls == ["http://127.0.0.1:63442/"]
    assert "已等待" in capsys.readouterr().out
    assert ledger.read_bytes() == b'{"old":"unchanged"}\n'


def test_startup_timeout_is_bounded_and_reason_survives_in_worker_log(tmp_path, monkeypatch):
    directory, ledger, clock = fake_startup(tmp_path, monkeypatch)
    monkeypatch.setitem(manager.STARTUP_TIMEOUTS, "paper", 32)
    with pytest.raises(RuntimeError, match="超过32秒"):
        manager.start_one(dict(data_root=str(directory)), "paper")
    assert 32 <= clock.now < 33
    requested = json.loads((directory / ".control/paper.stop").read_text(encoding="utf-8"))
    assert requested["boot"] == clock.boot and "32秒" in requested["reason"]
    log = next((directory / "launcher_logs").glob("paper-*.log"))
    assert "32秒" in log.read_text(encoding="utf-8")
    assert ledger.read_bytes() == b'{"old":"unchanged"}\n'


def test_early_worker_exit_is_not_waited_out_or_mislabeled_success(tmp_path, monkeypatch):
    directory, _, clock = fake_startup(tmp_path, monkeypatch, exit_after=2)
    with pytest.raises(RuntimeError, match="启动失败"):
        manager.start_one(dict(data_root=str(directory)), "paper")
    assert clock.now < 3
    assert not (directory / ".control/paper.stop").exists()


def test_stop_during_startup_does_not_wait_until_longer_deadline(tmp_path, monkeypatch):
    directory, _, clock = fake_startup(tmp_path, monkeypatch)
    sleep = manager.time.sleep

    def cancel_after_two_seconds(seconds):
        sleep(seconds)
        if clock.now >= 2:
            manager.request_service_stop(directory, "paper", "用户请求正常停止")

    monkeypatch.setattr(manager.time, "sleep", cancel_after_two_seconds)
    with pytest.raises(RuntimeError, match="启动期间收到停止请求"):
        manager.start_one(dict(data_root=str(directory)), "paper")
    assert clock.now < 3
    assert manager.stop_reason(directory, "paper", clock.boot) == "用户请求正常停止"


def test_collectors_are_marked_running_after_process_check(tmp_path, monkeypatch):
    directory, _, _ = fake_startup(tmp_path, monkeypatch)
    manager.start_one(dict(data_root=str(directory)), "cross")
    assert manager.service_state(directory, "cross")["status"] == "running"


def test_current_boot_port_is_available_before_parent_updates_state(tmp_path):
    control = manager.control_dir(tmp_path)
    manager.write_json(control / "paper.json", dict(boot=BOOT, status="starting", port=8765))
    (control / f"paper-{BOOT}.port").write_text("63442", encoding="ascii")
    assert manager.service_url(tmp_path, "paper") == "http://127.0.0.1:63442/"


def test_window_stop_is_scoped_to_generation_and_is_visible_in_status(tmp_path, monkeypatch):
    control = manager.control_dir(tmp_path)
    manager.write_json(control / 'paper.json', dict(boot=BOOT, status='running'))
    manager.request_service_stop(tmp_path, 'paper', 'window closed', expected_boot=BOOT)
    assert (control / f'paper-{BOOT}.stop').exists()
    assert not (control / 'paper.stop').exists()
    assert manager.service_stopping(tmp_path, 'paper')
    assert manager.stop_reason(tmp_path, 'paper', BOOT) == 'window closed'
    manager.write_json(control / 'paper.json', dict(boot='later', status='running'))
    assert not manager.service_stopping(tmp_path, 'paper')
    manager.request_service_stop(tmp_path, 'paper', 'late guardian', expected_boot=BOOT)
    assert not (control / 'paper-later.stop').exists()


def test_launch_opens_progress_only_once_before_full_readiness(tmp_path, monkeypatch):
    directory, _, clock = fake_startup(tmp_path, monkeypatch, ready_after=45)
    original_spawn = manager.subprocess.Popen
    def spawn(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        clock.ready.with_suffix('.starting').write_text('63442')
        return process
    opened = []
    monkeypatch.setattr(manager.subprocess, 'Popen', spawn)
    monkeypatch.setattr(manager.webbrowser, 'open', opened.append)
    assert manager.start_one(dict(data_root=str(directory), _open_startup=True), 'paper')
    assert opened == ['http://127.0.0.1:63442/']


@pytest.mark.parametrize("state", [{}, {"port": 0}, {"port": True}, {"port": "8765"},
                                      {"boot": "../other", "port": 99999}])
def test_missing_or_invalid_port_never_falls_back_to_preferred_port(tmp_path, state):
    manager.write_json(manager.control_dir(tmp_path) / "paper.json", state)
    with pytest.raises(ValueError, match="尚未报告"):
        manager.service_url(tmp_path, "paper")


def test_old_boot_port_is_never_reused(tmp_path):
    control = manager.control_dir(tmp_path)
    manager.write_json(control / "paper.json", dict(boot=BOOT))
    (control / f"paper-{'b' * 32}.port").write_text("8765", encoding="ascii")
    assert manager.service_port(tmp_path, "paper") is None


@pytest.mark.parametrize(("has_port", "stopping", "ready", "expected"), [
    (False, False, False, "启动中"), (True, False, False, "网页未响应"),
    (True, False, True, "网页可访问"), (True, True, True, "正在停止"),
])
def test_status_distinguishes_worker_lock_from_web_readiness(tmp_path, monkeypatch, capsys,
                                                          has_port, stopping, ready, expected):
    manager.write_json(manager.control_dir(tmp_path) / "paper.json", dict(port=63442) if has_port else {})
    if stopping:
        manager.request_service_stop(tmp_path, "paper", "测试停止")
    monkeypatch.setattr(manager, "is_running", lambda _, name: name == "paper")
    monkeypatch.setattr(manager, "web_ready", lambda _: ready)
    manager.status(dict(data_root=str(tmp_path)))
    output = capsys.readouterr().out
    assert expected in output
    assert "8765" not in output
    if not has_port or stopping:
        assert "http://" not in output


def test_stop_request_preserves_first_cause(tmp_path):
    manager.write_json(manager.control_dir(tmp_path) / "paper.json", dict(boot=BOOT))
    manager.request_service_stop(tmp_path, "paper", "启动等候超过300秒")
    original = (tmp_path / ".control/paper.stop").read_bytes()
    manager.request_service_stop(tmp_path, "paper", "用户再次停止")
    assert (tmp_path / ".control/paper.stop").read_bytes() == original
    assert manager.stop_reason(tmp_path, "paper", BOOT) == "启动等候超过300秒"


@pytest.mark.parametrize("crash", [False, True])
def test_worker_persists_stop_or_error_reason(tmp_path, monkeypatch, capsys, crash):
    monkeypatch.delenv("ARB_WORKER_LOG", raising=False)
    monkeypatch.setattr(manager, "command_for", lambda *_: (["offline.py"], ROOT))

    def run_path(*args, **kwargs):
        ready = Path(manager.os.environ["ARB_WEB_READY_FILE"])
        ready.write_text("63442", encoding="ascii")
        if crash:
            raise RuntimeError("initialization failed")
        manager.request_service_stop(tmp_path, "paper", "启动等候超过300秒")

    monkeypatch.setattr(manager.runpy, "run_path", run_path)
    monkeypatch.setenv("ARB_WEB_READY_FILE", "")
    monkeypatch.setattr(sys, "argv", ["manager"])
    config = dict(data_root=str(tmp_path))
    if crash:
        with pytest.raises(RuntimeError, match="initialization failed"):
            manager.worker(config, "paper", BOOT)
    else:
        assert manager.worker(config, "paper", BOOT) == 0
    state = manager.service_state(tmp_path, "paper")
    assert state["status"] == "stopped" and state["port"] == 63442
    assert state["exitCode"] == (1 if crash else 0)
    assert ("initialization failed" if crash else "300秒") in state["stopReason"]
    assert "已停止" in capsys.readouterr().out
    assert not (tmp_path / f".control/paper-{BOOT}.port").exists()


def test_launch_opens_ready_paper_before_later_collector_failure(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    directory = tmp_path / "data"
    manager.write_json(settings, dict(data_root=str(directory), proxy=""))
    monkeypatch.setenv("ARB_SETTINGS_FILE", str(settings))
    monkeypatch.setattr(manager, "check_local_proxy", lambda config: config)
    monkeypatch.setattr(manager, "doctor", lambda _: None)
    actions = []

    def start(config, name):
        actions.append(name)
        if name == "paper":
            manager.write_json(manager.control_dir(directory) / "paper.json", dict(port=63442))
        else:
            raise RuntimeError("later collector failure")

    monkeypatch.setattr(manager, "start_one", start)
    monkeypatch.setattr(manager.webbrowser, "open", actions.append)
    monkeypatch.setattr(sys, "argv", ["manager", "launch"])
    assert manager.main() == 1
    assert actions == ["paper", "http://127.0.0.1:63442/", "cross"]


def test_open_does_not_open_stopped_service_old_port(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    manager.write_json(settings, dict(data_root=str(tmp_path / "data"), proxy=""))
    monkeypatch.setenv("ARB_SETTINGS_FILE", str(settings))
    manager.write_json(manager.control_dir(tmp_path / "data") / "paper.json", dict(port=63442, status="stopped"))
    monkeypatch.setattr(manager.webbrowser, "open", lambda _: pytest.fail("must not open a stopped service"))
    monkeypatch.setattr(sys, "argv", ["manager", "open", "paper"])
    assert manager.main() == 1


def test_stop_command_is_available_while_startup_holds_manager_lock(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    directory = tmp_path / "data"
    manager.write_json(settings, dict(data_root=str(directory), proxy=""))
    monkeypatch.setenv("ARB_SETTINGS_FILE", str(settings))
    monkeypatch.setattr(manager, "stop_one", lambda *_: True)
    monkeypatch.setattr(sys, "argv", ["manager", "stop", "all"])
    with manager.manager_lock(directory):
        assert manager.main() == 0
    assert all((directory / f".control/{name}.stop").is_file() for name in manager.SERVICES)


def test_stopping_during_launch_cancels_the_remaining_collectors(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    directory = tmp_path / "data"
    manager.write_json(settings, dict(data_root=str(directory), proxy=""))
    monkeypatch.setenv("ARB_SETTINGS_FILE", str(settings))
    monkeypatch.setattr(manager, "check_local_proxy", lambda config: config)
    monkeypatch.setattr(manager, "doctor", lambda _: None)
    started = []

    def start(config, name):
        started.append(name)
        manager.write_json(manager.control_dir(directory) / "startup.cancel", dict(requestedAt="now"))

    monkeypatch.setattr(manager, "start_one", start)
    monkeypatch.setattr(manager.webbrowser, "open", lambda _: pytest.fail("cancelled launch must not open browser"))
    monkeypatch.setattr(sys, "argv", ["manager", "launch"])
    assert manager.main() == 1
    assert started == ["paper"]
