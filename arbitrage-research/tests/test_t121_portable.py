"""Frozen paper ↔ independent, stdlib-only T121 parity. No production data."""
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from arb_research.live.candidates.candle_engine import CandleEngine
from arb_research.live.candidates.candle_signals import MINUTE, ROUND, SECOND, catalogue
from arb_research.live.candidates.candle_view import query
from arb_research.live.dashboard import DashboardServer
from arb_research.portable_strategy import bundle as inventory, t121, t121_bundle as bundles

START = 5900000 * ROUND
MARKET = dict(marketId='m', startUs=START, endUs=START+ROUND)
FEED = {'timeSync': {'status': 'synced'}}
UID = 'T121_S147_H4'
DIGEST = '30d7a9bec1f3f20664433e06138bb242ddd1a32a74e9d116037d1983a71d46fc'


def cases():
    # Mirror cones and previous extremes; break, reclaim, partial reclaim, trend.
    for mirror, bullish, trend, low in product((False, True), (False, True), (False, True), (79, 95, 100.5, 102)):
        o, c = (100, 101) if bullish else (101, 100)
        a, b = (103, 104) if trend else (104, 103)
        bars = [dict(open=o, close=c, high=102, low=80, volume=25)] + [
            dict(open=a, close=b, high=105, low=low, volume=5)] * 20
        if mirror:
            bars = [dict(open=200-x['open'], close=200-x['close'], high=200-x['low'],
                         low=200-x['high'], volume=x['volume']) for x in bars]
        yield bars
    for c, vol in product((90, 93, 97, 100, 103, 107, 110), (7.49999999, 7.5, 10, 15, 20, 25)):
        yield [dict(open=100, close=c, high=max(c, 100), low=min(c, 100) if c == 100 else max(c, 100)-10,
                    volume=vol)] + [dict(open=101, close=102, high=103, low=99, volume=5)]*20


def frozen_matrix(*, single=False):
    groups, specs, _ = catalogue()
    results = []
    covered = set()
    for bars in cases():
        engine = CandleEngine.__new__(CandleEngine)
        engine.account_namespace = 'paper-batch-v1:t121-v1'
        engine.groups, engine.specs, engine.market_id = groups, specs, 'm'
        engine.active, engine.dirty, engine.pending, engine.quotes = set(), set(), set(), {}
        engine.accounts = {k: dict(stopped=False, pending=None, position=None, window=None, cash='2047',
                                   availableUs=0, step=i % 11, sizing='martin11', lastAttempt=None)
                           for i, k in enumerate(specs)}
        engine.candles = SimpleNamespace(history=lambda start, bars=bars: (bars, start+SECOND, 105))
        book = dict(asks=[['.40', '10000']], sourceUs=START, receivedUs=START)
        books = {'UP': book, 'DOWN': dict(book)}
        if single:
            for k, a in engine.accounts.items():
                t121.decide(a, bundles.definition(k), MARKET, books, FEED, {'t121': engine.candles},
                            START+SECOND, [], {}, emit=lambda *args, **kw: None, finish_chain=pytest.fail)
                if a['window']:
                    engine.active.add(k)
        else:
            engine._activate(MARKET, START+SECOND)
            engine._decide(MARKET, books, START+SECOND)
        covered.update(engine.active)
        results.append({k: engine.accounts[k]['pending'] for k in sorted(engine.active)})
    return len(covered), sha256(json.dumps(results, sort_keys=True).encode()).hexdigest()


def test_frozen_windows_sides_and_full_amount_intents_for_every_version():
    # Captured by running frozen_matrix on the unmodified windows-35-be20b05 source.
    expected = (937, '61e889cc8150df46d9899c910ab21ec1daa73995c580572eee5fad3ac18a747a')
    assert frozen_matrix() == frozen_matrix(single=True) == expected


def test_all_versions_roundtrip_against_frozen_ledger():
    groups, specs, fingerprint = catalogue()
    assert fingerprint == DIGEST == bundles.FINGERPRINT
    assert bundles.runtime_descriptor()['sourceHash'] == 'd49a21b892733dce54b3d83fd9984389e439aa3b2dfff7a077140db714eec59b'
    assert bundles.build_bundle(UID)['definitionHash'] == '7d4404246304f816cf765c0f22080c951fc334a4bafce528e4e2359ae3ae8e4f'
    assert len(specs) == 937 and len(groups) == 392
    assert inventory.runtime_descriptor()['sourceHash'] == '444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55'
    hashes = set()
    for key, spec in specs.items():
        pkg = bundles.build_bundle(key)
        assert bundles.load_bundle(inventory.canonical_json(pkg)) == pkg
        definition = pkg['strategy']['definition']
        group = groups[spec['group']]
        for field in ('id', 'signal', 'action', 'horizon', 'group', 'gapReset', 'minRemaining'):
            assert spec[field] == definition[field]
        assert group['params'] == definition['params'] and group['name'] == definition['name']
        assert pkg['provenance']['accountId'] == f'paper-batch-v1:t121-v1:{key}:martin11'
        assert pkg['sizing'] == inventory.sizing_definition('martin11')
        hashes.add(pkg['definitionHash'])
    assert len(hashes) == 937
    from arb_research.live.candidates.inventory import FINGERPRINT, REGISTRY
    original = inventory.build_bundle(REGISTRY['strategies'][0], source='inventory',
        account_id='original', registry_fingerprint=FINGERPRINT, definition_version='T087-v1')
    assert bundles.load_bundle(inventory.canonical_json(original)) == original
    with pytest.raises(inventory.BundleValidationError):
        inventory.validate_bundle(bundles.build_bundle(UID))


@pytest.mark.parametrize('path,value', [
    ('runtime.sourceHash', '0'*64), ('runtime.apiVersion', True), ('runtime.family', 'other'),
    ('strategy.definition.action', '反'), ('strategy.definition.mode', 'A5'),
    ('strategy.definition.horizon', 0), ('strategy.definition.strictCap', False),
    ('strategy.definition.gapReset', False), ('strategy.definition.signal', 147.0),
    ('strategy.definition.params', []), ('strategy.id', '../T121_S147_H4'), ('sizing.mode', 'fixed'),
    ('provenance.source', 'inventory'), ('provenance.accountId', 'wrong'), ('executionReference.maxAgeMs', 5000),
    ('requiredData.klines.volumeUnit', 'USDT'), ('createdAt', '2020-01-01'), ('strategy.secret', 'do-not-copy'),
])
def test_t121_rejects_rehashed_edits_and_foreign_state(path, value):
    pkg = bundles.build_bundle(UID)
    obj = pkg
    keys = path.split('.')
    for key in keys[:-1]:
        obj = obj[key]
    obj[keys[-1]] = value
    pkg['definitionHash'] = inventory._digest({k: pkg[k] for k in ('runtime', 'strategy', 'sizing')})
    pkg.pop('contentHash')
    pkg['contentHash'] = inventory._digest(pkg)
    with pytest.raises(inventory.BundleValidationError):
        bundles.load_bundle(inventory.canonical_json(pkg))


def test_stdlib_only_and_fail_closed_when_local_files_differ(tmp_path):
    pkg = inventory.canonical_json(bundles.build_bundle(UID))
    for content in (b'{"a":1,"a":2}', b'\xff', b'[]', b'NaN', pkg + b' '*inventory.MAX_BUNDLE_BYTES,
                    b'{"schemaVersion":1,' + pkg[1:], b'['*2000+b']'*2000):
        with pytest.raises(inventory.BundleValidationError):
            bundles.load_bundle(content)
    target = tmp_path / 'portable_strategy'
    target.mkdir()
    for name in bundles.HASHED_RUNTIME_FILES:
        shutil.copyfile(Path(t121.__file__).with_name(name), target / name)
    code = '''import sys
sys.path.insert(0,sys.argv[1])
from portable_strategy import t121, t121_bundle as b
assert not any(k.startswith(('arb_research','httpx','websockets','requests')) for k in sys.modules)
assert b.load_bundle(sys.stdin.buffer.read())['strategy']['id'] == 'T121_S147_H4'
'''
    def run():
        return subprocess.run([sys.executable, '-I', '-S', '-c', code, str(tmp_path)],
                              input=pkg, capture_output=True, timeout=10)
    assert run().returncode == 0
    with (target / 't121.py').open('ab') as out:
        out.write(b'\n# different local source\n')
    assert b'BundleValidationError' in run().stderr


def warm(buf, *, skip=-1, volume='1.5', received=START):
    for i in range(105):
        t = START - (105-i)*MINUTE
        if i != skip:
            buf.accept_bar(dict(openUs=t, endUs=t+MINUTE, open=100, close=101, high=102, low=96,
                                volume=1 if i < 100 else volume), received)
    return buf


def account(**kwargs):
    state = dict(stopped=False, cash='2047', sizing='martin11', step=0, pending=None, position=None,
                 window=None, availableUs=0, seenTrigger=None, lastAttempt=None)
    return {**state, **kwargs}


def sample(a, buf, *, now=START+SECOND, price='.40', size='1000', age=0, feed=FEED, market=MARKET,
           spec=None, **options):
    spec = spec or bundles.definition(UID)
    events, probes = [], {}
    book = dict(asks=[[price, size]], sourceUs=now-age, receivedUs=now)
    args = (spec, market, {'UP': book, 'DOWN': dict(book)}, feed, {'t121': buf}, now, [], probes)
    assert t121.probe(*args, quote_budget=pytest.fail) is None and not probes
    t121.decide(a, *args, emit=lambda kind, **kw: events.append(kind),
                finish_chain=lambda kind: events.append(kind), **options)
    return events


def test_s147_causal_volume_and_receipt_boundaries():
    a = account()
    buf = warm(t121.CandleBuffer(), skip=104)
    bar = dict(openUs=START-MINUTE, endUs=START, open=100, close=101, high=102, low=96, volume='1.5')
    for update in ({'volume': None}, {'volume': 0}, {'volume': 'nan'}, {'low': 110}, {'openUs': START-1}):
        buf.accept({**bar, **update}, START)
    buf.accept(bar, START-1)
    assert not sample(a, buf) and not a['seenTrigger']
    buf.accept(bar, START+2*SECOND)
    buf.accept({**bar, 'volume': 1}, START)
    assert not sample(a, buf) and not sample(a, buf, now=START+2*SECOND, feed={})
    assert sample(a, buf, now=START+2*SECOND) == ['TRIGGER_SEEN', 'ATTEMPT']
    assert a['window'] == dict(side='UP', targetStartUs=START, expiresUs=START+4*ROUND)
    assert a['pending']['dueUs'] == START+2300000
    a = account()
    assert not sample(a, warm(t121.CandleBuffer()), now=START+SECOND-1)
    assert sample(a, warm(t121.CandleBuffer(), volume='1.49999999')) == ['TRIGGER_SEEN']
    assert not a['window'] and not sample(a, buf, now=START+3*SECOND)


def test_current_budget_requotes_and_persisted_first_attempt_not_1u_probe():
    buf, a = warm(t121.CandleBuffer()), account(step=2)
    assert sample(a, buf, size='3') == ['TRIGGER_SEEN']  # 1U is possible but 4U isn't.
    assert not a['lastAttempt']
    calls = []
    def quote(levels, budget, cap):
        calls.append((str(budget), str(cap)))
        return {'vwap': '.4'}
    assert not sample(a, buf, now=START+2*SECOND, price='.50', quote_budget=quote)
    assert not sample(a, buf, now=START+3*SECOND, age=2*SECOND+1, quote_budget=quote)
    assert sample(a, buf, now=START+4*SECOND, age=2*SECOND, base_amount='3',
                  order_delay_us=0, quote_budget=quote) == ['ATTEMPT']
    assert calls == [('12', '0.499999999999999999')]
    assert a['pending']['dueUs'] == a['pending']['decisionUs']
    a['pending'] = None  # execution declined, restart
    assert not sample(json.loads(json.dumps(a)), buf, now=START+5*SECOND)
    assert not sample(account(), buf, now=START+240*SECOND)
    assert sample(account(), buf, now=START+240*SECOND-1) == ['TRIGGER_SEEN', 'ATTEMPT']
    broke = account(cash='1', step=1)
    assert sample(broke, buf) == ['TRIGGER_SEEN', 'stop', 'BANKROLL_STOP']
    assert broke['stopped'] and not broke['window']


def test_window_expiry_blocked_triggers_gap_and_failure_precedence():
    buf = warm(t121.CandleBuffer())
    a = account(step=4, position={'side': 'DOWN'})
    assert sample(a, buf) == ['TRIGGER_SEEN']
    a['position'] = None
    assert not sample(a, buf, now=START+2*SECOND)  # consumed even while holding
    a = account(step=4, window=dict(side='DOWN', targetStartUs=START-ROUND, expiresUs=START))
    assert sample(a, buf) == ['WINDOW_ENDED', 'TRIGGER_SEEN', 'ATTEMPT']
    assert a['pending']['side'] == 'UP' and a['pending']['budget'] == '16'
    a = account()
    assert t121.open_window(a, 'DOWN', 0, START-ROUND)
    assert a['window']['expiresUs'] == 2**63-1
    assert sample(a, t121.CandleBuffer(), now=START) == ['ATTEMPT']
    assert a['pending']['side'] == 'DOWN'
    a['pending'] = None
    assert sample(a, buf) == ['TRIGGER_SEEN'] and a['window']['side'] == 'DOWN'
    assert not t121.is_gap(START, START+10*SECOND, True, START, START)
    assert t121.is_gap(START, START+10*SECOND+1, False, START, START)
    assert t121.is_gap(START, START+SECOND, True, START-ROUND, START)
    a['position'] = {'side': 'DOWN'}
    assert t121.reset_gap(a, cancel_pending=pytest.fail, finish_chain=pytest.fail)
    assert a['gapPending'] and a['position'] and not a['window'] and a['lastAttempt'] == 'm'
    inactive = account(step=4)
    ended = []
    assert t121.reset_gap(inactive, cancel_pending=pytest.fail, finish_chain=ended.append)
    assert inactive['step'] == 0 and ended == ['gap']
    assert t121.round_result(4, False) == dict(kind=None, step=5, clearWindow=False, stop=False)
    assert t121.round_result(4, False, True) == dict(kind='gap', step=0, clearWindow=True, stop=False)
    assert t121.round_result(10, True, True) == dict(kind='win', step=0, clearWindow=True, stop=False)
    assert t121.round_result(10, False, True) == dict(kind='failure', step=0, clearWindow=True, stop=True)
    with pytest.raises(ValueError):
        sample(account(step=11), buf)


def test_read_only_http_live_export_and_compatibility_markers(tmp_path):
    engine = CandleEngine(tmp_path, START)
    manager = SimpleNamespace(candle=engine, errors={})
    server = DashboardServer(lambda: {}, port=0, candle_manager=manager)
    server.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f'http://127.0.0.1:{server.port}'
        endpoint = base + '/api/strategy-export?source=t121-v1&strategyId=' + UID + '&sizing=martin11'
        changed = engine.db.total_changes
        initial = deepcopy(engine.accounts[UID])
        with opener.open(base + '/api/t121?q=' + UID) as response:
            row = json.load(response)['rows'][0]['best']
            assert row['id'] == UID and row['liveCompatible'] is True
        with opener.open(base + '/api/t121?id=' + UID) as response:
            detail = json.load(response)
            assert detail['comparisonBatch'] == 't121-v1'
            assert all(v['liveCompatible'] for v in detail['versions'])
        with opener.open(endpoint) as response:
            assert response.headers['Content-Disposition'] == f'attachment; filename="t121-v1-{UID}-martin11.strategy.json"'
            assert response.headers['Cache-Control'] == 'no-store'
            raw = response.read()
        pkg = bundles.load_bundle(raw)
        assert pkg['provenance']['accountId'] == initial['id']
        assert not any(key in raw for key in (b'"cash"', b'"position"', b'"step"', b'"pool"', b'"historicalGapStreak"'))
        with opener.open(base + '/api/t121?export=1&id=' + UID) as response:
            old = response.read()
            assert json.loads(old)['paperOnly'] is True
            with pytest.raises(inventory.BundleValidationError):
                bundles.load_bundle(old)
        for url, headers, code in ((endpoint.replace('martin11', 'fixed'), {}, 400),
                                   (endpoint.replace(UID, 'T121_S147_H3'), {}, 404),
                                   (endpoint + '&path=account', {}, 400),
                                   (endpoint, {'Origin': 'http://example.invalid'}, 403)):
            with pytest.raises(urllib.error.HTTPError) as error:
                opener.open(urllib.request.Request(url, headers=headers))
            assert error.value.code == code
        manager.errors['t121-v1'] = 'paused'
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open(endpoint)
        assert error.value.code == 400
        manager.errors.clear()
        engine.specs[UID]['horizon'] = 1
        assert not query(manager, {'q': UID})[0]['rows'][0]['best']['liveCompatible']
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open(endpoint)
        assert error.value.code == 400
        engine.specs[UID]['horizon'] = 4
        assert engine.db.total_changes == changed and engine.accounts[UID] == initial
    finally:
        server.stop()
        engine.close()


def test_paper_cutoff_and_capped_loss_with_gap_keep_old_checkpoint(tmp_path):
    e = CandleEngine(tmp_path, START)
    def tick(now, label=None):
        book = dict(asks=[['.4', '5000']], sourceUs=now, receivedUs=now)
        e.tick(MARKET if now < MARKET['endUs'] else None, {'UP': book}, FEED, label or {}, now)
    try:
        warm(e.candles)
        a = e.accounts[UID]
        a['step'] = 10
        tick(START+SECOND)
        assert a['pending']['budget'] == '1024'
        tick(START+1300000)
        assert a['position'] and a['levels'][10] == 1
        tick(START+20*SECOND)
        assert a['gapPending'] and not a['window']
        e.close()
        e = CandleEngine(tmp_path, START+22*SECOND)
        tick(START+360*SECOND, {'m': dict(winner='DOWN', receivedUs=START+350*SECOND)})
        a = e.accounts[UID]
        assert a['stopped'] and a['failureStopped'] and a['capLossCycles'] == 1
        assert a['step'] == a['gapRounds'] == 0 and not a['pending'] and not a['position']
    finally:
        e.close()
    e = CandleEngine(tmp_path/'cutoff', START)
    try:
        warm(e.candles)
        tick(START+239700000)
        assert e.accounts[UID]['pending']
        tick(START+240*SECOND)
        assert not e.accounts[UID]['position'] and e.accounts[UID]['noFills'] == 1
    finally:
        e.close()
