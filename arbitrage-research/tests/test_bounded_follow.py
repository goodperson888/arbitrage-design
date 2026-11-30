import pytest

from arb_research.evaluation.bounded_follow import BoundedFollowAccount
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from tests.test_round_cycles import case, tape, event, SECOND


@pytest.mark.parametrize('sizing', ['fixed', 'martin11'])
def test_one_market_window_reproduces_old_account(sizing):
    new = BoundedFollowAccount(1, sizing)
    old = OpportunityMartingaleAccount(sizing)
    for i in range(14):
        c = case(i, 'DOWN' if i % 3 == 0 else 'UP')
        signal = event(c, 'UP' if i % 2 == 0 else 'DOWN') if i % 3 != 1 else None
        t = tape(c, price=.6 if i == 5 else .4)
        new.process(c, signal, t)
        old.process(c, signal, t)
    ns, os = new.finish(), old.finish()
    assert {k: ns[k] for k in os} == os
    assert new.cycles == old.cycles and new.episodes == old.episodes
    assert len(new.ledger) == len(old.ledger)
    for n, o in zip(new.ledger, old.ledger):
        assert {k: n[k] for k in o} == o


def test_fixed_direction_until_win_then_no_more_entries_in_window():
    a = BoundedFollowAccount(5)
    for i, winner in enumerate(['UP', 'UP', 'DOWN', 'DOWN', 'DOWN']):
        c = case(i, winner)
        a.process(c, event(c, 'DOWN') if i == 0 else None, tape(c))
    a.finish()
    assert [t['side'] for t in a.ledger] == ['DOWN'] * 3
    assert [t['budget'] for t in a.ledger] == [1., 2., 4.]
    assert a.windows[0]['status'] == 'first_win'


def test_horizon_counts_markets_not_only_fills_and_carries_stake_to_new_signal():
    a = BoundedFollowAccount(2)
    for i in range(5):
        c = case(i)
        signal = event(c, 'DOWN') if i in (0, 3) else None
        a.process(c, signal, tape(c, price=.6 if i in (1, 4) else .4))
    a.finish()
    assert [t['marketId'] for t in a.ledger] == ['0', '3']
    assert [t['budget'] for t in a.ledger] == [1., 2.]
    assert a.windows[0]['status'] == 'horizon_end'
    assert a.episodes[0]['losses'] == 2


def test_busy_trigger_does_not_change_window_side():
    a = BoundedFollowAccount(3)
    for i in range(4):
        c = case(i)
        a.process(c, event(c, 'DOWN' if i == 0 else 'UP'), tape(c))
    a.finish()
    assert [t['side'] for t in a.ledger[:3]] == ['DOWN'] * 3
    assert a.audit['trigger_ignored_while_busy'] >= 2


def test_late_official_result_does_not_extend_window_or_use_unsettled_outcome():
    a = BoundedFollowAccount(2)
    for i in range(5):
        c = case(i, labelAvailableUs=case(4)['startUs'] if i == 0 else case(i)['labelAvailableUs'])
        a.process(c, event(c, 'DOWN') if i == 0 else None, tape(c))
    a.finish()
    assert len(a.ledger) == 1
    assert a.windows[0]['status'] == 'horizon_end'


def test_gap_closes_both_window_and_episode_without_erasing_losses():
    a = BoundedFollowAccount(5)
    for i in [0, 2, 3]:
        c = case(i)
        a.process(c, event(c, 'DOWN') if i in (0, 2) else None, tape(c))
    s = a.finish()
    assert [t['budget'] for t in a.ledger] == [1., 1., 2.]
    assert a.windows[0]['status'] == a.episodes[0]['status'] == 'data_gap'
    assert s['netPnl'] < 0 and a.episodes[0]['pnl'] < 0


def test_eleven_order_failure_cannot_be_hidden_by_short_windows():
    a = BoundedFollowAccount(5, capital=5000.)
    for i in range(20):
        c = case(i)
        # The sixth market lets the final trade settle before the next signal.
        a.process(c, event(c, 'DOWN') if i % 6 == 0 else None, tape(c))
    s = a.finish()
    assert s['elevenLossEpisodes'] >= 1
    assert a.episodes[0]['losses'] == 11
    assert any(w['status'] == 'eleven_losses' for w in a.windows)


def test_bankroll_stop_retains_losses_and_is_not_unfinished():
    a = BoundedFollowAccount(5, capital=2.)
    for i in range(3):
        c = case(i)
        a.process(c, event(c, 'DOWN') if i == 0 else None, tape(c))
    s = a.finish()
    assert s['stopped'] and s['netPnl'] < 0
    assert a.episodes[-1]['status'] == a.windows[-1]['status'] == 'bankroll_stop'
    assert s['unfinishedEpisodes'] == 0


@pytest.mark.parametrize('horizon', [0, 6, 1.5, True])
def test_invalid_horizon(horizon):
    with pytest.raises(ValueError):
        BoundedFollowAccount(horizon)
