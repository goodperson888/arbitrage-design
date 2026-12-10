"""Restart indexes must preserve exact money, pending orders and original bytes."""
from copy import deepcopy
import json
import shutil
from time import perf_counter

import pytest

from arb_research.live.candidates.engine import CandidateEngine
from arb_research.live.candidates.engine import FINGERPRINT as LEGACY_FINGERPRINT
from arb_research.live.candidates.inventory import InventoryEngine
from arb_research.live.journal_resume import JournalResume


@pytest.mark.parametrize('engine_type', [CandidateEngine, InventoryEngine])
def test_fast_full_and_post_crash_suffix_restore_identically(tmp_path, engine_type):
    directory = tmp_path / 'ledger'
    engine = engine_type(directory, 1_000_000)
    account = next(iter(engine.accounts.values()))
    # Enough rows that an indexed resume is materially smaller than full replay.
    for i in range(600):
        account.update(pnl=str(i), cash=str(2047 + i), step=i % 8,
                       pending={'test': i}, position=None)
        if engine_type is InventoryEngine:
            engine._event('TEST_STATE', 2_000_000 + i, account)
        else:
            engine._append('TEST_STATE', 2_000_000 + i, account)
    engine.close()
    original = engine.journal.read_bytes()
    full_directory = tmp_path / 'full-replay'
    shutil.copytree(directory, full_directory, ignore=shutil.ignore_patterns('startup-index-v1.json'))
    fast = engine_type(directory, 10_000_000)
    assert fast._resume.diagnostics['mode'] == 'indexed'
    assert fast._resume.diagnostics['recordsRead'] < 300
    assert fast.journal.read_bytes() == original
    full = engine_type(full_directory, 10_000_000)
    assert full._resume.diagnostics['mode'] == 'full'
    assert full.accounts == fast.accounts
    assert full.coverage == fast.coverage
    assert list(full.recent) == list(fast.recent)
    assert full.first_us == fast.first_us
    if engine_type is InventoryEngine:
        assert (full.probes, full.labels, full.last_market, full.last_tick) == (
            fast.probes, fast.labels, fast.last_market, fast.last_tick)
    full.close()
    fast.close()
    # Keep a stale cache, then emulate a crash after a durable suffix append.
    last_account = deepcopy(next(iter(fast.accounts.values())))
    last_account.update(pnl='123.456', cash='2170.456', step=7,
                        position={'market': {'marketId': 'held'}, 'cost': '128'})
    row = dict(type='TEST_STATE', atUs=11_000_000, fingerprint=fast.fingerprint if engine_type is InventoryEngine
               else LEGACY_FINGERPRINT,
               account=last_account)
    with fast.journal.open('ab') as stream:
        stream.write(json.dumps(row).encode() + b'\n')
    before = fast.journal.read_bytes()
    resumed = engine_type(directory, 12_000_000)
    assert resumed.accounts[last_account['id']] == last_account
    assert resumed._resume.diagnostics['mode'] == 'indexed'
    assert resumed.journal.read_bytes() == before
    resumed.close()


def journal_rows(n=400):
    return [dict(type='SETTLED', atUs=i + 1, fingerprint='x',
                 account=dict(id='a', pnl=str(i))) for i in range(n)]


def create_index(path, rows):
    path.write_bytes(b''.join(json.dumps(row).encode() + b'\n' for row in rows))
    index = JournalResume(path, 'test-model')
    assert list(index.rows()) == rows
    index.validated = True
    assert index.save(force=True)
    return index


@pytest.mark.parametrize('damage', ['corrupt-index', 'truncate', 'replace', 'modify', 'model-change'])
def test_cache_failure_replays_original_journal_without_rewriting_it(tmp_path, damage):
    path = tmp_path / 'accounts.ndjson'
    rows = journal_rows()
    index = create_index(path, rows)
    model = 'test-model'
    if damage == 'corrupt-index':
        index.path.write_bytes(b'broken')
    elif damage == 'truncate':
        rows = rows[:100]
        path.write_bytes(b''.join(json.dumps(row).encode() + b'\n' for row in rows))
    elif damage == 'replace':
        other = tmp_path / 'replacement'
        shutil.copyfile(path, other)
        other.replace(path)
    elif damage == 'modify':
        rows[100]['account']['pnl'] = 'Z00'
        path.write_bytes(b''.join(json.dumps(row).encode() + b'\n' for row in rows))
    else:
        model = 'different-model'
    original = path.read_bytes()
    restarted = JournalResume(path, model)
    assert list(restarted.rows()) == rows
    assert restarted.diagnostics['mode'] == 'full'
    assert path.read_bytes() == original


def test_corrupt_suffix_still_fails_instead_of_resetting_account(tmp_path):
    path = tmp_path / 'accounts.ndjson'
    create_index(path, journal_rows())
    with path.open('ab') as stream:
        stream.write(b'{corrupt\n')
    with pytest.raises(json.JSONDecodeError):
        list(JournalResume(path, 'test-model').rows())


def test_index_references_preserve_unicode_crlf_and_first_minimum_time(tmp_path):
    path = tmp_path / 'accounts.ndjson'
    rows = journal_rows(500)
    rows[9]['atUs'] = -1
    rows[9]['account']['name'] = '中文账户'
    path.write_bytes(b''.join(json.dumps(row, ensure_ascii=False).encode() + b'\r\n' for row in rows))
    original = path.read_bytes()
    index = JournalResume(path, 'test-model')
    list(index.rows())
    index.validated = True
    assert index.save(force=True)
    replay = JournalResume(path, 'test-model')
    retained = list(replay.rows())
    assert replay.diagnostics['mode'] == 'indexed'
    assert min(row['atUs'] for row in retained) == -1
    assert retained[-1] == rows[-1]
    assert path.read_bytes() == original


def test_large_journal_restart_reads_bounded_records_and_exact_latest_accounts(tmp_path):
    path = tmp_path / 'accounts.ndjson'
    expected = {}
    with path.open('wb') as stream:
        for i in range(30_000):
            account = dict(id=f'account-{i % 162}', pnl=str(i), cash=str(2047 + i),
                           evidence='x' * 1000)
            expected[account['id']] = account
            stream.write(json.dumps(dict(type='SETTLED', atUs=i + 1, fingerprint='x', account=account)).encode() + b'\n')
    full = JournalResume(path, 'large-fixture')
    started = perf_counter()
    for row in full.rows():
        pass
    full_seconds = perf_counter() - started
    full.validated = True
    assert full.save(force=True)
    fast = JournalResume(path, 'large-fixture')
    started = perf_counter()
    accounts = {row['account']['id']: row['account'] for row in fast.rows()}
    fast_seconds = perf_counter() - started
    assert fast.diagnostics['mode'] == 'indexed'
    assert accounts == expected
    assert fast.diagnostics['recordsRead'] <= 243
    assert fast.diagnostics['bytesRead'] < 1024 * 1024
    print(json.dumps(dict(synthetic=True, journalBytes=path.stat().st_size, fullSeconds=round(full_seconds, 4),
        indexedSeconds=round(fast_seconds, 4), fullRows=full.diagnostics['recordsRead'],
        indexedRows=fast.diagnostics['recordsRead'])))
