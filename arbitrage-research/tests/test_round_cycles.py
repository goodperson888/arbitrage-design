import json

import pytest

from arb_research.evaluation.round_cycles import SECOND, ROUND, BookTape, CycleAccount, trigger

START = 1_800_000_000_000_000


def case(i, winner='UP', **changes):
    start = START+i*ROUND
    return dict({'marketId': str(i), 'startUs': start, 'endUs': start+ROUND,
                 'day': '2027-01-15', 'split': 'train', 'winner': winner,
                 'labelAvailableUs': start+ROUND+SECOND,
                 'runLength': 2, 'previousWinner': 'UP',
                 'historyAvailabilityUs': [start]*5,
                 'proxyPreviousSide': 'UP', 'proxyRunLengthCapped5': 2}, **changes)


def tape(c, price=.4, size=10000, both=True):
    rows = []
    for s in ('UP', 'DOWN') if both else ('DOWN',):
        for sec in (0, .3, 60, 60.3, 120, 120.3):
            at = c['startUs']+int(sec*SECOND)
            rows.append({'outcome': s, 'source_us': at, 'received_us': at,
                         'best_ask': str(price), 'asks_json': json.dumps([[price, size]])})
    return BookTape(rows)


def event(c, side='DOWN'):
    return {'side': side, 'readyUs': c['startUs']+SECOND, 'referenceSide': 'UP',
            'marketId': c['marketId'], 'source': 'binance_closed'}


def test_threshold_requires_first_reach_and_opposite_observed_boundary():
    c = case(0)
    bars = {c['startUs']-3*ROUND: {'open': 10, 'close': 9}}
    assert trigger(c, 'R2', 'binance_closed', bars)['side'] == 'DOWN'
    assert trigger(dict(c, proxyRunLengthCapped5=3), 'R2', 'binance_closed', bars) is None
    assert trigger(c, 'R2', 'binance_closed', {}) is None
    assert trigger(c, 'R2', 'binance_closed', {next(iter(bars)): {'open': 10, 'close': 10}}) is None


def test_official_trigger_needs_boundary_result_and_all_arrival_times():
    c = case(0, historyAvailabilityUs=[START+SECOND, START+2*SECOND, START+310*SECOND, START, START])
    assert trigger(c, 'R2', 'official', {})['readyUs'] == START+310*SECOND
    assert trigger(dict(c, historyAvailabilityUs=[START, START, None, START, START]), 'R2', 'official', {}) is None
    f = case(0, runLength=1, previousWinner='DOWN')
    assert trigger(f, 'F1', 'official', {})['side'] == 'DOWN'


def test_reversal_side_stays_fixed_until_official_first_win_then_waits_new_event():
    account = CycleAccount('R2')
    for i, winner in enumerate(('UP', 'UP', 'DOWN', 'DOWN')):
        c = case(i, winner)
        signal = event(c, 'DOWN' if i == 0 else 'UP')
        account.process(c, signal, tape(c))
    summary = account.finish()
    assert [t['side'] for t in account.ledger] == ['DOWN']*3
    assert summary['firstWinCycles'] == 1 and summary['cyclesStarted'] == 1
    assert summary['audit']['trigger_ignored_while_busy'] == 3
    assert account.cycles[0]['trades'] == 3


def test_only_new_event_after_cycle_closes_can_start_again():
    account = CycleAccount('R2')
    for i, winner in enumerate(('DOWN', 'UP', 'DOWN')):
        c = case(i, winner)
        account.process(c, event(c) if i in (0, 2) else None, tape(c))
    s = account.finish()
    assert s['n'] == s['firstWinCycles'] == s['cyclesStarted'] == 2


def test_martingale_resizes_depth_and_skipped_fills_do_not_raise_step():
    account = CycleAccount('R2', 'martin11', 2047)
    for i in range(3):
        c = case(i, 'DOWN' if i == 2 else 'UP')
        account.process(c, event(c) if i == 0 else None, tape(c, size=3 if i == 1 else 10000))
    s = account.finish()
    assert [t['budget'] for t in account.ledger] == [1., 2.]
    assert [t['round'] for t in account.ledger] == [1, 2]
    assert s['audit']['decision_insufficient_budget_depth_seconds'] > 0


def test_future_official_result_cannot_close_or_double_cycle_early():
    account = CycleAccount('R2', 'martin11', 2047)
    first = case(0, labelAvailableUs=START+4*ROUND)
    account.process(first, event(first), tape(first))
    for i in (1, 2):
        c = case(i)
        account.process(c, None, tape(c))
    assert account.ledger == []
    assert account.pending['budget'] == 1
    account.finish()
    assert len(account.ledger) == 1


def test_eleven_losses_ends_martingale_cycle_without_automatic_retrigger():
    account = CycleAccount('R2', 'martin11', 2047)
    for i in range(13):
        c = case(i)
        account.process(c, event(c) if i == 0 else None, tape(c))
    s = account.finish()
    assert [t['budget'] for t in account.ledger] == [float(2**i) for i in range(11)]
    assert s['elevenLossCycles'] == 1 and s['n'] == 11
    assert s['endingCapital'] >= 0


def test_win_does_not_guarantee_whole_martingale_cycle_profit():
    account = CycleAccount('R2', 'martin11', 2047)
    for i in range(8):
        c = case(i, 'DOWN' if i == 7 else 'UP')
        account.process(c, event(c) if i == 0 else None, tape(c, price=.49))
    s = account.finish()
    assert s['firstWinCycles'] == s['negativeWinningCycles'] == 1
    assert s['netPnl'] < 0


def test_first_flip_once_does_not_chase_after_loss_or_unfilled_market():
    for price, expected in ((.4, 1), (.6, 0), (.5, 0)):
        account = CycleAccount('F1')
        for i in range(2):
            c = case(i)
            account.process(c, event(c) if i == 0 else None, tape(c, price=price))
        s = account.finish()
        assert s['n'] == expected and s['cyclesStarted'] == 1
        assert account.cycle is None


def test_data_gap_abandons_losing_round_and_does_not_invent_a_win():
    account = CycleAccount('R2', 'martin11', 2047)
    first = case(0)
    account.process(first, event(first), tape(first))
    later = case(3)
    account.process(later, None, tape(later))
    s = account.finish()
    assert s['n'] == s['gapAbandonedCycles'] == 1
    assert account.cycles[0]['status'] == 'data_gap'


def test_failed_execution_is_not_retried_with_later_better_books():
    c = case(0)
    rows = []
    for sec, price in ((0, .4), (1.3, .6), (60, .4), (60.3, .4)):
        at = c['startUs']+int(sec*SECOND)
        rows.append({'outcome': 'DOWN', 'source_us': at, 'received_us': at,
                     'best_ask': str(price), 'asks_json': json.dumps([[price, 1000]])})
    account = CycleAccount('R2')
    account.process(c, event(c), BookTape(rows))
    s = account.finish()
    assert s['n'] == 0 and s['audit']['submitted'] == 1
    assert s['audit']['execution_insufficient_budget_depth'] == 1


def test_small_bankroll_stops_instead_of_borrowing():
    account = CycleAccount('R2', 'martin11', 3.)
    for i in range(3):
        c = case(i)
        account.process(c, event(c) if i == 0 else None, tape(c))
    s = account.finish()
    assert s['n'] == 2 and s['stopped'] and s['endingCapital'] >= 0


def test_one_shot_does_not_implicitly_apply_martingale():
    with pytest.raises(ValueError):
        CycleAccount('F1', 'martin11', 2047)
