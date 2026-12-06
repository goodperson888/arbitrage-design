"""Frozen pre-extraction outcomes for all 81 inventory definitions.

The digest covers reason strings, opportunity state, events and account snapshots;
it was captured from the paper implementation before moving it into the kernel.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys

from arb_research.live.candidates.inventory import InventoryEngine, REGISTRY
from arb_research.portable_strategy import runtime
from arb_research.portable_strategy.features import FeatureState, Trend

SECOND = 1_000_000
MINUTE = 60 * SECOND
ROUND = 300 * SECOND
START = 1_800_000_000 * SECOND
NOW = START + 122 * SECOND


def input_case(spec, side='UP'):
    market = dict(marketId='golden', startUs=START, endUs=START + ROUND)
    books = {s: dict(asks=[['.40', '10000']], sourceUs=NOW, receivedUs=NOW)
             for s in ('UP', 'DOWN')}
    feed = dict(timeSync=dict(status='synced'),
                spot=dict(price=102. if side == 'UP' else 98., sourceUs=NOW, receivedUs=NOW),
                opens={str(START): dict(price=100., receivedUs=START)})
    rows = {}
    for tf in (1, 5, 15):
        for period in (10, 14):
            for factor in (1.5, 2., 3.):
                end = NOW // (tf * MINUTE) * tf * MINUTE
                rows[f'{tf}:{period}:{factor:g}'] = [dict(barEndUs=end, receivedUs=end,
                    close=100., atr=.1, direction=side, flip=side, timeframe=tf)]
    n = spec.get('threshold') or 1
    five = {}
    for i in range(1, max(n + 2, 9)):
        at = START - i * ROUND
        current_side = side if i <= n else ('DOWN' if side == 'UP' else 'UP')
        five[str(at)] = dict(openUs=at, endUs=at + ROUND, receivedUs=at + ROUND,
            open=100., close=102. if current_side == 'UP' else 98., high=104., low=96.)
    if spec['mode'] == 'engulfing':
        five[str(START - ROUND)].update(open=98. if side == 'UP' else 102., close=102. if side == 'UP' else 98.)
        five[str(START - 2 * ROUND)].update(open=101. if side == 'UP' else 99., close=99. if side == 'UP' else 101.)
    ema = {str(tf): [dict(barEndUs=START, receivedUs=START, timeframe=tf, direction=side)]
           for tf in (15, 60)}
    data = dict(rows=rows, five=five, ema=ema)
    return market, books, feed, data


def recorded_outcomes():
    outcomes = []
    scenarios = ('up', 'down', 'low_depth', 'resize', 'cash', 'stopped', 'position',
                 'pending', 'available', 'attempted', 'old_probe', 'ema_rejected',
                 'stale_book', 'stale_spot', 'missing_anchor', 'unsynced',
                 'before_window', 'at_cutoff', 'expired_window', 'no_indicator',
                 'strict_boundary', 'below_min', 'no_market')
    for spec in REGISTRY['strategies']:
        for sizing in ('fixed', 'martin11'):
            for scenario in scenarios:
                engine = InventoryEngine.__new__(InventoryEngine)
                engine.account_namespace = REGISTRY['version']
                engine.probes, events = {}, []
                engine.trail = [dict(price=100., receivedUs=NOW - 60 * SECOND)]
                engine._event = lambda kind, at, account=None, **details: events.append(
                    dict(type=kind, atUs=at, account=deepcopy(account), **deepcopy(details)))
                account = engine._new_account(spec, sizing, START)
                market, books, feed, data = input_case(spec, 'DOWN' if scenario == 'down' else 'UP')
                now = NOW
                if scenario == 'low_depth':
                    for book in books.values(): book['asks'] = [['.40', '.01']]
                elif scenario == 'resize':
                    account['step'] = 9
                    for book in books.values(): book['asks'] = [['.40', '3']]
                elif scenario == 'cash': account['cash'] = '0'
                elif scenario == 'stopped': account['stopped'] = True
                elif scenario == 'position': account['position'] = {'test': True}
                elif scenario == 'pending': account['pending'] = {'test': True}
                elif scenario == 'available': account['availableUs'] = NOW + SECOND
                elif scenario == 'attempted': account['attempted'] = ['golden|UP', 'golden|DOWN']
                elif scenario == 'stale_book':
                    for book in books.values(): book['sourceUs'] -= 3 * SECOND
                elif scenario == 'stale_spot': feed['spot']['sourceUs'] -= 3 * SECOND
                elif scenario == 'missing_anchor': feed['opens'] = {}
                elif scenario == 'unsynced': feed['timeSync']['status'] = 'stale'
                elif scenario == 'before_window': now = START
                elif scenario == 'at_cutoff': now = START + 270 * SECOND
                elif scenario == 'expired_window':
                    account['window'] = dict(side='DOWN', expiresUs=NOW, targetStartUs=START - ROUND)
                elif scenario == 'no_indicator': data['rows'] = {}
                elif scenario == 'strict_boundary':
                    for book in books.values(): book['asks'] = [['.50', '10000']]
                elif scenario == 'below_min':
                    for book in books.values(): book['asks'] = [['.001', '10000']]
                elif scenario == 'no_market': market = None
                if market:
                    engine._probe(spec, market, books, feed, data, now)
                if scenario == 'old_probe':
                    for probe in engine.probes.values(): probe['atUs'] -= SECOND
                elif scenario == 'ema_rejected':
                    for probe in engine.probes.values(): probe['allowed'] = False
                reason = engine._decision(account, spec, market, books, feed, data, now)
                outcomes.append(dict(rule=spec['id'], sizing=sizing, scenario=scenario,
                                     account=account, probes=engine.probes, events=events, reason=reason))
    return outcomes


def test_all_inventory_entry_outcomes_preserve_frozen_paper_behavior():
    outcomes = recorded_outcomes()
    assert len(outcomes) == 81 * 2 * 23
    digest = sha256(json.dumps(outcomes, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert digest == 'ca7f7ae8ae514335fb8823179a713a9efa147c154e6142273076d984cddf0595'


def test_kernel_imports_as_standalone_stdlib_package(tmp_path):
    source = Path(runtime.__file__).parent
    shutil.copytree(source, tmp_path / 'portable_strategy',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    result = subprocess.run([sys.executable, '-I', '-S', '-c',
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from portable_strategy.runtime import probe, decide; "
        "from portable_strategy.features import FeatureState, Trend; "
        "assert not any(x.startswith(('arb_research', 'httpx', 'websockets')) for x in sys.modules)",
        str(tmp_path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_live_host_can_supply_real_quote_and_zero_simulation_delay():
    spec = next(s for s in REGISTRY['strategies'] if s['mode'] == 'S1')
    market, books, feed, data = input_case(spec)
    host = InventoryEngine.__new__(InventoryEngine)
    host.account_namespace = 'live-example'
    account = host._new_account(spec, 'martin11', START)
    account['step'] = 2
    calls, events, probes = [], [], {}

    def exchange_quote(levels, budget, cap):
        calls.append(str(budget))
        return dict(vwap='.40')

    first = runtime.probe(spec, market, books, feed, data, NOW, [], probes,
                          quote_budget=exchange_quote)
    assert first['probe']['atUs'] == NOW
    reason = runtime.decide(account, spec, market, books, feed, data, NOW, [], probes,
        emit=lambda kind, **details: events.append((kind, deepcopy(account), details)),
        finish_chain=lambda reason: None, quote_budget=exchange_quote,
        base_amount='3', order_delay_us=0)
    assert calls == ['1', '1', '12']
    assert account['pending']['budget'] == '12'
    assert account['pending']['dueUs'] == NOW
    assert events[0][0] == 'ATTEMPT' and events[0][1]['pending'] == account['pending']
    assert reason == '已生成订单意图，等待执行器确认'


def test_feature_kernel_reexports_preserve_host_class_identity():
    from arb_research.live.candidates.inventory_indicators import InventoryIndicators, Trend as PaperTrend
    assert PaperTrend is Trend
    assert InventoryIndicators._push is FeatureState._push


def test_new_feature_state_matches_paper_checkpoint_shape(tmp_path):
    from arb_research.live.candidates.inventory_indicators import InventoryIndicators
    pure, paper = FeatureState(), InventoryIndicators(tmp_path / 'state.json')
    for i in range(1200):
        start = START + i * MINUTE
        bar = dict(openUs=start, endUs=start + MINUTE, open=100. + i % 5,
                   high=106. + i % 3, low=95. - i % 2, close=101. + i % 7)
        pure.accept_bar(bar, start + MINUTE + SECOND)
        paper.accept_bar(bar, start + MINUTE + SECOND)
    for field in ('rows', 'ema', 'ema_state', 'last_end', 'minutes', 'five'):
        assert getattr(pure, field) == getattr(paper, field)
    paper.checkpoint()
    resumed = InventoryIndicators(tmp_path / 'state.json')
    for key in pure.trends:
        assert pure.trends[key].s == resumed.trends[key].s
