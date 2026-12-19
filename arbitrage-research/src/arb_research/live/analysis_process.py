"""Private pipe transport for the monitor's disposable analysis processes.

One account worker, never one per strategy. Only the launcher supplies paths.
No listening ports, order interfaces, or write access through the protocol.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from time import monotonic


def _wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode() + b'\n'


def _size(path):
    try:
        return path.stat().st_size
    except OSError:
        return 0


class AnalysisProcess:
    def __init__(self):
        self.config = {}
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='analysis-paper')
        self.slots = threading.BoundedSemaphore(6)
        self.lock = threading.Lock()
        self.process = None
        self.closed = False
        self.timer = None
        self.progress_lock = threading.Lock()
        self.last_progress = {}
        self.inflight = None

    def register(self, source, journal):
        self.config[source] = dict(journal=str(Path(journal).resolve()))
        return RemoteReader(self, source)

    def start(self):
        if 'inventory' in self.config:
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
                with self.progress_lock:
                    self.last_progress.clear()
                request = dict(request, init=self.config)
        proc.stdin.write(_wire(request))
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw:
            raise ValueError('统计进程退出，下次查询将重新启动')
        reply = json.loads(raw)
        if 'error' in reply:
            raise ValueError(reply['error'])
        return reply['result']

    def _run(self, request):
        # A timed-out caller may leave a running pipe exchange behind. Record
        # even late replies, but never cache a financial result as progress.
        with self.progress_lock:
            self.inflight = request['op'], monotonic()
        try:
            result = self._exchange(request)
            if request['op'] == 'status':
                samples = result
            else:
                sample = result.get('meta', {}).get('progress')
                samples = {request['source']: sample} if sample else {}
            with self.progress_lock:
                for source, sample in samples.items():
                    self.last_progress[source] = monotonic(), sample
            return result
        finally:
            with self.progress_lock:
                self.inflight = None

    def call(self, operation, source='', timeout=8, **params):
        if not self.slots.acquire(blocking=False):
            raise ValueError('统计队列繁忙，请稍后重试')
        try:
            task = self.pool.submit(self._run, dict(op=operation, source=source, params=params))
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
        states = {}
        if self.process is not None or warm:
            try:
                states = self.call('status', timeout=1.2)
            except ValueError as exc:
                # This is a transport/queue delay, not a replay error. Never
                # substitute a zero cursor or imply that the observer stopped.
                with self.progress_lock:
                    previous = dict(self.last_progress)
                    op, since = self.inflight or (None, None)
                now = monotonic()
                for key, spec in self.config.items():
                    stamp, sample = previous.get(key, (None, None))
                    states[key] = dict(sample or dict(phase='delayed', totalBytes=_size(Path(spec['journal']))),
                        progressDelayed=True, delayReason=str(exc), workerOperation=op,
                        operationSeconds=round(now - since, 1) if since is not None else None,
                        sampleAgeSeconds=round(now - stamp, 1) if stamp is not None else None,
                        bytesPerSecond=None, remainingSeconds=None)
        for key, spec in self.config.items():
            if key not in states:
                states[key] = dict(phase='idle', active=False, error=None, totalBytes=_size(Path(spec['journal'])))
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
        params['account_id'] = account_id
        displays = params.get('display_accounts', {})
        if account_id:
            displays = {account_id: displays[account_id]} if account_id in displays else {}
        fields = ('name', 'batchId', 'batchLabel', 'definitionVersion', 'executionModelVersion',
                  'feeModelVersion', 'executionPolicyVersion', 'enabledAtUs')
        params['display_accounts'] = {key: {k: row[k] for k in fields if k in row}
                                      for key, row in displays.items()}
        return self.process.call('query', self.source, **params)

    def execution_query(self, account_id, **params):
        return self.process.call('execution', self.source, account_id=account_id, **params)


def serve():
    from .paper_analytics import PaperAnalyticsObserver
    readers = {}
    # Only in the disposable analytics child. Encoding a single owner's 200
    # evidence records creates thousands of short-lived acyclic lists; allow
    # them to go out of scope before scanning the entire long-lived index.
    young, middle, old = gc.get_threshold()
    if 0 < young < 20_000:
        gc.set_threshold(20_000, middle, old)
    if os.name == 'posix':
        os.nice(5)

    def reader(key):
        if key not in readers:
            spec = config[key]
            journal = Path(spec['journal'])
            item = PaperAnalyticsObserver(journal, key)
            item.isolated = True
            item.start(lazy=True, warm_after=0 if key == 'inventory' else None)
            readers[key] = item
        return readers[key]

    try:
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
                if 'init' in msg:
                    config = msg['init']
                    if 'inventory' in config:
                        reader('inventory')
                op, key, params = msg['op'], msg['source'], msg['params']
                if op == 'status':
                    result = {k: dict(item.progress(), pid=os.getpid(), indexBytes=_size(item.checkpoint.path) +
                                      _size(Path(str(item.checkpoint.path) + '-wal')),
                                      threadAlive=item.thread.is_alive()) for k, item in readers.items()}
                elif op == 'execution':
                    result = reader(key).execution_query(**params)
                elif op == 'query':
                    result = reader(key).query(**params)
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
