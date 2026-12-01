"""Count jointly traded binary markets without treating abstention as a loss."""


def joint_participation(leg_a, leg_b, market_ids):
    universe = set(market_ids)

    def index(trades):
        result = {}
        for trade in trades:
            market = trade['marketId']
            if market in result:
                raise ValueError('one leg traded a market twice')
            if market not in universe:
                raise ValueError('traded market absent from coverage')
            if trade['side'] not in ('UP', 'DOWN') or trade['winner'] not in ('UP', 'DOWN'):
                raise ValueError('expected settled binary outcome')
            if trade['won'] != (trade['side'] == trade['winner']):
                raise ValueError('win flag disagrees with official outcome')
            result[market] = trade
        return result

    a, b = index(leg_a), index(leg_b)
    common = a.keys() & b.keys()
    only_a, only_b = a.keys() - b.keys(), b.keys() - a.keys()
    counts = dict(coveredMarkets=len(universe), tradedMarkets=len(a.keys() | b.keys()),
                  orders=len(a) + len(b), legAMarkets=len(a), legBMarkets=len(b),
                  bothTradedMarkets=len(common), onlyAMarkets=len(only_a), onlyBMarkets=len(only_b),
                  neitherMarkets=len(universe - a.keys() - b.keys()),
                  bothWonMarkets=0, bothLostMarkets=0, aWonBLostMarkets=0, aLostBWonMarkets=0,
                  oppositeMarkets=0, sameSideMarkets=0,
                  legAWins=sum(t['won'] for t in a.values()), legBWins=sum(t['won'] for t in b.values()),
                  onlyAWins=sum(a[m]['won'] for m in only_a), onlyBWins=sum(b[m]['won'] for m in only_b))
    for market in common:
        left, right = a[market], b[market]
        if left['winner'] != right['winner']:
            raise ValueError('legs disagree on official outcome')
        if not max(left['executionUs'], right['executionUs']) < min(left['releaseUs'], right['releaseUs']):
            raise ValueError('shared market positions did not overlap')
        outcome = ('bothWonMarkets' if left['won'] and right['won'] else
                   'bothLostMarkets' if not left['won'] and not right['won'] else
                   'aWonBLostMarkets' if left['won'] else 'aLostBWonMarkets')
        counts[outcome] += 1
        counts['sameSideMarkets' if left['side'] == right['side'] else 'oppositeMarkets'] += 1
    counts['legALosses'] = len(a) - counts['legAWins']
    counts['legBLosses'] = len(b) - counts['legBWins']
    counts['onlyALosses'] = len(only_a) - counts['onlyAWins']
    counts['onlyBLosses'] = len(only_b) - counts['onlyBWins']
    assert counts['bothWonMarkets'] + counts['bothLostMarkets'] == counts['sameSideMarkets']
    assert counts['aWonBLostMarkets'] + counts['aLostBWonMarkets'] == counts['oppositeMarkets']
    return counts
