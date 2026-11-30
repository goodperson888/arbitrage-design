import pytest

from arb_research.evaluation.round_cycles import CycleAccount
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from tests.test_round_cycles import case, tape, event, SECOND


def signal(c, side):
    return dict(event(c, side), readyUs=c['startUs']+61*SECOND)


def test_loss_doubles_only_on_next_fresh_opportunity_and_can_change_side():
    a = OpportunityMartingaleAccount()
    for i, side, winner in [(0, 'DOWN', 'UP'), (1, None, 'UP'),
                            (2, 'UP', 'DOWN'), (3, None, 'DOWN'),
                            (4, 'DOWN', 'DOWN'), (5, None, 'UP'), (6, 'UP', 'UP')]:
        c = case(i, winner)
        a.process(c, signal(c, side) if side else None, tape(c))
    s = a.finish()
    assert [t['side'] for t in a.ledger] == ['DOWN', 'UP', 'DOWN', 'UP']
    assert [t['budget'] for t in a.ledger] == [1., 2., 4., 1.]
    assert [t['episodeStep'] for t in a.ledger] == [1, 2, 3, 1]
    assert s['firstWinEpisodes'] == 2


def test_no_fill_does_not_escalate_or_reset_and_never_chases_without_signal():
    a = OpportunityMartingaleAccount()
    for i in range(5):
        c = case(i, 'UP')
        a.process(c, signal(c, 'DOWN') if i in (0, 2, 4) else None,
                  tape(c, price=.6 if i == 2 else .4))
    a.finish()
    assert [t['budget'] for t in a.ledger] == [1., 2.]
    assert [t['marketId'] for t in a.ledger] == ['0', '4']


def test_larger_amount_checks_depth_and_keeps_step_after_rejected_depth():
    a = OpportunityMartingaleAccount()
    for i in (0, 2, 4):
        c = case(i)
        # Supply intermediate target to distinguish skipped entry from data gap.
        if i:
            other = case(i-1)
            a.process(other, None, tape(other))
        a.process(c, signal(c, 'DOWN'), tape(c, size=3 if i == 2 else 10000))
    a.finish()
    assert [t['budget'] for t in a.ledger] == [1., 2.]
    assert a.ledger[-1]['marketId'] == '4'


def test_gap_ends_chain_preserves_loss_and_new_opportunity_starts_at_one():
    a = OpportunityMartingaleAccount()
    first = case(0)
    a.process(first, signal(first, 'DOWN'), tape(first))
    # Missing case 1: funding is settled, but no outcome can be imputed there.
    next_case = case(2)
    a.process(next_case, signal(next_case, 'DOWN'), tape(next_case))
    s = a.finish()
    assert [t['budget'] for t in a.ledger] == [1., 1.]
    assert a.episodes[0]['status'] == 'data_gap' and a.episodes[0]['pnl'] < 0
    assert s['gapAbandonedEpisodes'] == 1


def test_pending_result_prevents_using_fresh_signal_and_no_replay_after_release():
    a = OpportunityMartingaleAccount()
    c = case(0, labelAvailableUs=case(3)['startUs'])
    a.process(c, signal(c, 'DOWN'), tape(c))
    for i in (1, 2, 3):
        c = case(i)
        a.process(c, signal(c, 'UP') if i in (1, 2) else None, tape(c))
    a.finish()
    assert len(a.ledger) == 1
    assert a.audit['trigger_ignored_while_busy'] == 2


def test_eleven_losses_close_one_chain_and_next_fresh_opportunity_restarts():
    a = OpportunityMartingaleAccount(capital=5000)
    for i in range(25):
        c = case(i)
        a.process(c, signal(c, 'DOWN') if i % 2 == 0 else None, tape(c))
    s = a.finish()
    assert [t['budget'] for t in a.ledger[:11]] == [float(2**i) for i in range(11)]
    assert a.ledger[11]['budget'] == 1
    assert s['elevenLossEpisodes'] == 1
    assert a.episodes[0]['trades'] == 11


def test_bankroll_stop_is_not_data_end_and_losses_are_retained():
    a = OpportunityMartingaleAccount(capital=2)
    for i in range(3):
        c = case(i)
        a.process(c, signal(c, 'DOWN') if i in (0, 2) else None, tape(c))
    s = a.finish()
    assert s['stopped'] and s['netPnl'] < 0
    assert a.episodes[-1]['status'] == 'bankroll_stop'
    assert s['unfinishedEpisodes'] == 0


def test_fixed_amount_opportunity_engine_reproduces_original_f1():
    a = OpportunityMartingaleAccount('fixed', 100)
    b = CycleAccount('F1', 'fixed', 100)
    for i in range(10):
        c = case(i, 'UP' if i % 3 else 'DOWN')
        sig = signal(c, 'DOWN' if i % 2 else 'UP') if i % 3 != 1 else None
        a.process(c, sig, tape(c)); b.process(c, sig, tape(c))
    new, old = a.finish(), b.finish()
    assert {k: new[k] for k in old} == old
    assert a.cycles == b.cycles
    assert [{k: t[k] for k in old_t} for t, old_t in zip(a.ledger, b.ledger)] == b.ledger


def test_unfinished_chain_preserves_real_losses():
    a = OpportunityMartingaleAccount()
    c = case(0)
    a.process(c, signal(c, 'DOWN'), tape(c))
    s = a.finish()
    assert s['unfinishedEpisodes'] == 1 and s['netPnl'] < 0
    assert a.episodes[0]['endedUs'] >= a.ledger[0]['releaseUs']


@pytest.mark.parametrize('sizing,capital', [('unknown', 100), ('martin11', 0)])
def test_invalid_parameters(sizing, capital):
    with pytest.raises(ValueError):
        OpportunityMartingaleAccount(sizing, capital)
