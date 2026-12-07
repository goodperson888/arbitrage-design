"""Causal reported trade flow and visible ask-only features; no bid inference."""
from bisect import bisect_right
from collections import Counter
import json
import math

from . import SECOND

WINDOWS = (1, 3, 5)
SIDES = ('UP', 'DOWN')


class TradeTape:
    def __init__(self, rows):
        self.audit, self.rows = Counter(raw=len(rows)), []
        seen, semantic = set(), set()
        for r in sorted(rows, key=lambda x: (x['received_us'], x['source_us'], x['event_id'])):
            if r['event_id'] in seen:
                self.audit['duplicate_event_id'] += 1
                continue
            seen.add(r['event_id'])
            key = tuple(r[k] for k in ('source_us', 'outcome', 'side', 'price', 'size'))
            self.audit['same_values_distinct_ids'] += key in semantic
            semantic.add(key)
            p, q = float(r['price']), float(r['size'])
            if r['source_us'] > r['received_us']:
                self.audit['source_ahead_at_receipt'] += 1
            elif r['received_us'] - r['source_us'] > 2*SECOND:
                self.audit['late_over_2s'] += 1
            elif (r['outcome'] not in SIDES or r['side'] not in ('BUY', 'SELL') or
                  not math.isfinite(p) or not math.isfinite(q) or not 0 < p < 1 or q <= 0):
                self.audit['invalid_value'] += 1
            else:
                self.rows.append(r)
                self.audit['valid'] += 1
        self.times = [r['received_us'] for r in self.rows]

    def window(self, at, seconds, start):
        lo = max(start, at-seconds*SECOND)
        rows = [r for r in self.rows[bisect_right(self.times, lo):bisect_right(self.times, at)]
                if lo < r['source_us'] <= at]
        u = sum(float(r['size']) for r in rows if (r['outcome'] == 'UP') == (r['side'] == 'BUY'))
        d = sum(float(r['size']) for r in rows if (r['outcome'] == 'DOWN') == (r['side'] == 'BUY'))
        return dict(flowCount=len(rows), flowUp=u, flowDown=d, flowTotal=u+d,
                    flowImbalance=(u-d)/(u+d) if u+d else None,
                    flowEventIds=[r['event_id'] for r in rows],
                    flowMinSourceUs=min((r['source_us'] for r in rows), default=None),
                    flowMaxSourceUs=max((r['source_us'] for r in rows), default=None),
                    flowMinReceivedUs=min((r['received_us'] for r in rows), default=None),
                    flowMaxReceivedUs=max((r['received_us'] for r in rows), default=None))


def visible_levels(row):
    levels = sorted((float(p), float(q)) for p, q in json.loads(row['asks_json']))
    if (not levels or any(not math.isfinite(p) or not math.isfinite(q) or not 0 < p < 1 or q <= 0
                          for p, q in levels) or abs(levels[0][0]-float(row['best_ask'])) > 1e-8):
        return None
    return levels


def depth(levels, cap):
    if levels is None or levels[-1][0] < cap-1e-8:
        return None  # The cache does not establish depth beyond its last retained level.
    return sum(q for p, q in levels if p <= cap+1e-8)


def flow_point(case, at, window, book, trades):
    evidence, levels, quotes, quantities = [], {}, {}, {}
    for when, time in (('prior', at-window*SECOND), ('current', at)):
        pair = []
        for side in SIDES:
            row = book.at(side, time)
            if row is None:
                return None, 'missing_prior_or_current_books'
            ls = visible_levels(row)
            if ls is None:
                return None, 'invalid_visible_asks'
            ask = float(row['best_ask'])
            cap = min(.99, ask+.03)
            quantity = depth(ls, cap)
            if quantity is None or quantity <= 0:
                return None, 'incomplete_three_cent_band'
            levels[(when, side)] = ls
            quantities[(when, side)] = quantity
            pair.append(ask)
            evidence.append(dict(when=when, side=side, sourceUs=row['source_us'],
                receivedUs=row['received_us'], ask=ask, bandCap=cap, depthShares=quantity))
        quotes[when] = pair[0]/sum(pair)
    if any(c['sourceUs'] < p['sourceUs'] or c['receivedUs'] < p['receivedUs']
           for p, c in zip(evidence[:2], evidence[2:])):
        return None, 'book_source_time_regression'
    depletions = {}
    for side, prior in zip(SIDES, evidence[:2]):
        old = quantities[('prior', side)]
        current = levels[('current', side)]
        now = depth(current, prior['bandCap']) if current[0][0] <= prior['bandCap']+1e-8 else None
        depletions['depletion'+side] = (old-now)/old if now is not None else None
    up, down = (quantities[('current', s)] for s in SIDES)
    point = dict(atUs=at, remaining=(case['endUs']-at)/SECOND, window=window,
        quoteUp=quotes['current'], priorQuoteUp=quotes['prior'],
        quoteMove=quotes['current']-quotes['prior'], thinImbalance=(down-up)/(up+down),
        bookEvidence=evidence, **depletions, **trades.window(at, window, case['startUs']),
        spot=None, anchor=None, spotReceivedUs=None, spotSourceUs=None,
        indicatorEndUs=None, indicatorAvailableUs=None)
    return point, 'common' if point['flowCount'] else 'books_without_valid_flow'
