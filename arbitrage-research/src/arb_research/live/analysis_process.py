"""Private pipe transport for the monitor's disposable analysis processes.

One worker per kind, never one per strategy. Only the launcher supplies paths.
No listening ports, order interfaces, or write access through the protocol.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import json
import os
from pathlib import Path
import subprocess
import sys
import threading


def _wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode() + b'\n'


def _size(path):
    try:
        return path.stat().st_size
    except OSError:
        return 0


class AnalysisProcess:
    def __init__(self, kind):
        self.kind = kind
        self.config = {}
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='analysis-' + kind)
        self.slots = threading.BoundedSemaphore(6)
        self.lock = threading.Lock()
        self.process = None
        self.closed = False
        self.timer = None
        self.policies = {}

    def register(self, source, journal, definitions=None, fingerprint=None):
        self.config[source] = dict(journal=str(Path(journal).resolve()), definitions=definitions,
                                   fingerprint=fingerprint)
        return RemoteReader(self, source)

    def start(self):
        if self.kind == 'paper' and 'inventory' in self.config:
            self.timer = threading.Timer(5, self.progress, kwargs={'warm': True})
            self.timer.daemon = True
            self.timer.start()

    def _exchange(self, request):
        with self.lock:
            if self.closed:
                raise ValueError('统计进程正在退出')
            proc = self.process
            if proc is None or proc.poll() is not None:
                # Windows portable Python uses ._pth. Insert the verified package
                # location explicitly, without re-running the trading entrypoint.
                code = ('import sys; sys.path.insert(0,sys.argv[1]); '
                        'from arb_research.live.analysis_process import serve; serve()')
                flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                         if os.name == 'nt' else 0)
                if proc is not None:
                    proc.stdin.close()
                    proc.stdout.close()
                proc = subprocess.Popen([sys.executable, '-X', 'utf8', '-c', code,
                                         str(Path(__file__).resolve().parents[2])],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=flags)
                self.process = proc
                request = dict(request, init=dict(kind=self.kind, config=self.config, policies=self.policies))
        proc.stdin.write(_wire(request))
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw:
            raise ValueError('统计进程退出，下次查询将重新启动')
        reply = json.loads(raw)
        if 'error' in reply:
            raise ValueError(reply['error'])
        return reply['result']

    def call(self, operation, source='', timeout=8, **params):
        if not self.slots.acquire(blocking=False):
            raise ValueError('统计队列繁忙，请稍后重试')
        try:
            task = self.pool.submit(self._exchange, dict(op=operation, source=source, params=params))
        except RuntimeError as exc:
            self.slots.release()
            raise ValueError('统计进程已停止') from exc
        task.add_done_callback(lambda _: self.slots.release())
        try:
            return task.result(timeout=timeout)
        except TimeoutError as exc:
            task.cancel()
            raise ValueError('统计进程响应较慢，稍后自动重试') from exc
        except (OSError, RuntimeError) as exc:
            raise ValueError('统计进程暂不可用，请稍后重试') from exc

    def progress(self, warm=False):
        states, error = {}, None
        if self.process is not None or warm:
            try:
                states = self.call('status', timeout=1.2)
            except ValueError as exc:
                error = str(exc)
        for key, spec in self.config.items():
            if key not in states:
                states[key] = dict(phase='error' if error else 'idle', active=False, error=error,
                                   totalBytes=_size(Path(spec['journal'])), policy=self.policies.get(key, 'demand'))
        return states

    def stop(self):
        if self.timer:
            self.timer.cancel()
        with self.lock:
            self.closed = True
            proc = self.process
        self.pool.shutdown(wait=False, cancel_futures=True)
        if proc is not None:
            # EOF also handles an unexpected loss of the owner process.
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                # Only this disposable child can be terminated. Its last SQLite
                # transaction is atomic and it never opens journals for writing.
                proc.terminate()
                proc.wait(timeout=5)
            proc.stdout.close()


class RemoteReader:
    def __init__(self, process, source):
        self.process, self.source = process, source

    def query(self, account_id='', **params):
        if self.process.kind == 'paper':
            params['account_id'] = account_id
            displays = params.get('display_accounts', {})
            if account_id:
                displays = {account_id: displays[account_id]} if account_id in displays else {}
            fields = ('name', 'batchId', 'batchLabel', 'definitionVersion', 'executionModelVersion',
                      'feeModelVersion', 'executionPolicyVersion', 'enabledAtUs')
            params['display_accounts'] = {key: {k: row[k] for k in fields if k in row}
                                          for key, row in displays.items()}
        elif params.get('favorites') is not None:
            params['favorites'] = sorted(params['favorites'])
        return self.process.call('query', self.source, **params)

    def execution_query(self, account_id, **params):
        return self.process.call('execution', self.source, account_id=account_id, **params)

    def set_policy(self, policy):
        result = self.process.call('policy', self.source, policy=policy)
        self.process.policies[self.source] = policy
        return result


def serve():
    from .combinations import CombinationObserver
    from .paper_analytics import PaperAnalyticsObserver
    readers = {}
    if os.name == 'posix':
        os.nice(5)

    def reader(key):
        if key not in readers:
            spec = config[key]
            journal = Path(spec['journal'])
            if kind == 'paper':
                item = PaperAnalyticsObserver(journal, key)
                item.isolated = True
                item.start(lazy=True, warm_after=0 if key == 'inventory' else None)
            else:
                item = CombinationObserver(journal, spec['definitions'], spec['fingerprint'])
                item.batch_updates = True
                item.replay_slice_seconds = .15
                item.set_policy(policies.get(key, 'demand'))
                item.start(lazy=True)
            readers[key] = item
        return readers[key]

    try:
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
                if 'init' in msg:
                    init = msg['init']
                    kind, config, policies = init['kind'], init['config'], init['policies']
                    if kind == 'paper' and 'inventory' in config:
                        reader('inventory')
                    for key, policy in policies.items():
                        if policy == 'continuous':
                            reader(key)
                op, key, params = msg['op'], msg['source'], msg['params']
                if op == 'status':
                    result = {k: dict(item.progress(), pid=os.getpid(), indexBytes=_size(item.checkpoint.path) +
                                      _size(Path(str(item.checkpoint.path) + '-wal')),
                                      threadAlive=item.thread.is_alive()) for k, item in readers.items()}
                elif op == 'policy':
                    result = reader(key).set_policy(params['policy'])
                elif op == 'execution':
                    result = reader(key).execution_query(**params)
                elif op == 'query':
                    item = reader(key)
                    result = item.query(**params)
                    if kind == 'combinations':
                        meta = result['meta']
                        progress = item.progress()
                        meta.update(policy=item.policy, progress=progress)
                        if item.policy == 'paused' or meta.get('sourceBytes', 0) < progress['totalBytes']:
                            meta['complete'] = False
                            if meta.get('status') == 'ready':
                                meta['status'] = 'paused' if item.policy == 'paused' else 'replaying'
                else:
                    raise ValueError('未知统计请求')
                response = _wire(dict(result=result))
            except Exception as exc:
                response = _wire(dict(error=f'{type(exc).__name__}: {exc}'[:350]))
            sys.stdout.buffer.write(response)
            sys.stdout.buffer.flush()
    finally:
        for item in readers.values():
            item.stop_event.set()
        for item in readers.values():
            item.stop()
