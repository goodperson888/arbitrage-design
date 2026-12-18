"""Small local progress page while account journals are restored."""
from contextlib import contextmanager
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlsplit

from .state_views import previous_overview

_listener = None


class StartupHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def report_startup(stage, **details):
    print(f"[启动进度] {stage} {json.dumps(details, ensure_ascii=False)}", flush=True)
    if _listener is not None:
        _listener(stage, details)


PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>纸上交易正在启动</title>
<style>:root{--background:#080d19;--surface:#0f172a;--text:#f8fafc;--secondary:#a8b4c7;--accent:#f59e0b}*{box-sizing:border-box}body{font:16px/1.8 system-ui;background:var(--background);color:var(--text);margin:10vh auto;max-width:760px;padding:24px}main{background:var(--surface);border:1px solid #293449;border-radius:14px;padding:32px}h1{font-size:24px}#stage{border-left:3px solid var(--accent);padding-left:12px}#detail{min-height:58px;overflow-wrap:anywhere;white-space:pre-wrap;color:var(--secondary)}@media(max-width:480px){body{padding:16px}main{padding:24px}}</style>
<main><h1>正在恢复纸上交易</h1><p id="stage" role="status">正在读取已有账户，请保留开启窗口。</p><p id="detail"></p><p>原始账本和累计统计保留。首次升级需要建立恢复索引，之后启动会复用索引。</p></main>
<script>async function poll(){try{const r=await fetch('/api/startup',{cache:'no-store'});const s=await r.json();if(s.ready){location.reload();return}const d=s.details;document.getElementById('stage').textContent=s.stage;let text='已用时 '+s.elapsedSeconds+' 秒';if(d.totalBytes)text+=' · 当前账本已读取 '+(d.readBytes/1048576).toFixed(1)+' / '+(d.totalBytes/1048576).toFixed(1)+' MB';if(d.recordsRead!=null)text+=' · '+(d.mode==='indexed'?'索引恢复':'完整读取')+' '+d.recordsRead+' 条记录';document.getElementById('detail').textContent=text}catch(e){document.getElementById('stage').textContent='正在等待程序响应，恢复后会自动进入监控页面。'}setTimeout(poll,1000)}poll()</script></html>'''


class StartupDashboard:
    def __init__(self, host, port, *, data_dir=None, runtime=None):
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.stage, self.details = "准备恢复历史账本", {}
        self.runtime = runtime
        self.previous = previous_overview(data_dir) if data_dir is not None else {}
        progress = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                if self.path == '/favicon.ico':
                    self.send_response(204)
                    self.end_headers()
                    return
                if path == "/api/startup":
                    with progress.lock:
                        payload = dict(ready=False, stage=progress.stage, details=progress.details,
                                       elapsedSeconds=round(time.monotonic() - progress.started, 1))
                    body, kind = json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8"
                elif data_dir is not None and path in {"/api/state", "/api/health"}:
                    with progress.lock:
                        stage, details = progress.stage, dict(progress.details)
                    health = runtime.snapshot() if runtime is not None else dict(phase="restoring", accountsReady=False)
                    service = dict(status="starting", startedAtUs=None, lastMessageAtUs=None,
                                   lastError=None, dataDir=str(data_dir), runtime=health)
                    payload = {**progress.previous, "service": service,
                        "startup": dict(ready=False, stage=stage, details=details),
                        "stateView": dict(view="overview", source="original")}
                    if path == "/api/health":
                        payload = service
                    body, kind = json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8"
                elif data_dir is not None and path in {"/", "/index.html", "/monitor.css", "/research.css",
                        "/data-hub.css", "/paper-ui.js", "/analysis-ui.js", "/state-poller.js", "/monitor.js", "/candidates.js",
                        "/inventory.js", "/partners.js", "/t121.js", "/inventory-rules.js", "/data-quality.js",
                        "/live-comparison.js", "/data-hub.js", "/vendor/echarts-5.6.0.min.js"}:
                    name = "index.html" if path == "/" else path.lstrip("/")
                    body = (Path(__file__).parent / "static" / name).read_bytes()
                    kind = "text/html; charset=utf-8" if name.endswith(".html") else (
                        "text/css; charset=utf-8" if name.endswith(".css") else "text/javascript; charset=utf-8")
                elif path in {"/", "/index.html"}:
                    body, kind = PAGE.encode(), "text/html; charset=utf-8"
                else:
                    self.send_error(503, "Restoring accounts")
                    return
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        try:
            self.server = StartupHTTPServer((host, port), Handler)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) not in {10048, 10013}:
                raise
            self.server = StartupHTTPServer((host, 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="startup-page")
        self.thread.start()
        if os.environ.get("ARB_WEB_STARTING_FILE"):
            Path(os.environ["ARB_WEB_STARTING_FILE"]).write_text(str(self.port), encoding="ascii")
        self.transferred = False

    def update(self, stage, details):
        with self.lock:
            self.stage, self.details = stage, details
        if self.runtime is not None:
            self.runtime.update(stage=stage)

    @contextmanager
    def reporting(self):
        global _listener
        previous, _listener = _listener, self.update
        try:
            yield
        finally:
            _listener = previous

    def stop(self):
        if not self.transferred:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=3)
