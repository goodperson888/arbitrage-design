"""Console ownership separate from workers, so closing the window drains them.

The detached guardian never kills processes. A boot token ensures it requests
shutdown only for workers started by its own window, including partial startup.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


def session_write(path, state):
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(state), encoding='utf-8')
    temporary.replace(path)


def register_worker(path, name, boot):
    state = json.loads(path.read_text(encoding='utf-8'))
    state['workers'][name] = boot
    session_write(path, state)


def request_owned_stops(state, directory, service_state, request_stop):
    owned = []
    for name, boot in state.get('workers', {}).items():
        current = service_state(directory, name)
        if current.get('boot') == boot and current.get('status') != 'stopped':
            request_stop(directory, name, '开启窗口已关闭，自动保存并停止', expected_boot=boot)
            owned.append(name)
    return owned


class ConsoleSession:
    def __init__(self, directory, manager_path, *, owner_birth=None):
        self.path = directory / '.control' / f'window-{uuid4().hex}.json'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        session_write(self.path, dict(ownerPid=os.getpid(), ownerBirth=owner_birth,
                                    workers={}, finished=False))
        options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       cwd=tempfile.gettempdir(), env=dict(os.environ))
        if os.name == 'nt':
            options['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options['start_new_session'] = True
        self.guardian = subprocess.Popen([sys.executable, str(manager_path), 'watch-window',
                                          '--session', str(self.path)], **options)

    def finish(self, directory, service_state, request_stop, stop_one):
        state = json.loads(self.path.read_text(encoding='utf-8'))
        names = request_owned_stops(state, directory, service_state, request_stop)
        # A registered worker may still be starting before publishing its state.
        # Leave the guardian active until it can observe and stop that boot.
        completed = all(service_state(directory, name).get('boot') == boot
                        for name, boot in state.get('workers', {}).items())
        for name in names:
            if service_state(directory, name).get('boot') == state['workers'][name]:
                completed = stop_one(directory, name, expected_boot=state['workers'][name]) and completed
        state['finished'] = completed
        session_write(self.path, state)
        return completed


def watch_window(path, directory, *, process_witness, service_state, request_stop, is_running):
    path = Path(path)
    if path.parent != directory / '.control' or not path.name.startswith('window-') or path.is_symlink():
        raise ValueError('窗口会话路径无效')
    state = json.loads(path.read_text(encoding='utf-8'))
    if state.get('finished'):
        return
    with process_witness(int(state['ownerPid']), state.get('ownerBirth')) as (_, exited):
        while not exited():
            if json.loads(path.read_text(encoding='utf-8')).get('finished'):
                return
            time.sleep(.5)
    # Observe a boot registered just before Popen published its state.
    deadline = time.monotonic() + 300
    quiet_since = None
    observed = set()
    while time.monotonic() < deadline:
        state = json.loads(path.read_text(encoding='utf-8'))
        if state.get('finished'):
            return
        owned = request_owned_stops(state, directory, service_state, request_stop)
        for name, boot in state.get('workers', {}).items():
            if service_state(directory, name).get('boot') == boot:
                observed.add((name, boot))
        unpublished = any((name, boot) not in observed
                          for name, boot in state.get('workers', {}).items())
        active = any(is_running(directory, name) for name in owned)
        if not active and not unpublished:
            quiet_since = quiet_since or time.monotonic()
            if time.monotonic() - quiet_since > 5:
                return
        else:
            quiet_since = None
        time.sleep(.5)
