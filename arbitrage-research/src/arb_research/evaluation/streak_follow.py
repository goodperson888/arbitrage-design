"""One follow entry on the first exact 1/2/3-direction run threshold."""
from .round_cycles import trigger


def streak_follow_trigger(case, rule, source, bars, lag_seconds=1):
    if rule not in ('F1', 'F2', 'F3'):
        raise ValueError('unknown single-entry follow rule')
    threshold_rule = 'F1' if rule == 'F1' else 'R'+rule[1:]
    signal = trigger(case, threshold_rule, source, bars, lag_seconds)
    if signal is None:
        return None
    return {**signal, 'side': signal['referenceSide']}
