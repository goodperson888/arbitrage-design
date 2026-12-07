"""Received-clock Spot moves and an explicitly approximate two-ask response."""
from __future__ import annotations

import math

from ..data_access.alignment import cross_at
from . import SECOND

WINDOWS = (1, 3, 5)
MOVE_BPS = .5
QUOTE_RESPONSE = .005


def quote_probability(book, at):
    rows = [book.at(side, at) for side in ('UP', 'DOWN')]
    if any(row is None for row in rows):
        return None
    asks = [float(row['best_ask']) for row in rows]
    if not all(math.isfinite(p) and 0 < p < 1 for p in asks):
        return None
    return asks[0] / sum(asks), rows


def lag_point(base, window, crosses, times, book):
    """No forward observations, official outcome, or later book is read here."""
    if base is None or base['xSigma'] is None:
        return None, 'missing_current_spot_anchor_sigma'
    at = base['atUs']
    prior = cross_at(crosses, times, at-window*SECOND)
    if (prior is None or prior[0] >= base['spotReceivedUs'] or
            prior[1] >= base['spotSourceUs'] or not math.isfinite(prior[2]) or prior[2] <= 0):
        return None, 'missing_or_nonadvancing_prior_spot'
    previous, current = quote_probability(book, at-window*SECOND), quote_probability(book, at)
    if previous is None or current is None:
        return None, 'missing_prior_or_current_both_books'
    move = 10000*math.log(base['spot']/prior[2])
    sign = 1 if move > 0 else -1 if move < 0 else 0
    quote_move = sign*(current[0]-previous[0])
    mode = ('range' if abs(base['xSigma']) < 1 else
            'trend' if sign*base['xSigma'] > 0 else 'conflict')
    evidence = []
    for when, result in (('prior', previous), ('current', current)):
        for side, row in zip(('UP', 'DOWN'), result[1]):
            evidence.append(dict(when=when, side=side, sourceUs=row['source_us'],
                                 receivedUs=row['received_us'], ask=float(row['best_ask'])))
    return dict(base, window=window, moveBps=move,
                moveSide='UP' if sign > 0 else 'DOWN' if sign < 0 else None,
                quoteUp=current[0], priorQuoteUp=previous[0], signedQuoteMove=quote_move,
                lagging=quote_move <= QUOTE_RESPONSE, mode=mode,
                priorSpot=prior[2], priorSpotReceivedUs=prior[0], priorSpotSourceUs=prior[1],
                actualReceivedLookbackSeconds=(base['spotReceivedUs']-prior[0])/SECOND,
                actualSourceLookbackSeconds=(base['spotSourceUs']-prior[1])/SECOND,
                quoteEvidence=evidence), 'common'
