"""Archived V2 shape fixtures only. No live imports, external connections or real accounts."""

from datetime import datetime
import gzip
import json
import sqlite3
import zlib

import pytest

from arb_research.execution_telemetry import storage
from arb_research.live.candidates.inventory import FINGERPRINT
from arb_research.live.entry_records import BEIJING, pack, prefix
from arb_research.live.reconciliation.history import exported, diagnostics_path
from arb_research.live.reconciliation.offline import replay
from arb_research.live.reconciliation.replay import ROUND, SECOND, decision, report_slots
from arb_research.live.reconciliation.service import LiveComparisonObserver
from .test_live_comparison_backend import AT, MARKET, make_db, snapshot

RULE = 'T073_A5_NONE'
ACCOUNT = f'inventory-paper-v1:{RULE}:fixed'
NOW = AT + 31 * SECOND + 30000


def trace(**fields):
    return {
        **dict(
            schemaVersion=1,
            atUs=NOW,
            marketStartUs=AT,
            marketEndUs=AT + ROUND,
            side='UP',
            sizing='fixed',
            mode='live',
            level=1,
            budget='1',
            amountMode='total',
            stage='probe',
            probeQuotePassed=False,
            score='1.1',
            feeRate='0.07',
            feeExponent='1',
            strategyId=RULE,
            definitionHash='definition-hash',
            sourceHash='source-hash',
            configHash='not-public',
            instanceId='instance',
            book=dict(
                state='in_range',
                freshnessSource='clob_rest_snapshot',
                sourceUs=NOW - 1_000_000,
                receivedUs=NOW - 30000,
                rawSourceUs=NOW - 7 * SECOND,
                wsSourceUs=NOW - 8 * SECOND,
                bestAsk='.48',
                availableShares='1.1',
                cap='.50',
                private='do not expose',
            ),
        ),
        **fields,
    }


def saved_paper(directory):
    path = diagnostics_path(directory)
    path.parent.mkdir(parents=True)
    db = storage.connect(path)
    stage = dict(
        startUs=AT + 30 * SECOND,
        stopUs=AT + 270 * SECOND,
        seen=0b1011,
        lastUs=AT + 33 * SECOND,
        DOWN=0b0010,
        firstDirection={'DOWN': NOW},
        probeBlocks={'盘口来源超过2秒': 0b0010},
    )
    row = [
        MARKET['slug'],
        AT,
        AT + ROUND,
        {'_stages': {RULE: stage}, ACCOUNT: dict(step=0, budget='1', stageKey=RULE)},
    ]
    db.execute(
        'INSERT INTO meta VALUES (?,?)', (prefix('inventory') + f'{AT:020d}:test', json.dumps(pack(row)))
    )
    db.commit()
    db.close()
    return path


def report(*events):
    def stamp(t):
        return datetime.fromtimestamp(t / SECOND, BEIJING).strftime('%Y-%m-%d %H:%M:%S')

    return dict(
        application='arbitrage-live-v2',
        reportType='entryHistory',
        schemaVersion=1,
        slots=[dict(start=stamp(AT), events=[dict(time=stamp(NOW), **e) for e in events])],
    )


def test_read_only_trace_upgrade_duplicate_observations_and_identity_guard(tmp_path):
    s = snapshot()
    b = s['bundles']['bundle']
    b['strategy']['id'] = RULE
    b['provenance'].update(accountId=ACCOUNT, registryFingerprint=FINGERPRINT)
    s['orders']['order']['comparisonEvidence']['decisionUs'] = NOW
    s['events'].append(
        dict(type='ENTRY_CHECK', atUs=NOW, details=dict(instanceId='instance', decisionTrace=trace()))
    )
    path = make_db(tmp_path / 'archive', s)
    evidence = saved_paper(tmp_path / 'paper')
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE observations(at_us INTEGER PRIMARY KEY, body BLOB)')
    db.execute(
        'INSERT INTO observations VALUES (?,?)',
        (NOW, zlib.compress(json.dumps(dict(decisionTrace=trace())).encode())),
    )
    db.commit()
    db.close()
    initial = path.read_bytes(), evidence.read_bytes()
    observer = LiveComparisonObserver(tmp_path / 'paper')
    data = observer.link(str(path))
    (row,) = data['rounds']
    assert row['phases'] == {'probe': 1} and row['observationSeconds'] == 1 and row['firstProbe'] == {}
    assert (
        row['trace']['book']['rawSourceAgeUs'] == 7 * SECOND and row['trace']['book']['sourceAgeUs'] == SECOND
    )
    assert row['sameSecond'] == 'DOWN · 盘口来源超过2秒' and '同秒方向相反' in row['reasons']
    assert row['paper']['missing'] == 237 and row['order']['status'] == 'settled'
    assert data['summary']['matched'] == 0 and 'not-public' not in json.dumps(row)
    assert 'do not expose' not in json.dumps(row) and '报价不足 1 秒' in str(row['reasons'])
    observer.refresh()
    assert observer.history.decoded == 0 and observer.query()['rounds'] == [row]
    assert initial == (path.read_bytes(), evidence.read_bytes())
    with sqlite3.connect(path) as db:
        for i, t in enumerate(
            [
                trace(atUs=NOW + SECOND, stage='risk', mode='observe'),
                trace(atUs=NOW + 2 * SECOND, stage='intent', strategyId='wrong'),
            ]
        ):
            db.execute(
                'INSERT INTO events VALUES(?,?,?,?)',
                (3 + i, t['atUs'], 'ENTRY_CHECK', json.dumps(dict(decisionTrace=t))),
            )
    db.close()
    observer.refresh()
    result = observer.query()
    assert observer.history.invalid == 1 and result['roundCount'] == 2
    observe = next(r for r in result['rounds'] if r['mode'] == 'observe')
    assert observe['sameSecond'] == '该秒缺采' and not observe['order']
    assert observer.unlink()['rounds'] == []


def test_report_does_not_assign_fills_or_claim_unseen_probe(tmp_path):
    saved_paper(tmp_path)
    check = dict(
        type='ENTRY_CHECK', decisionTrace=trace(probeQuotePassed=None, probeAtUs=NOW, probeAllowed=False)
    )
    payload = dict(strategyId=RULE, sizing='fixed', report=report(check, dict(type='FILL_CONFIRMED')))
    (r,) = exported(tmp_path, payload)['rounds']
    assert not r['order'] and r['marketEvents']['FILL_CONFIRMED'] == NOW // SECOND * SECOND
    assert 'probeQuotePassed' not in r['trace'] and r['firstProbe']['UP'] == [NOW, False]
    assert '报价不足' not in str(r['reasons']) and '脱敏报告' in str(r['warnings'])
    payload['strategyId'] = 'wrong'
    with pytest.raises(ValueError):
        exported(tmp_path, payload)


@pytest.mark.parametrize(
    'bad', [dict(atUs=AT + ROUND), dict(marketEndUs=AT), dict(schemaVersion=2), dict(probeAtUs=NOW + 1)]
)
def test_inconsistent_trace_is_never_used_as_legacy_evidence(bad):
    with pytest.raises(ValueError):
        decision(trace(**bad), AT)
    (slot,) = report_slots(report(dict(type='ENTRY_CHECK', decisionTrace=trace(**bad))))
    assert slot['invalid'] == 1 and not slot.get('trace')


def test_legacy_observations_do_not_reconstruct_account_or_execution(tmp_path):
    old = report(
        dict(
            type='ENTRY_CHECK',
            mode='live',
            side='UP',
            code='intent',
            network=dict(books=dict(UP=dict(freshnessSource='clob_rest_snapshot', sourceAgeUs=950000))),
        )
    )
    path = tmp_path / 'part.ndjson.gz'
    row = dict(
        atUs=NOW,
        market=dict(MARKET, marketId=MARKET['slug']),
        books={},
        timeSync=dict(status='synced'),
        features={},
    )
    with gzip.open(path, 'wt') as stream:
        stream.write(json.dumps(row) + '\n')
    before = path.read_bytes()
    data = replay(old, [path], RULE, 'fixed')
    (result,) = data['rounds']
    assert result['trace']['secondsOnly'] and not result['order']
    assert result['paper']['samples'] == 1 and result['sameSecond'] == '等待新鲜已收盘指标'
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match='逆序'):
        replay(old, [path, path], RULE, 'fixed')


def test_no_current_round_reads_and_only_referenced_paper_journals(tmp_path, monkeypatch):
    from arb_research.live.reconciliation import history
    from arb_research.live.reconciliation.sources import PaperJournalReader

    s = snapshot()
    b = s['bundles']['bundle']
    b['strategy']['id'] = RULE
    b['provenance'].update(accountId=ACCOUNT, registryFingerprint=FINGERPRINT)
    s['events'].append(
        dict(type='ENTRY_CHECK', atUs=NOW, details=dict(instanceId='instance', decisionTrace=trace()))
    )
    path = make_db(tmp_path / 'archive', s)

    def no_scan(*args):
        raise AssertionError('unrelated batch should not be read')

    monkeypatch.setattr(PaperJournalReader, 'read', no_scan)
    monkeypatch.setattr(history.time, 'time_ns', lambda: NOW * 1000)
    observer = LiveComparisonObserver(tmp_path / 'paper', {'unrelated': tmp_path / 'unrelated'})
    result = observer.link(str(path))
    assert not result['rounds'] and not observer.history.decoded and not result['meta']['error']
    monkeypatch.setattr(history.time, 'time_ns', lambda: (NOW + ROUND) * 1000)
    observer.refresh()
    assert observer.history.decoded == 1 and observer.query()['roundCount'] == 1


def test_old_diagnostic_gap_does_not_contradict_paired_ledger_fill():
    from arb_research.live.reconciliation.replay import explain

    event = dict(type='ENTRY_CHECK', decisionTrace=trace(stage='intent', probeQuotePassed=True))
    slot, = report_slots(report(event))
    slot.pop('anonymous')
    order = dict(side='UP', live=dict(decisionUs=NOW, status='settled'), paper=dict(status='settled'))
    row = explain(slot, {}, strategy=RULE, sizing='fixed', orders=[order])
    assert row['paper']['ledger']['status'] == 'settled'
    assert '双方均有成交' in str(row['reasons']) and '逐秒阶段证据' in str(row['warnings'])
    order['live']['status'] = 'unknown'
    row = explain(slot, {}, strategy=RULE, sizing='fixed', orders=[order])
    assert '订单结果未确认' in str(row['warnings'])
