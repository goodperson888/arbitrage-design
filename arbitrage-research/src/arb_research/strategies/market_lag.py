"""Four frozen M08 hypotheses, evaluated on exactly the same features."""
from ..features.market_lag import MOVE_BPS

RULES = ('follow', 'reverse', 'lag_follow', 'state_switch')


def select_signal(rule, point):
    if rule not in RULES:
        raise ValueError('unknown M08 rule')
    if point is None or abs(point['moveBps']) < MOVE_BPS or point['moveSide'] is None:
        return None
    recent = point['moveSide']
    opposite = 'DOWN' if recent == 'UP' else 'UP'
    if rule == 'lag_follow' and not point['lagging']:
        return None
    if rule == 'state_switch' and point['mode'] == 'conflict':
        return None
    side = (opposite if rule == 'reverse' or
            (rule == 'state_switch' and point['mode'] == 'range') else recent)
    return dict(side=side, referenceSide=recent, readyUs=point['atUs'], source='received_spot')
