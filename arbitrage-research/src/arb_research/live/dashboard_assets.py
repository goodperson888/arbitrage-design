"""One explicit static file boundary before and after the dashboard handoff."""
from pathlib import Path


_STATIC = Path(__file__).with_name('static')
_ASSETS = frozenset({
    'index.html', 'monitor.css', 'monitor.js', 'analysis-ui.js', 'state-poller.js', 'traffic.js',
    'candidates.js', 'inventory.js', 'research.css', 'inventory-rules.js', 'paper-ui.js',
    'data-quality.js', 'comparison-markets.js', 'comparison-clients.js', 'live-comparison.js', 'execution-diagnostics.js', 'paper-entries.js',
    'data-hub.js', 'data-hub.css', 't121.js', 'partners.js', 'ladder-lab.js', 'funnel.js', 'funnel.css',
    'strategy-families.js', 'clock-detail.js', 'gap-paths.js',
    'vendor/echarts-5.6.0.min.js', 'vendor/echarts-LICENSE.txt',
})
_TYPES = {
    '.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8', '.txt': 'text/plain; charset=utf-8',
}


def dashboard_asset(path: str) -> tuple[bytes, str] | None:
    name = 'index.html' if path == '/' else path.removeprefix('/')
    if name not in _ASSETS:
        return None
    target = _STATIC / name
    return target.read_bytes(), _TYPES[target.suffix]
