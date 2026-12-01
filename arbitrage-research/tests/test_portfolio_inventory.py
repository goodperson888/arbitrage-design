import json

import pytest

from arb_research.evaluation.portfolio_inventory import array_items, legacy_rounds, recent_key


def test_stream_array_preserves_numbers_unicode_and_nested_values(tmp_path):
    rows = [12345, 1.234e-20, {'中文': [None, True, '字']}, [], -76543]
    p = tmp_path / 'array.json'
    p.write_text(json.dumps(rows, ensure_ascii=False))
    for size in (1, 3, 17):
        assert list(array_items(p, size)) == rows


@pytest.mark.parametrize('content', ('[1,]', '[1', '[1]junk', '{}', '[1 2]'))
def test_bad_stream_array_is_rejected(tmp_path, content):
    p = tmp_path / 'bad.json'
    p.write_text(content)
    with pytest.raises((ValueError, json.JSONDecodeError)):
        list(array_items(p, 3))


def test_round_partition_keeps_failure_stop_and_legacy_gaps():
    trades = [dict(pnl=-1., won=False, round=1), dict(pnl=3., won=True, round=2)]
    trades += [dict(pnl=-float(2**i), won=False, round=i+1) for i in range(11)]
    trades += [dict(pnl=-1., won=False, round=1)]
    s = dict(netPnl=sum(t['pnl'] for t in trades), rejections={'bankroll_stop': 1})
    a = legacy_rounds(s, trades)
    assert a['completedPnl'] == 2 and a['failurePnl'] == -2047
    assert a['stopPnl'] == -1 and a['unfinishedPnl'] == 0
    assert a['failures'] == 1 and a['maxChainLosses'] == 11
    assert a['gapPnl'] is None and a['gapHandling'] == 'legacy_no_gap_reset'


def test_patterns_and_existing_follow_keys_keep_their_own_windows():
    source, key = recent_key(dict(group='patterns', rule='EG', minRemaining=30), 'main', 'fixed')
    assert source == 'patterns' and key == 'main|EG|fixed|30|all'
    source, key = recent_key(dict(group='follow', rule='F5', threshold=5, horizon=1, minRemaining=60), 'delay1000', 'martin11')
    assert source == 'follow' and key == '5|1|60|martin11|delay1000|all'


def test_last_failed_chain_is_closed_rather_than_an_unfinished_tail():
    trades = [dict(pnl=-float(2**i), won=False, round=i+1) for i in range(11)]
    s = dict(netPnl=-2047., rejections={})
    a = legacy_rounds(s, trades)
    assert a['failures'] == 1 and a['maxChainLosses'] == 11
    assert a['unfinishedPnl'] == 0 and a['unfinishedLosses'] == 0


def test_fixed_losses_do_not_become_a_martingale_tail():
    trades = [dict(pnl=-1., won=False, round=1)]
    a = legacy_rounds(dict(netPnl=-1., rejections={}), trades, rounds=1)
    assert a['completedPnl'] == -1 and a['completedRounds'] == 1
    assert a['unfinishedPnl'] == 0 and a['unfinishedLosses'] == 0
