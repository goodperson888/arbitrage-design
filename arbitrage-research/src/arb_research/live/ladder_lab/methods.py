"""Capture the base 300ms batch's pre-account signals, not its fills or eligibility."""
from decimal import Decimal as D

from ..candidates.new_methods_features import SECOND, books_at
from ..entry_motion import AskTrail, motion


def baseline(manager):
    for d in getattr(manager, 'definitions', ()):
        if (d.get('catalog') == 'new-methods-v1' and d.get('executionDelayMs') == 300
                and not d.get('executionProfile') and not d.get('retryPolicy')):
            return manager.engines.get(d['batchId'])
    return None


def response(value):
    if value is None:
        return None
    # Same sign convention and lag threshold as T094, relative to Spot, not the bet.
    return 0 if value <= .005 else 1 if value < .03 else 2


RESPONSES = ('未跟随或反向', '初步跟随', '明显跟随')


class MethodCapture:
    def __init__(self, manager):
        self.manager = manager
        self.engine = baseline(manager)
        self.key = None
        self.since = 0
        self.schedule = {}
        if self.engine:
            for rule, spec in self.engine.specs.items():
                offset = (spec.get('signalLagSeconds', 1) if spec['family']=='T092' else
                          300-spec['checkpoint']+spec.get('checkpointOffsetSeconds', 1))
                self.schedule.setdefault(offset, []).append(rule)

    def record(self, row):
        engine = self.engine
        if not engine:
            return None
        errors = self.manager.errors
        if engine.failure or engine.batch_id in errors or 'new-method-features' in errors:
            self.key = None
            row['methods'] = None
            return None
        row['methods'] = engine.fingerprint
        m, now = row['m'], row['t']
        key = (m and m['marketId'], row['generation'])
        if not m or not row['synced']:
            self.key = None
            return None
        if self.key != key or row['gap']:
            self.key, self.since = key, now
        if not row['grid']:
            return None
        offset = (now-m['startUs'])//SECOND
        rules = self.schedule.get(offset)
        if not rules:
            return None
        cp = m['startUs']+offset*SECOND
        signals = {}
        for rule in rules:
            p = engine.probes.get(rule)
            if not p or p['checkpointUs'] != cp or not p['side']:
                continue
            features = p['features']
            cap = min(D(str(features.get('priceCap','.50'))), D('.50').next_minus())
            point = features.get('point') or {}
            signals[rule] = [p['side'], str(cap), response(point.get('signedQuoteMove'))]
        if not signals:
            return None
        event = row['methodEvent'] = dict(at=cp, signals=signals)
        if offset == 1:  # T092 freezes direction only. Its executable quote may arrive later.
            return None
        snapshot = self.manager.feature_snapshot
        current = books_at(snapshot, m, cp)
        # One as-of book per side per checkpoint, never one per strategy.
        event['books'] = {}
        event['moves'] = {}
        for side, book in current.items():
            asks = book['asks']
            event['books'][side] = dict(sourceUs=book['sourceUs'], receivedUs=book['receivedUs'],
                asks=[level for level in asks if D(level[0]) < D('.50')] or asks[:1])
            event['moves'][side] = {}
        for seconds in (1,3,5):
            prior = cp-seconds*SECOND
            previous = books_at(snapshot, m, prior) if prior >= self.since else {}
            for side, book in current.items():
                p = AskTrail._ask(book, cp)
                historical = previous.get(side)
                old = AskTrail._ask(historical, prior)
                if historical and prior-historical.get('availableUs', historical['receivedUs']) > 750_000:
                    old = None
                moves = event['moves'][side]
                moves[f'move{seconds}'] = motion(p,old)
                if p is not None and old is not None:
                    moves[f'delta{seconds}'] = p-old
        return cp+300_000
