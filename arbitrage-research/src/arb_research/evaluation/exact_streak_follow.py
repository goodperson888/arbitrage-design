"""T082: one follow signal at an uncapped exact closed-round threshold."""
from .cycle_extensions import extended_trigger


def exact_streak_follow_trigger(case, rule, source, bars, official, lag_seconds=1):
    if rule not in ('F1', 'F2', 'F3', 'F4', 'F5', 'F6'):
        raise ValueError('unknown exact single-entry follow rule')
    threshold_rule = 'F1' if rule == 'F1' else 'R'+rule[1:]
    signal = extended_trigger(case, threshold_rule, source, bars, official, lag_seconds)
    if signal is None:
        return None
    return {**signal, 'side': signal['referenceSide']}
