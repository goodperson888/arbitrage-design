"""Synthetic, offline evidence only. No account data or external services."""
from datetime import datetime, timezone
import gzip
import json
import sqlite3
import zlib

import pytest

from arb_research.execution_telemetry import storage
from arb_research.live.entry_records import pack, prefix
from arb_research.live.reconciliation import diagnostic_export as export, paper_seconds
from arb_research.live.reconciliation.decision_window import inventory_spec, plan, window
from arb_research.live.reconciliation.service import LiveComparisonObserver
from .test_paper_decision_replay import (
    FINGERPRINT, ROUND, RULE, SECOND, diagnostics_path, make_db, snapshot, trace,
)

START = 1_798_218_600 * SECOND
SLUG = f'btc-updown-5m-{START//SECOND}'
MARKET = dict(marketId=SLUG, startUs=START, endUs=START + ROUND)
ACCOUNT = f'inventory-paper-v1:{RULE}:martin11'
LIVE = START + 125 * SECOND + 1378
PAPER = START + 125 * SECOND + 23000
SEC = PAPER // SECOND
SPEC = inventory_spec(dict(source='inventory', fingerprint=FINGERPRINT, strategyId=RULE,
                           sizing='martin11', paperAccountId=ACCOUNT))


def live_db(directory, fingerprint=FINGERPRINT):
    data = snapshot()
    bundle = data['bundles']['bundle']
    bundle['strategy'].update(id=RULE, name=RULE)
    bundle['sizing']['mode'] = 'martin11'
    bundle['provenance'].update(accountId=ACCOUNT, registryFingerprint=fingerprint)
    order = data['orders']['order']
    order['market'].update(MARKET, slug=SLUG)
    order.update(side='DOWN', budget='4')
    order['comparisonEvidence'].update(decisionUs=LIVE, step=2)
    for i in (-3, -1, 0, 1, 2, 3):
        at = LIVE + i * SECOND
        t = trace(atUs=at, marketStartUs=START, marketEndUs=START + ROUND, side='DOWN',
                  sizing='martin11', level=3, budget='4', score='-1.0197390396873223',
                  spot='49517.19', anchor='49553.15', atr='35.251125650014465',
                  probeQuotePassed=i == 0, stage='intent' if not i else 'probe')
        t['book'].update(sourceUs=at-234378, receivedUs=at-15000, availableShares='1346.49',
                         freshnessSource='market_stream', bestAsk='0.48', rawSourceUs=at-234378,
                         wsSourceUs=at-234378)
        data['events'].append(dict(type='ENTRY_CHECK', atUs=at, details=dict(decisionTrace=t)))
    return make_db(directory, data)


def save_stages(directory):
    path = diagnostics_path(directory)
    path.parent.mkdir(parents=True)
    db = storage.connect(path)
    bit = 1 << 95
    earlier = START + 56 * SECOND + 23000
    stage = dict(startUs=START + 30 * SECOND, stopUs=START + 270 * SECOND,
                 seen=((1 << 99)-1) ^ (bit >> 2), lastUs=PAPER + 3*SECOND,
                 DOWN=(1 << 26) | bit | (bit >> 1) | (bit << 1) | (bit << 2) | (bit << 3),
                 firstDirection={'DOWN': earlier}, firstProbe={'DOWN': [PAPER + SECOND, True]},
                 firstEvidence={'DOWN': dict(atUs=earlier, score=-2, atr=77, book={'bestAsk': '.60'})},
                 probeBlocks={'卖一超出上限': (1 << 26) | bit, '盘口来源超过2秒': bit >> 1},
                 directionBlocks={'等待ATR距离阈值': bit >> 3, 'DO_NOT_COPY': 1})
    row = [SLUG, START, START+ROUND, {'_stages': {RULE: stage}, ACCOUNT: dict(
        stageKey=RULE, step=4, budget='16', checks={'early': [earlier, '已有持仓或待执行订单', None]})}]
    db.execute('INSERT INTO meta VALUES (?,?)', (prefix('inventory') + f'{START:020d}:test', json.dumps(pack(row))))
    db.commit()
    db.close()
    return path


def sample(i=0, features=False):
    at = PAPER + i * SECOND
    book = dict(asks=[['0.48', '1.01'], ['0.50', '3.23']], sourceUs=at-200000,
                receivedUs=at-1000, tokenId='DO_NOT_COPY', clockUncertaintyUs=0)
    row = dict(atUs=at, market={**MARKET, 'conditionId': 'DO_NOT_COPY'}, books={'DOWN': book},
               spot=dict(price=49517.19, receivedUs=at-8000, sourceUs=at-12000),
               anchor=dict(price=49553.15, receivedUs=START+90000), timeSync=dict(status='synced'))
    if features:
        row['features'] = dict(rows={'1:14:3': [dict(timeframe=1, barEndUs=START+120*SECOND,
                              receivedUs=START+121*SECOND, atr=35.251125650014465)]})
    return row


def observations(directory, rows, part='test'):
    utc = datetime.fromtimestamp(SEC, timezone.utc)
    path = directory / 'candidates/inventory-v1/observations' / utc.strftime('%Y-%m-%d') / f'{utc:%H}.part-{part}.ndjson.gz'
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, 'wt', encoding='utf8') as f:
        for row in rows:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')
    return path


def sources(directory):
    paper = directory / 'paper'
    db = live_db(directory / 'live')
    stages = save_stages(paper)
    rows = [sample(i, features=i == -4) for i in (-4, -3, -1, 0, 1, 2, 3)]
    rows[1]['spot']['price'] = 49552.0
    rows[2]['books']['DOWN']['sourceUs'] -= 3 * SECOND
    rows[3]['books']['DOWN']['asks'] = [['0.56', '42']]
    return db, stages, observations(paper, rows)


def result(directory, **filters):
    observer = LiveComparisonObserver(directory / 'paper')
    observer.link(str(directory / 'live/live-v2.sqlite3'))
    data, name = observer.export(**filters)
    assert name == 'paper-live-comparison-20261226-0110.json'
    text = json.dumps(data)
    for secret in ('DO_NOT_COPY', 'do not expose', 'not-public', str(directory), ACCOUNT):
        assert secret not in text
    record, = data['records']
    assert record['comparison']['status'] == 'live_only'
    diagnostic, = record['diagnostics']
    return diagnostic


def test_actual_export_joins_exact_seconds_and_retains_independent_decision_times(tmp_path):
    before = {p: p.read_bytes() for p in sources(tmp_path)}
    diag = result(tmp_path, date_from='2026-12-26', date_to='2026-12-26')
    assert diag['paper']['budget'] == '16' and diag['paper']['step'] == 4
    view = diag['decisionWindow']
    assert view['basis'] == 'live' and view['anchorUs'] == LIVE
    early, gap, stale, center, first, later, _ = view['seconds']
    assert early['paper']['stage']['reason'] == '等待ATR距离阈值'
    assert early['paper']['inferred']['reason'] == '等待ATR距离阈值'
    assert not gap['live'] and gap['paper']['stage']['state'] == 'gap' and 'atUs' not in gap['paper']
    assert stale['paper']['book']['state'] == 'stale'
    assert stale['paper']['inferred']['reason'] == stale['paper']['stage']['reason'] == '盘口来源超过2秒'
    assert center['offset'] == 0 and center['liveDecisionUs'] == LIVE
    assert center['paperMinusLiveUs'] == center['live'][0]['paperMinusLiveUs'] == 21622
    assert center['live'][0]['book']['availableShares'] == '1346.49'
    assert center['live'][0]['probeQuotePassed'] is True
    p = center['paper']
    assert p['stage'] == dict(state='observed', side='DOWN', block='probeBlocks', reason='卖一超出上限')
    assert p['atUs'] == PAPER and p['book']['bestAsk'] == '0.56' and p['book']['availableShares'] == '0'
    assert p['book']['sourceUs'] == PAPER-200000 and p['book']['receivedUs'] == PAPER-1000
    assert p['spot'] == 49517.19 and p['anchor'] == 49553.15 and p['atr'] == 35.251125650014465
    assert p['inferred']['score'] == pytest.approx(-1.0197390396873223) and p['inferred']['quote1U'] is False
    assert first['paper']['stage']['probe'] == 'first' and later['paper']['stage']['probe'] == 'earlier'
    assert first['paper']['book']['availableShares'] == '4.24' and first['paper']['inferred']['quote1U'] is True
    assert all(p.read_bytes() == raw for p, raw in before.items())


def test_old_aggregate_and_earlier_quote_never_fill_missing_second(tmp_path):
    live_db(tmp_path / 'live')
    save_stages(tmp_path / 'paper')
    diag = result(tmp_path)
    assert diag['paper']['firstEvidence']['DOWN']['book']['bestAsk'] == '.60'
    p = diag['decisionWindow']['seconds'][3]['paper']
    assert p['stage']['reason'] == '卖一超出上限' and p['source'] == 'missing'
    assert not {'atUs', 'book', 'inferred', 'score', 'atr'} & p.keys()
    diagnostics_path(tmp_path/'paper').unlink()
    center = result(tmp_path)['decisionWindow']['seconds'][3]
    assert center['paper'] == dict(source='missing', stage=dict(state='not_saved'))
    assert 'paperMinusLiveUs' not in center


def at_center(directory, raw=None, traces=None):
    row = dict(side='DOWN', startUs=START, live=dict(decisionUs=LIVE), paper=dict(decisionUs=PAPER+8*SECOND))
    samples = paper_seconds.Samples(directory, {SEC})
    view = window(row, raw or {}, SPEC, samples, traces or {}, export._fields, export._BLOCKS)
    assert view['anchorUs'] == LIVE
    return view['seconds'][3]


def test_future_features_spot_and_books_cannot_supply_past_inputs(tmp_path):
    row = sample()
    row['books']['DOWN']['receivedUs'] += 1001
    row['spot']['sourceUs'] = PAPER + 1
    observations(tmp_path, [row, sample(1, True)])
    p = at_center(tmp_path)['paper']
    assert p['book']['state'] == 'future' and 'bestAsk' not in p['book']
    assert not {'inferred', 'spot', 'atr'} & p.keys()


def test_duplicate_fragments_bad_identity_and_incomplete_gzip(tmp_path):
    row = sample(features=True)
    path = observations(tmp_path, [row])
    path.write_bytes(path.read_bytes()[:-8])
    assert at_center(tmp_path)['paper']['atUs'] == PAPER
    observations(tmp_path, [row], 'other')
    p = at_center(tmp_path)['paper']
    assert p['source'] == 'missing' and '多条' in p['issue']
    live_db(tmp_path / 'live', 'other-fingerprint')
    p = result(tmp_path)['decisionWindow']['seconds'][3]['paper']
    assert p['source'] == 'missing' and '身份' in p['issue']


def test_grid_fallback_excludes_execution_frames_and_unmatched_fingerprints(tmp_path):
    from arb_research.live.ladder_lab.archive import DB, FOLDER
    (tmp_path/FOLDER).mkdir()
    db = sqlite3.connect(tmp_path/FOLDER/DB)
    db.execute('CREATE TABLE blocks(id INTEGER PRIMARY KEY,first_us INTEGER,last_us INTEGER,payload BLOB)')
    frame = dict(t=PAPER, m=MARKET, grid=True, inventory=FINGERPRINT, probes=[[RULE,'DOWN',False]], books=sample()['books'])
    frames = [dict(frame, grid=False, t=PAPER+300000), dict(frame, inventory='mismatch'), frame]
    db.execute('INSERT INTO blocks VALUES(1,?,?,?)', (PAPER, PAPER+300000, zlib.compress(json.dumps(frames).encode())))
    db.commit()
    db.close()
    p = at_center(tmp_path)['paper']
    assert p['source'] == 'research_grid' and p['probeAllowed'] is False and p['atUs'] == PAPER
    assert 'inferred' not in p and 'spot' not in p


def test_only_real_decisions_center_window_never_crossing_into_another_market():
    row = dict(startUs=START, side='UP', paper=dict(decisionUs=START))
    assert list(plan(row)[2]) == list(range(START//SECOND, START//SECOND+4))
    assert plan(dict(row, live={'executionUs': LIVE})) is None
    assert plan(dict(row, live={'decisionUs': START + ROUND})) is None
    assert len(plan(dict(row, live={'decisionUs': START + ROUND-1}))[2]) == 4


def test_older_exact_evidence_is_usable_but_never_the_later_execution_price(tmp_path):
    book = dict(sourceUs=PAPER-10000, receivedUs=PAPER-1000, bestAsk='.35', tokenId='DO_NOT_COPY')
    raw = dict(attempts=[dict(decisionUs=PAPER, side='DOWN', atUs=PAPER+300000, referenceAsk='.89',
                              executionBook={'bestAsk': '.89'}, decisionBook=book)])
    p = at_center(tmp_path, raw)['paper']
    assert p['source'] == 'paper_decision' and p['book']['bestAsk'] == '.35'
    assert '.89' not in str(p) and 'DO_NOT_COPY' not in str(p)
    raw.update(stages=dict(firstEvidence={'DOWN': dict(atUs=PAPER, book=book, score=-1.05, atr=36)}))
    p = at_center(tmp_path, raw)['paper']
    assert p['source'] == 'first_direction' and p['score'] == -1.05
    assert p['book']['bestAsk'] == '.35' and 'availableShares' not in p['book']
    assert 'inferred' not in p


def test_no_cross_part_features_or_unverified_market_and_no_guess_of_account_reason(tmp_path):
    observations(tmp_path, [sample(-2, True)])
    bad = sample(-1, True)
    bad['market']['marketId'] = 'other'
    observations(tmp_path, [bad, sample()], 'second')
    raw = dict(checks={'unknown':[PAPER,'DO_NOT_COPY'], 'early':[PAPER-SECOND,'余额不足下一档，账户停止'],
                       'now':[PAPER,'已有持仓或待执行订单']})
    p = at_center(tmp_path, raw)['paper']
    assert 'inferred' not in p and 'atr' not in p and p['spot'] == 49517.19
    assert p['stage']['accountReason'] == '已有持仓或待执行订单' and 'DO_NOT_COPY' not in str(p)
    assert '当秒阶段记录不完整' in at_center(tmp_path, {'_mask':{'seen':'bad'}})['paper']['issue']


def test_one_scan_per_hour_not_on_polling_and_caps_preserve_stage(tmp_path, monkeypatch):
    sources(tmp_path)
    opened = []
    original = paper_seconds.gzip.open
    def counted(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(paper_seconds.gzip, 'open', counted)
    observer = LiveComparisonObserver(tmp_path / 'paper')
    observer.link(str(tmp_path / 'live/live-v2.sqlite3'))
    assert 'decisionWindow' not in str(observer.query()) and not opened
    row, = observer.rows
    paired = dict(row, paper={'decisionUs': PAPER+SECOND})
    output = export.build(observer.path, tmp_path/'paper', [paired, row], observer.instances)
    assert len(opened) == 1
    diag, = output[0]['diagnostics']
    assert diag['anchorUs'] == PAPER+SECOND and diag['decisionWindow']['anchorUs'] == LIVE
    monkeypatch.setattr(paper_seconds, 'MAX_BYTES', 30)
    p = observer.export()[0]['records'][0]['diagnostics'][0]['decisionWindow']['seconds'][3]['paper']
    assert p['source'] == 'missing' and '限额' in p['issue'] and p['stage']['reason'] == '卖一超出上限'


def test_multiple_live_checks_keep_exact_trace_without_using_future_or_opposite_quote(tmp_path):
    observations(tmp_path, [sample(features=True)])
    traces = {i:dict(atUs=LIVE-30+i, side='DOWN', stage='probe') for i in range(14)}
    traces[20] = dict(atUs=LIVE, side='DOWN', stage='intent', book=dict(bestAsk='.66', receivedUs=LIVE+1))
    center = at_center(tmp_path, traces=traces)
    assert center['truncated'] and len(center['live']) == 12
    exact = center['live'][0]
    assert exact['relation'] == 'same_instant' and exact['book']['state'] == 'future'
    assert 'bestAsk' not in exact['book']
    opposite = at_center(tmp_path, traces={0:dict(atUs=LIVE, side='UP', stage='hold', secondsOnly=True)})['live'][0]
    assert opposite['relation'] == 'opposite' and 'paperMinusLiveUs' not in opposite


def test_conflicting_probe_time_is_not_spliced_onto_a_snapshot(tmp_path):
    observations(tmp_path, [sample(features=True)])
    raw = dict(_mask=dict(startUs=SEC*SECOND, stopUs=(SEC+1)*SECOND, seen=1, DOWN=1,
                          firstProbe={'DOWN':[PAPER+1, True]}))
    p = at_center(tmp_path, raw)['paper']
    assert p['stage']['probeAtUs'] == PAPER+1 and '不可视为同时' in p['conflict']
    assert 'probeAllowed' not in p['inferred']


def test_034_local_event_and_observation_fill_only_missing_codes_in_diagnostics(tmp_path):
    path, *_ = sources(tmp_path)
    with sqlite3.connect(path) as db:
        body = json.loads(db.execute("SELECT body FROM events WHERE at_us=? AND kind='ENTRY_CHECK'", (LIVE,)).fetchone()[0])
        t = body['decisionTrace']
        t.update(reasonCode='clock', reasonLabel='DO_NOT_COPY')
        db.execute("UPDATE events SET body=? WHERE at_us=? AND kind='ENTRY_CHECK'", (json.dumps(body),LIVE))
        t.pop('reasonCode')
        t.update(recoveryStage='orders', recoveryLabel='DO_NOT_COPY')
        db.execute('CREATE TABLE IF NOT EXISTS observations(at_us INTEGER PRIMARY KEY, body BLOB)')
        db.execute('INSERT INTO observations(at_us,body) VALUES(?,?)', (LIVE,zlib.compress(json.dumps(body).encode())))
    before = path.read_bytes()
    diagnostic = result(tmp_path)
    t, = diagnostic['decisionWindow']['seconds'][3]['live']
    assert t['reasonCode'] == 'clock' and t['reasonLabel'] == '等待可靠校时'
    assert t['recoveryStage'] == 'orders' and t['recoveryLabel'] == '等待未决订单或意图核对'
    assert before == path.read_bytes()


def test_paper_v036_optional_evidence_exports_with_missing_fields_explicitly():
    from arb_research.live.reconciliation.diagnostic_export import _fields
    value = {
        'comparisonContext': {
            'policyVersion': 2, 'allowDifferentRuntimeConfig': True,
            'runtime': {'mode': 'paper', 'sizing': 'martin11', 'budget': '2', 'cap': '.50'},
            'evidence': {'mode': 'candidate_window', 'windowBeforeUs': 3_000_000,
                         'windowAfterUs': 3_000_001, 'present': ['decision', 'book'],
                         'missing': ['contentHash'], 'networkRequestsAdded': False},
        },
        'bookSummary': {'state': 'stale', 'freshnessSource': 'market_stream',
                        'sourceUs': LIVE - 3_000_000, 'receivedUs': LIVE - 1000,
                        'bestAsk': '.31', 'availableShares': '2', 'cap': '.50'},
        'wouldSend': False, 'blockReason': '盘口超过2秒',
        'riskReasons': ['盘口超过2秒'],
    }
    clean = _fields(value)
    assert clean['comparisonContext']['policyVersion'] == 2
    assert clean['bookSummary']['state'] == 'stale'
    assert clean['wouldSend'] is False
    assert clean['blockReason'] == '盘口超过2秒'
