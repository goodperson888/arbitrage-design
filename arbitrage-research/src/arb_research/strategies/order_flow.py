"""Precommitted order-flow rules; outcomes are never an input."""
RULES = ('quote_all', 'quote_common', 'flow_follow', 'flow_reverse', 'ask_thin',
         'quote_flow', 'flow_thin', 'quote_flow_thin', 'flow_depletion')


def side(value, threshold):
    if value is None or abs(value) < threshold:
        return None
    return 'UP' if value > 0 else 'DOWN'


def select_signal(rule, point):
    if rule not in RULES:
        raise ValueError('unknown M07 rule')
    if point is None or (rule != 'quote_all' and not point['flowCount']):
        return None
    q = side(point['quoteMove'], .005)
    f = side(point['flowImbalance'], .6) if point['flowTotal'] >= 10 else None
    h = side(point['thinImbalance'], .25)
    chosen = None
    if rule in ('quote_all', 'quote_common'):
        chosen = q
    elif rule == 'flow_follow':
        chosen = f
    elif rule == 'flow_reverse' and f:
        chosen = 'DOWN' if f == 'UP' else 'UP'
    elif rule == 'ask_thin':
        chosen = h
    elif rule == 'quote_flow' and q == f:
        chosen = f
    elif rule == 'flow_thin' and f == h:
        chosen = f
    elif rule == 'quote_flow_thin' and q == f == h:
        chosen = f
    elif rule == 'flow_depletion' and f:
        e = point['depletion'+f]
        chosen = f if e is not None and e >= .25 else None
    return dict(side=chosen, readyUs=point['atUs'], referenceSide=chosen) if chosen else None
