import gzip
import json

import pytest

from arb_research.evaluation.portfolio import archived_items, correlation, portfolio, shared_depth
from arb_research.execution.budget import buy_budget


def trade(side='UP', price=.4, quantity=1., at=10, release=100, market='m', winner='UP'):
    fee = quantity * .07 * price * (1 - price)
    cost = price * quantity + fee
    return dict(marketId=market, executionUs=at, endUs=90, releaseUs=release,
                side=side, winner=winner, won=side == winner, quantity=quantity,
                fee=fee, cost=cost, pnl=(quantity if side == winner else 0) - cost,
                bookSourceUs=at, bookReceivedUs=at, budget=cost, levels=[[price, 100.]])


def test_complete_sets_and_simultaneous_settlement_are_batched():
    a, b = trade(), trade('DOWN', .45)
    result, curve, pairs = portfolio({'a': [a], 'b': [b]}, 10., 20.)
    expected = 1 - a['cost'] - b['cost']
    assert result['netPnl'] == pytest.approx(expected)
    assert result['maxDrawdown'] == 0
    assert result['maxUnpairedCapitalAtRisk'] == 0
    assert len(curve) == 2 and curve[-1]['lockedCost'] == 0
    assert result['matchedNetPnl'] == pytest.approx(expected)
    assert pairs[0]['concurrent']


def test_unhedged_interval_is_included_in_equity_floor():
    a, b = trade(), trade('DOWN', .45, at=20)
    result, _, _ = portfolio({'a': [a], 'b': [b]}, 10., 20.)
    assert result['maxUnpairedCapitalAtRisk'] == pytest.approx(a['cost'])
    assert result['maxEquityFloorDrawdown'] == pytest.approx(a['cost'])


def test_same_money_and_opposite_sides_do_not_make_equal_shares():
    a, b = trade(quantity=2), trade('DOWN', .45)
    result, _, _ = portfolio({'a': [a], 'b': [b]}, 10., 20.)
    paired = 1 - a['cost'] / 2 - b['cost']
    assert result['matchedQuantity'] == 1
    assert result['matchedNetPnl'] == pytest.approx(paired)
    assert result['oppositeResidualNetPnl'] == pytest.approx(result['netPnl'] - paired)
    assert result['maxUnpairedCapitalAtRisk'] > 0


def test_different_markets_cannot_offset_guaranteed_payout():
    a, b = trade(), trade('DOWN', .45, market='different')
    result, _, _ = portfolio({'a': [a], 'b': [b]}, 10., 20.)
    assert result['matchedQuantity'] == 0 and result['oppositeMarkets'] == 0
    assert result['maxUnpairedCapitalAtRisk'] == pytest.approx(a['cost'] + b['cost'])


def test_shared_snapshot_depth_is_audited_instead_of_duplicated():
    budget, levels = 1., [[.4, 3.]]
    fill = buy_budget(levels, budget)
    a = {**trade(quantity=fill['quantity']), 'levels': levels, 'budget': budget}
    assert shared_depth({'a': [a], 'b': [dict(a)]})['conflictingOrders'] == 1
    b = dict(a, side='DOWN')
    assert shared_depth({'a': [a], 'b': [b]})['conflictingOrders'] == 0


def test_same_quantity_with_changed_cost_is_still_a_depth_conflict():
    levels = [[.4001, 100.]]
    a = dict(trade(), levels=levels, budget=.42)
    b = dict(trade(price=.4001), levels=levels, budget=.42)
    assert buy_budget(levels, .42)['quantity'] == a['quantity']
    assert shared_depth({'a': [a], 'b': [b]})['conflictingOrders'] == 1


def test_up_down_attribution_reconciles_accounts_with_unequal_stakes():
    a = [trade(quantity=2), trade('DOWN', .3, market='m2')]
    b = [trade('DOWN', .45)]
    result, _, _ = portfolio({'a': a, 'b': b})
    up, down = result['bySide']['UP'], result['bySide']['DOWN']
    assert (up['n'], down['n'], up['wins'], down['wins']) == (1, 2, 1, 0)
    assert down['winRate'] == 0
    for field in ('n', 'wins', 'fees', 'spent', 'netPnl'):
        assert up[field] + down[field] == pytest.approx(result[field])


def test_independent_banks_cannot_borrow_idle_other_leg_cash():
    a = trade(quantity=100)
    with pytest.raises(ValueError, match='allocated capital'):
        portfolio({'a': [a], 'b': []}, 10., 100.)
    with pytest.raises(ValueError, match='starting capital'):
        portfolio({'a': [], 'b': []}, 10., 10.)


def test_empty_and_idle_capital_have_zero_returns():
    result, curve, pairs = portfolio({'a': [], 'b': []})
    assert result['netPnl'] == result['maxDrawdown'] == 0
    assert not curve and not pairs and result['minimumFreeCash'] == 4094


def test_archive_streams_unicode_across_tiny_chunks(tmp_path):
    path = tmp_path / 'ledger.json.gz'
    data = {'忽略': [dict(message='中文', x=12345)] * 100, '选中': [dict(n=7)], '尾': []}
    with gzip.open(path, 'wt', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False)
    assert dict(archived_items(path, {'选中'}, 7)) == {'选中': data['选中']}


def test_corrupt_archive_and_trade_are_rejected(tmp_path):
    path = tmp_path / 'broken.json'
    path.write_text('{"x": [1,', encoding='utf-8')
    with pytest.raises(json.JSONDecodeError):
        list(archived_items(path, {'x'}, 3))
    with pytest.raises(ValueError, match='payoff'):
        portfolio({'a': [dict(trade(), pnl=99.)]})


def test_correlation_keeps_zero_exposure_markets():
    assert correlation([1, 0, -1], [-1, 0, 1]) == pytest.approx(-1)
    assert correlation([0, 0], [1, 2]) is None
    assert correlation([], []) is None
