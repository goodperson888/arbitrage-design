"""Local UI fixture only. No account, external market or network collector."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

STATIC = Path(__file__).resolve().parents[2]/'src/arb_research/live/static'
HTML = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>执行诊断模拟验证</title><link rel="stylesheet" href="/monitor.css"><link rel="stylesheet" href="/research.css">
<script src="/execution-diagnostics.js"></script><body><main style="padding:16px;max-width:1280px;margin:auto"><h1>执行质量模拟验证</h1><p>仅为合成数据，未接入交易。</p><div id="fixture"></div></main>
<script src="/paper-entries.js"></script>
<script>document.getElementById('fixture').innerHTML=PaperEntries.mount('demo','demo')+ExecutionDiagnostics.mount('demo','demo');</script></body></html>'''
AT = 1_800_000_122_000_000
GROUP = dict(mode='paper', strategyId='合成验证策略', firstUs=AT, lastUs=AT+3_600_000_000,
    counts=dict(opportunities=20, submittedOpportunities=18, checkRejectedOpportunities=3,
        noFillOpportunities=2, filledOpportunities=16, netPnl='2.1', unitPnl='.4', unitPnlSamples=15),
    strata={'UP|40-45|030-060': dict(filledSettled=8, filledWins=6, unfilledSettled=2, unfilledSignalWins=1)},
    markouts={'1|simulated_fill': dict(observed=14, missing=2, midChangeSamples=14, midChangeSum='-.014', negative=9)})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/':
            data, kind = HTML.encode(), 'text/html; charset=utf-8'
        elif url.path == '/api/execution-diagnostics':
            page = min(2, max(1, int(parse_qs(url.query).get('page', ['1'])[0])))
            point = dict(horizonSeconds=1, sampledUs=AT+1_000_000, status='missing', flags=['bid_stale_or_missing'])
            item = dict(decisionUs=AT, side='UP', status='filled', marketId='仅为合成数据',
                budget='1', step=0, vwap='.4', quantity='2.4', cost='.98',
                timeBasis='simulated_fill', markouts=[point], outcome=dict(won=True, unitPnl='.59'))
            data = json.dumps(dict(status='ready', groups=[GROUP], items=[item], total=21,
                                   page=page, totalPages=2, pageSize=20), ensure_ascii=False).encode()
            kind = 'application/json'
        elif url.path == '/api/paper-entries':
            params = parse_qs(url.query)
            start = 1_797_184_800_000_000
            sample = dict(startUs=start, marketId='仅为合成数据', side='DOWN', budget='2', step=1,
                          status='no_fill', reason='限价内深度不足', won=True, winner='DOWN',
                          firstUs=start+30_000_000, checks={}, attempts=[dict(side='DOWN',ask='.48',
                          decisionUs=start+i*1_000_000, priceCap='.50', sourceAgeMs=120,
                          depthAtCapShares=2, reason='限价内深度不足', actualDelayMs=300) for i in [30, 32]])
            rows = [sample] if params.get('minute', ['02:00'])[0].startswith('02:0') else []
            data = json.dumps(dict(date='2026-12-14', items=rows, counts=dict(unfilled=len(rows)),
                                   total=len(rows), page=1, totalPages=1)).encode()
            kind = 'application/json'
        elif url.path[1:] in {'monitor.css', 'research.css', 'execution-diagnostics.js', 'paper-entries.js'}:
            data = (STATIC/url.path[1:]).read_bytes()
            kind = 'text/css' if url.path.endswith('.css') else 'application/javascript'
        else:
            self.send_error(404); return
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)


if __name__ == '__main__':
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    print(f'Fixture: http://127.0.0.1:{server.server_port}/', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
