import json

import pytest

from arb_research.evaluation.entry_deadline import EntryDeadlineBookTape
from arb_research.evaluation.opportunity_martingale import OpportunityMartingaleAccount
from arb_research.evaluation.round_cycles import BookTape, SECOND
from tests.test_round_cycles import case


def rows_at(c, seconds):
    return [dict(outcome='UP', source_us=c['startUs']+int(s*SECOND),
                 received_us=c['startUs']+int(s*SECOND), best_ask='.4',
                 asks_json=json.dumps([[.4, 10000]])) for s in seconds]


def test_zero_cutoff_reproduces_original_fill_and_audit():
    c = case(0)
    rows = rows_at(c, [275, 275.3])
    assert EntryDeadlineBookTape(rows).order(c, 'UP', c['startUs'], 1., 300) == BookTape(rows).order(c, 'UP', c['startUs'], 1., 300)


@pytest.mark.parametrize('cutoff', (30, 60))
def test_first_eligible_quote_at_or_inside_cutoff_is_not_submitted(cutoff):
    c = case(0)
    at = 300-cutoff
    tape = EntryDeadlineBookTape(rows_at(c, [at, at+.3, at+1]), cutoff)
    fill, audit = tape.order(c, 'UP', c['startUs'], 1., 300)
    assert fill is None and audit.get('submitted', 0) == 0


@pytest.mark.parametrize('cutoff', (30, 60))
def test_eligible_fill_keeps_original_market_end_and_remaining(cutoff):
    c = case(0)
    original = dict(c)
    sec = 299-cutoff
    tape = EntryDeadlineBookTape(rows_at(c, [sec, sec+.3]), cutoff)
    fill, _ = tape.order(c, 'UP', c['startUs'], 1., 300)
    assert fill['executionUs'] < c['endUs']-cutoff*SECOND
    assert fill['remaining'] == cutoff+1
    assert fill['endUs'] == c['endUs']
    assert c == original


@pytest.mark.parametrize('cutoff', (30, 60))
def test_execution_exactly_at_deadline_rejects_earlier_decision(cutoff):
    c = case(0)
    sec = 299-cutoff
    tape = EntryDeadlineBookTape(rows_at(c, [sec, sec+1]), cutoff)
    fill, audit = tape.order(c, 'UP', c['startUs'], 1., 1000)
    assert fill is None and audit['submitted'] == 1


def test_settlement_release_stays_at_real_market_end_plus_sixty_seconds():
    c = case(0)
    a = OpportunityMartingaleAccount('fixed', 2047.)
    signal = dict(side='UP', referenceSide='UP', readyUs=c['startUs'])
    a.process(c, signal, EntryDeadlineBookTape(rows_at(c, [239, 239.3]), 60))
    a.finish()
    assert a.ledger[0]['endUs'] == c['endUs']
    assert a.ledger[0]['releaseUs'] == c['endUs']+60*SECOND


def test_cutoff_no_fill_preserves_loss_step_for_next_new_signal():
    a = OpportunityMartingaleAccount('martin11', 2047.)
    for i, seconds, winner in ((0, [100, 100.3], 'DOWN'), (1, [280, 280.3], 'UP'),
                               (2, [100, 100.3], 'UP')):
        c = case(i, winner)
        signal = dict(side='UP', referenceSide='UP', readyUs=c['startUs']+61*SECOND)
        a.process(c, signal, EntryDeadlineBookTape(rows_at(c, seconds), 30))
    a.finish()
    assert [t['marketId'] for t in a.ledger] == ['0', '2']
    assert [t['budget'] for t in a.ledger] == [1., 2.]


@pytest.mark.parametrize('cutoff', (-1, 300, 1.5, True))
def test_invalid_cutoff_is_rejected(cutoff):
    with pytest.raises(ValueError):
        EntryDeadlineBookTape([], cutoff)
