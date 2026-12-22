"""Paper event adapter. Diagnostics never write back into accounts or journals."""
from collections import OrderedDict
from decimal import Decimal

from ..execution_telemetry import ExecutionTelemetry
from ..execution_telemetry.contract import compact_book, identity, midpoint
from .entry_records import EntryTrace
from .entry_stages import record_stage
from .entry_motion import AskTrail


class PaperExecutionDiagnostics:
    def __init__(self, directory):
        self.observer = ExecutionTelemetry(directory)
        self.market, self.books, self.feed, self.now = None, {}, {}, 0
        self.current, self.checks, self.hashes = OrderedDict(), OrderedDict(), {}
        self.traces = []
        self.trails = {}

    @property
    def path(self):
        return self.observer.path

    def attach(self, engine, source):
        engine.execution_diagnostics = self
        engine.diagnostic_source = source
        engine.entry_trace = EntryTrace(self.observer, source)
        self.traces.append(engine.entry_trace)

    def snapshot(self, market, books, feed, labels, now):
        self.market, self.books, self.feed, self.now = market, books, feed, now
        self.observer.snapshot(market, books, feed, now, labels)

    def context(self, engines, market, books, feed, now, *, decision_books=None):
        # Two independent account workers must never overwrite each other's
        # decision context. Only the two top quotes are needed for baselines.
        try:
            reference = {side: compact_book(dict(book,
                asks=book.get('asks', ())[:1], bids=book.get('bids', ())[:1]), now)
                for side, book in books.items()}
            context = dict(market=market, books=reference, clockSynced=feed.get('timeSync', {}).get('status') == 'synced',
                           localAheadMs=feed.get('timeSync', {}).get('localAheadMs'),
                           clockGeneration=feed.get('timeSync', {}).get('generation'))
            from .paper_rest import book_evidence
            decision = books if decision_books is None else decision_books
            context['bookProofs'] = {s: book_evidence(b) for s, b in decision.items()}
            if engines:
                lane = engines[0].diagnostic_source
                if lane not in self.trails:
                    self.trails[lane] = AskTrail()
                context['motion'] = self.trails[lane].update(market, reference, feed, now,
                                                            deltas=lane == 'inventory')
                meta = feed.get('executionMetadata') or {}
                if market and meta.get('status') == 'ready' and meta.get('marketId') == market['marketId']:
                    context['feeTerms'] = meta
            for engine in engines:
                engine.diagnostic_context = context
                engine.entry_trace.advance(market, now)
        except Exception:
            self.observer.health['invalid'] += 1
            for engine in engines:
                engine.diagnostic_context = {}

    def event(self, engine, row):
        try:
            kind = row['type']
            if kind in ('RETRY_PAUSED', 'RETRY_ENDED', 'RETRY_RESUMED', 'DATA_GAP') and row.get('account'):
                trace = engine.entry_trace
                if trace.market and row.get('marketId', trace.market['marketId']) == trace.market['marketId']:
                    trace.check(row['account'], row['atUs'], row.get('reason') or (
                        '数据断档' if kind == 'DATA_GAP' else '条件恢复，继续重试'), row.get('side'))
                return
            if kind not in {'PROBE_SEEN', 'SIGNAL_EVALUATED', 'RETRY_STARTED', 'ATTEMPT',
                            'RESIZE_REJECTED', 'ORDER_ENCODED', 'NO_FILL', 'FILLED', 'SETTLED'}:
                return
            if kind == 'SETTLED':
                self.observer.snapshot(None, {}, {}, row['atUs'],
                    {row['marketId']: dict(winner=row['winner'])})
                return
            account = row.get('account')
            if account is None:
                if kind not in ('PROBE_SEEN', 'SIGNAL_EVALUATED') or row.get('side') not in ('UP', 'DOWN'):
                    return
                for a in engine.accounts.values():
                    if (a['rule'] == row['rule'] and not a.get('stopped') and not a.get('pending')
                            and not a.get('position') and a.get('availableUs', 0) <= row['atUs']):
                        self._record(engine, a, row, 'opportunity' if row.get('allowed', True) else 'checked_rejected')
                return
            mapped = dict(RETRY_STARTED='opportunity', ATTEMPT='attempt', RESIZE_REJECTED='checked_rejected',
                          ORDER_ENCODED='encoded', NO_FILL='no_fill', FILLED='filled').get(kind)
            if mapped:
                self._record(engine, account, row, mapped)
        except Exception:
            self.observer.health['invalid'] += 1

    def _record(self, engine, account, event, kind):
        pending = account.get('pending') or account.get('position') or {}
        context = getattr(engine, 'diagnostic_context', {})
        market = pending.get('market') or context.get('market')
        if event.get('marketId') and event['marketId'] != (market or {}).get('marketId'):
            prev = self.current.get((engine.diagnostic_source, account['id'], event['marketId'], event.get('side')))
            market = dict(marketId=event['marketId'], endUs=prev['endUs']) if prev else None
        if not market:
            return
        retry = account.get('retry') or {}
        side = event.get('side') or pending.get('side') or retry.get('side')
        if side not in ('UP', 'DOWN'):
            return
        now = event['atUs']
        source = engine.diagnostic_source
        key = (source, account['id'], market['marketId'], side)
        previous = self.current.get(key, {})
        spec = getattr(engine, 'specs', {}).get(account['rule'], {})
        hkey = (source, account['rule'])
        if hkey not in self.hashes:
            self.hashes[hkey] = identity({k: v for k, v in spec.items() if k != 'executionDelayMs'},
                                        account['rule'], event.get('fingerprint'))
        book = context.get('books', {}).get(side) or dict(asks=[], bids=[], flags=['book_missing'])
        mid = midpoint(book)
        evidence = event.get('executionEvidence') or pending.get('executionEvidence') or {}
        decision = pending.get('decisionUs') or evidence.get('decisionUs') or previous.get('decisionUs') or now
        first = previous.get('firstUs') or retry.get('firstOpportunityUs') or decision
        row = dict(previous, source=source, mode='paper', accountId=account['id'],
            strategyId=account['rule'], definitionHash=self.hashes[hkey], marketId=market['marketId'],
            endUs=market['endUs'], side=side, sizing=account['sizing'], step=account['step'],
            budget=str(event.get('budget') or pending.get('budget') or evidence.get('budget') or (
                Decimal(2)**account['step'] if account['sizing'] == 'martin11' else 1)),
            firstUs=first, atUs=now, kind=kind,
            decisionUs=decision,
            cap=pending.get('cap', previous.get('cap')), referenceAsk=book['asks'][0][0] if book['asks'] else None,
            reason=event.get('reason') or ('首机会被EMA拒绝' if event.get('allowed') is False else None),
            clockSynced=context.get('clockSynced', False), clockGeneration=context.get('clockGeneration'))
        if kind in ('attempt', 'opportunity'):
            row['referenceMid'] = str(mid) if mid is not None else None
        if not previous or kind == 'attempt':
            for field in ('move1','move3','move5'):
                row[field] = context.get('motion', {}).get(side, {}).get(field, '缺测')
        if event.get('type') == 'RESIZE_REJECTED':
            row['resizeRejected'] = True
        if kind == 'no_fill' and any(s in str(event.get('reason') or '') for s in (
                '限价内深度不足完整预算', '限价内不足完整预算', '限价内不能完整成交签名份额')):
            row['executionShallow'] = True
        if kind == 'filled':
            terms = context.get('feeTerms') or {}
            if terms.get('marketId') == market['marketId']:
                row.update(venueRate=terms.get('rate'), venueExponent=terms.get('exponent'))
                if not pending.get('executionOrder') and str(terms.get('exponent')) in ('1', '1.0') and pending.get('fee') is not None:
                    row['venueFeeEstimate'] = str(Decimal(str(pending['fee'])) * Decimal(str(terms['rate'])) / Decimal('.07'))
            for name in ('quantity', 'cost', 'fee', 'vwap', 'actualDelayMs'):
                row[name] = pending.get(name, event.get(name))
            row.update(anchorUs=pending.get('executionUs', now), timeBasis='simulated_fill',
                       referenceMid=str(mid) if mid is not None else None,
                       plannedDelayMs=getattr(engine, 'execution_delay_ms', 300))
        if pending.get('retry'):
            row['attemptNo'] = pending['retry'].get('attemptNo')
        self.current[key] = row
        self.current.move_to_end(key)
        if len(self.current) > 8192:
            self.current.popitem(last=False)
        self.observer.record(row)
        if kind in ('no_fill', 'filled') and evidence:
            evidence = dict(evidence, plannedDelayMs=getattr(engine, 'execution_delay_ms', 300))
            if evidence.get('schedulerLatenessMs', 0) > 1000:
                evidence['loopSample'] = getattr(engine, 'loop_sample', None)
        engine.entry_trace.event(account, row, pending, evidence, context)

    def stages(self, engine, market, books, feed, data, now):
        # Only the original probe model. Window rules and execution controls
        # have their own opportunity semantics; don't infer 1U checks for them.
        try:
            trace = engine.entry_trace
            if not trace.market or trace.market['marketId'] != market['marketId'] or now >= market['endUs']:
                return
            stages = trace.rows.setdefault('_stages', {})
            for spec in engine.specs.values():
                if spec['mode'] in ('window', 'engulfing'):
                    continue
                if spec['minRemaining'] <= (market['endUs']-now)/1_000_000 <= spec['maxRemaining']:
                    stage = stages.setdefault(spec['id'], {})
                    record_stage(stage, spec, market, books, feed, data, now, engine.trail, engine.probes)
                    trace.dirty = True
            if stages:
                for account in engine.accounts.values():
                    if account['rule'] in stages and account['id'] not in trace.rows:
                        trace.row(account)
            for side, check in getattr(engine, 'rest_checks', {}).items():
                if check['marketId'] == market['marketId'] and check['atUs'] <= now:
                    checks = trace.rows.setdefault('_bookChecks', {})
                    # Prefer evidence collected during a stream delay to a later healthy reading.
                    late = check.get('sourceUs') and check['atUs']-check['wsSourceUs'] > 2_000_000
                    if late or not checks.get(side, {}).get('delayed'):
                        checks[side] = dict(check, delayed=bool(late))
            recovery = getattr(engine, 'last_recovery', None)
            if recovery and market['startUs'] <= recovery['atUs'] <= now:
                trace.rows['_recovery'] = recovery
            sample = getattr(engine, 'loop_sample', None) or {}
            if sample.get('missedSeconds') and sample.get('atUs') == now:
                gaps = trace.rows.setdefault('_gapSamples', [])
                gaps.append(sample)
                gaps.sort(key=lambda s: -s['clockIntervalMs'])
                del gaps[5:]
        except Exception:
            self.observer.health['invalid'] += 1

    def check(self, engine, account, now, reason, side=None):
        """Deduplicate repeated depth checks; never emit per-tick account copies."""
        try:
            if getattr(engine, 'diagnostic_context', {}).get('market'):
                engine.entry_trace.check(account, now, reason, side)
        except Exception:
            self.observer.health['invalid'] += 1
        retry = account.get('retry') or {}
        market = getattr(engine, 'diagnostic_context', {}).get('market')
        if not market or retry.get('marketId') != market['marketId']:
            return
        if retry.get('rejections', 0) <= 0 or retry.get('phase') == 'filled':
            return
        key = (engine.diagnostic_source, account['id'], market['marketId'])
        signature = (retry.get('phase'), retry.get('lastReason'))
        if self.checks.get(key) == signature:
            return
        self.checks[key] = signature
        if len(self.checks) > 8192:
            self.checks.popitem(last=False)
        try:
            if retry.get('lastReason') and retry.get('phase') == 'active':
                self._record(engine, account, dict(atUs=now, side=retry.get('side'), reason=retry['lastReason']), 'checked_rejected')
        except Exception:
            self.observer.health['invalid'] += 1

    def close(self):
        for trace in self.traces:
            try:
                trace.save()
            except Exception:
                self.observer.health['invalid'] += 1
        self.observer.close()
