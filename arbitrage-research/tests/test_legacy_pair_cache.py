import json
import os
import urllib.error
import urllib.request

import pytest

from arb_research.live.dashboard import DashboardServer
from arb_research.live.legacy_pair_cache import LegacyPairCache
from tests.test_live_combinations import CombinationObserver, DEFINITIONS, fill, settle


def fixture(root):
    folder = root / 'candidates/batches/demo'
    folder.mkdir(parents=True)
    journal = folder / 'accounts.ndjson'
    a = fill('A', 'm')
    journal.write_text(''.join(json.dumps(row) + '\n' for row in [a, settle(a)]))
    observer = CombinationObserver(journal, DEFINITIONS, 'fixture')
    observer.refresh()
    observer.stop()
    assert observer.status == 'ready'
    config = dict(source='demo', journal=journal, definitions=DEFINITIONS, fingerprint='fixture')
    return config, observer.checkpoint.path


def test_preview_and_one_time_confirmation_only_remove_validated_cache(tmp_path):
    config, old = fixture(tmp_path)
    journal = config['journal']
    other = old.with_name('analysis-accounts-paper-v2.sqlite3')
    new = tmp_path / 'partner-v1.sqlite3'
    other.write_bytes(b'protected paper')
    new.write_bytes(b'protected partners')
    before = {p: p.read_bytes() for p in (journal, other, new)}
    server = DashboardServer(lambda: {}, port=0, data_dir=tmp_path, combination_sources=[config])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    server.start()
    def post(body, **headers):
        request = urllib.request.Request(f'http://127.0.0.1:{server.port}/api/partners/legacy-cache',
            data=json.dumps(body).encode(), headers={'Content-Type':'application/json', **headers})
        with opener.open(request, timeout=3) as response:
            return json.load(response)
    try:
        with pytest.raises(urllib.error.HTTPError, match='403'):
            post({'action':'preview'}, Origin='https://other.invalid')
        with pytest.raises(urllib.error.HTTPError, match='400'):
            post({'action':'preview', 'path':str(other)})
        preview = post({'action':'preview'})
        size = old.stat().st_size
        assert preview['files'] == [dict(name=old.relative_to(tmp_path).as_posix(), bytes=size)]
        assert server.partners.thread is None
        confirm = {'confirm':preview['token']}
        assert post(confirm) == dict(removed=1, bytes=size)
        with pytest.raises(urllib.error.HTTPError, match='409'):
            post(confirm)
        assert not old.exists()
        assert before == {p:p.read_bytes() for p in before}
    finally:
        server.stop()


@pytest.mark.parametrize('change', ['wal', 'different_model', 'hardlink', 'replacement', 'redirect', 'expired'])
def test_changed_or_uncertain_targets_are_preserved(tmp_path, change):
    config, old = fixture(tmp_path)
    service = LegacyPairCache(tmp_path, [config])
    preview = service.request({'action':'preview'})
    assert len(preview['files']) == 1
    if change == 'wal':
        old.with_name(old.name + '-wal').touch()
    elif change == 'different_model':
        config['fingerprint'] = 'another'
    elif change == 'hardlink':
        os.link(old, tmp_path / 'link')
    elif change == 'replacement':
        old.write_bytes(b'not an index')
    elif change == 'redirect':
        moved = tmp_path / 'moved'
        old.parent.rename(moved)
        old.parent.symlink_to(moved, target_is_directory=True)
    else:
        service.preview = (preview['token'], 0, service.preview[2])
    with pytest.raises(RuntimeError):
        service.request({'confirm':preview['token']})
    assert old.exists()
