import pytest

from arb_research.evaluation.participation import joint_participation


def trade(market, side='UP', winner='UP', **extra):
    return dict(marketId=market, side=side, winner=winner, won=side == winner,
                executionUs=10, releaseUs=100, **extra)


def test_joint_results_exclude_abstentions_and_cover_each_leg():
    a = [trade('opposite'), trade('both_win'), trade('both_lose', winner='DOWN'), trade('only_a')]
    b = [trade('opposite', 'DOWN'), trade('both_win'), trade('both_lose', winner='DOWN'),
         trade('only_b', winner='DOWN')]
    r = joint_participation(a, b, ['opposite', 'both_win', 'both_lose', 'only_a', 'only_b', 'neither'])
    assert (r['coveredMarkets'], r['tradedMarkets'], r['orders']) == (6, 5, 8)
    assert (r['legAMarkets'], r['legBMarkets'], r['bothTradedMarkets']) == (4, 4, 3)
    assert (r['onlyAMarkets'], r['onlyBMarkets'], r['neitherMarkets']) == (1, 1, 1)
    assert (r['bothWonMarkets'], r['bothLostMarkets'], r['aWonBLostMarkets'], r['aLostBWonMarkets']) == (1, 1, 1, 0)
    assert (r['legAWins'], r['legALosses'], r['legBWins'], r['legBLosses']) == (3, 1, 1, 3)
    assert (r['onlyAWins'], r['onlyALosses'], r['onlyBWins'], r['onlyBLosses']) == (1, 0, 0, 1)


def test_swapping_legs_swaps_attribution_but_preserves_joint_outcomes():
    a, b = [trade('common'), trade('only_a')], [trade('common', 'DOWN')]
    ab = joint_participation(a, b, ['common', 'only_a'])
    ba = joint_participation(b, a, ['common', 'only_a'])
    assert ab['aWonBLostMarkets'] == ba['aLostBWonMarkets'] == 1
    assert ab['onlyAMarkets'] == ba['onlyBMarkets'] == 1
    for key in ('bothWonMarkets', 'bothLostMarkets', 'tradedMarkets', 'orders', 'oppositeMarkets'):
        assert ab[key] == ba[key]


def test_empty_accounts_count_only_observed_universe_as_idle():
    r = joint_participation([], [], ['idle'])
    assert r['neitherMarkets'] == 1
    assert all(value == 0 for key, value in r.items() if key not in ('coveredMarkets', 'neitherMarkets'))


@pytest.mark.parametrize('a,b,universe,error', [
    ([trade('m'), trade('m')], [], ['m'], 'twice'),
    ([trade('m')], [], [], 'coverage'),
    ([dict(trade('m'), won=False)], [], ['m'], 'win flag'),
    ([trade('m')], [trade('m', winner='DOWN')], ['m'], 'official outcome'),
    ([trade('m')], [dict(trade('m'), executionUs=100)], ['m'], 'overlap'),
    ([dict(trade('m'), winner='VOID')], [], ['m'], 'binary'),
])
def test_corrupt_or_unmatched_inputs_are_rejected(a, b, universe, error):
    with pytest.raises(ValueError, match=error):
        joint_participation(a, b, universe)
