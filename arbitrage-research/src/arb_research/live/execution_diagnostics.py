"""Paper event adapter. Diagnostics never write back into accounts or journals."""
from collections import OrderedDict, deque
from decimal import Decimal

from ..execution_telemetry import ExecutionTelemetry
from ..execution_telemetry.contract import compact_book, identity, midpoint
from .entry_records import EntryTrace
from .entry_stages import record_stage
from .entry_motion import AskTrail
from ..portable_strategy.liquidity import price_cap


WINDOW_BEFORE_US = 3_000_000
WINDOW_AFTER_US = 3_000_001


class PaperExecutionDiagnostics:
    def __init__(self, directory):
        self.observer = ExecutionTelemetry(directory)
        self.market, self.books, self.feed, self.now = None, {}, {}, 0
        self.current, self.checks, self.hashes = OrderedDict(), OrderedDict(), {}
        self.traces = []
        self.trails = {}
        self.bundle_hashes = {}
        self.nearby = {}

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
                           clockGeneration=feed.get('timeSync', {}).get('generation'),
                           # Kept only for the current tick. Candidate records below
                           # retain scalar summaries, never complete daily books.
                           decisionBooks={side: dict(book, asks=list(book.get('asks', ()))[:64],
                                                     bids=list(book.get('bids', ()))[:8])
                                          for side, book in books.items()})
            from .paper_rest import book_evidence
            decision = books if decision_books is None else decision_books
            context['bookProofs'] = {s: book_evidence(b) for s, b in decision.items()}
            if engines:
                lane = engines[0].diagnostic_source
                if market:
                    key = (lane, market.get('marketId'))
                    # Candidate loop is normally ~50ms; 64 frames cover the requested
                    # three-second window while remaining bounded (not a daily tape).
                    frames = self.nearby.setdefault(key, deque(maxlen=64))
                    if not frames or frames[-1]['atUs'] != now:
                        frames.append(dict(atUs=now, books=context['decisionBooks'], proofs=context['bookProofs']))
                    while frames and now - frames[0]['atUs'] > 3_000_000:
                        frames.popleft()
                    # Candidate evidence is created when a decision happens, but
                    # its after-window cannot be known yet. Extend the existing
                    # in-memory trace record from the bounded frame cache only;
                    # this never re-runs a strategy or changes an execution.
                    for engine in engines:
                        self._extend_candidate_windows(engine, market, now)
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

    def _standard_hashes(self, engine, account):
        """Return only hashes from a real local portable bundle, never aliases."""
        key = (getattr(engine, 'diagnostic_source', ''), account.get('rule'), account.get('sizing'))
        if key in self.bundle_hashes:
            return self.bundle_hashes[key]
        provided = getattr(engine, 'comparison_hashes', None)
        if isinstance(provided, dict):
            value = {name: provided.get(name) for name in ('contentHash', 'definitionHash', 'sourceHash', 'configHash')}
            self.bundle_hashes[key] = value
            return value
        value = {name: None for name in ('contentHash', 'definitionHash', 'sourceHash', 'configHash')}
        # Inventory paper has an application-owned portable export. Other lanes
        # may not have a standard bundle available in this process, so remain
        # explicitly missing instead of copying the execution fingerprint.
        if key[0] == 'inventory' and key[1] and key[2]:
            try:
                from .strategy_export import export_strategy
                bundle, _ = export_strategy({}, 'inventory', key[1], key[2])
                value.update({name: bundle.get(name) for name in ('contentHash', 'definitionHash')})
                value['sourceHash'] = (bundle.get('runtime') or {}).get('sourceHash')
            except (LookupError, ValueError, TypeError, KeyError, ImportError):
                pass
        self.bundle_hashes[key] = value
        return value

    @staticmethod
    def _book_summary(context, side, now, cap):
        raw = (context.get('decisionBooks') or {}).get(side) or {}
        proof = (context.get('bookProofs') or {}).get(side) or {}
        asks = []
        for price, size in raw.get('asks', ()):
            try:
                p, q = Decimal(str(price)), Decimal(str(size))
                if p > 0 and q > 0:
                    asks.append((p, q))
            except (ArithmeticError, TypeError, ValueError):
                continue
        asks.sort(key=lambda pair: pair[0])
        cap_value = None
        try:
            cap_value = Decimal(str(cap)) if cap is not None else None
        except (ArithmeticError, TypeError, ValueError):
            cap_value = None
        best = asks[0] if asks else None
        available = sum((q for p, q in asks if cap_value is None or p <= cap_value), Decimal(0))
        source = proof.get('sourceUs', raw.get('sourceUs'))
        received = proof.get('receivedUs', raw.get('receivedUs'))
        state = 'missing'
        if raw and not asks:
            state = 'empty'
        elif asks and (not source or not received):
            state = 'missing'
        elif asks and (now - int(source) > 2_000_000 or now - int(received) > 2_000_000):
            state = 'stale'
        elif best and cap_value is not None and best[0] > cap_value:
            state = 'above_cap'
        elif asks and available > 0:
            state = 'in_range'
        elif asks:
            state = 'empty'
        result = dict(state=state, freshnessSource=proof.get('freshnessSource', 'market_stream'),
                      sourceUs=source, receivedUs=received, bestAsk=str(best[0]) if best else None,
                      bestAskShares=str(best[1]) if best else None,
                      availableShares=str(available) if asks else None, cap=str(cap) if cap is not None else None)
        for name in ('rawSourceUs', 'rawReceivedUs', 'wsSourceUs', 'wsReceivedUs', 'tickSize', 'verifiedUs'):
            if proof.get(name) is not None:
                result[name] = proof[name]
        return {key: value for key, value in result.items() if value is not None}

    def _candidate_window(self, engine, market, side, anchor, cap, *, after=False):
        frames = self.nearby.get((engine.diagnostic_source, market.get('marketId')), ())
        result = []
        for frame in frames:
            at = frame.get('atUs')
            if at is None:
                continue
            if after:
                if not anchor < at <= anchor + WINDOW_AFTER_US:
                    continue
            elif not anchor - 3_000_000 <= at <= anchor:
                continue
            frame_context = dict(decisionBooks=frame.get('books', {}), bookProofs=frame.get('proofs', {}))
            summary = self._book_summary(frame_context, side, at, cap)
            summary['atUs'] = at
            result.append(summary)
        return result

    def _extend_candidate_windows(self, engine, market, now):
        """Attach later bounded book frames to already-created candidate rows.

        The record is deliberately updated in the existing EntryTrace rather
        than writing a new row for every tick. Only the candidate's own
        market, side and [decision, decision+3s] interval are considered.
        Missing after-window evidence remains explicit when no frame arrived.
        """
        trace = getattr(engine, 'entry_trace', None)
        if trace is None or not trace.market or trace.market.get('marketId') != market.get('marketId'):
            return
        for record in trace.rows.values():
            if not isinstance(record, dict):
                continue
            for detail in (record.get('details') or {}).values():
                if not isinstance(detail, dict):
                    continue
                candidate = detail.get('candidateEvidence')
                if not isinstance(candidate, dict):
                    continue
                decision_trace = candidate.get('decisionTrace')
                if not isinstance(decision_trace, dict):
                    continue
                anchor = decision_trace.get('atUs')
                side = decision_trace.get('side')
                if type(anchor) is not int or side not in ('UP', 'DOWN'):
                    continue
                if not anchor < now <= anchor + WINDOW_AFTER_US:
                    continue
                cap = (candidate.get('bookSummary') or {}).get('cap')
                after = self._candidate_window(engine, market, side, anchor, cap, after=True)
                window = decision_trace.setdefault('window', {})
                old = window.get('after')
                if old == after:
                    continue
                window['after'] = after
                missing = list(window.get('missing') or [])
                evidence = candidate.get('comparisonContext', {}).get('evidence')
                present = evidence.get('present') if isinstance(evidence, dict) else None
                if after:
                    missing = [item for item in missing if item != 'afterWindow']
                    if isinstance(present, list) and 'afterWindow' not in present:
                        present.append('afterWindow')
                elif 'afterWindow' not in missing:
                    missing.append('afterWindow')
                window['missing'] = missing
                if isinstance(evidence, dict):
                    evidence['missing'] = missing
                # candidateEvidence and the top-level decisionTrace point to the
                # same dict in EntryTrace; mark once for the periodic checkpoint.
                trace.dirty = True

    def _candidate_evidence(self, engine, account, event, kind, context, pending, side, now, spec, decision):
        reason = event.get('reason') or ('首机会被EMA拒绝' if event.get('allowed') is False else None)
        cap = pending.get('cap')
        if cap is None:
            try:
                cap = str(price_cap(spec))
            except (KeyError, TypeError, ValueError):
                cap = None
        budget = str(event.get('budget') or pending.get('budget') or (
            Decimal(2) ** account['step'] if account.get('sizing') == 'martin11' else 1))
        hashes = self._standard_hashes(engine, account)
        amount_mode = pending.get('amountMode') or event.get('amountMode') or getattr(engine, 'amount_mode', None)
        if amount_mode is None and pending.get('executionOrder'):
            amount_mode = pending['executionOrder'].get('amountMode')
        initial = account.get('initialCapital') or getattr(engine, 'initial_capital', None)
        would_send = kind in ('attempt', 'encoded', 'no_fill', 'filled')
        book = self._book_summary(context, side, now, cap)
        window_before = self._candidate_window(engine, context.get('market') or {}, side, decision, cap)
        missing = [key for key, value in (
            ('contentHash', hashes.get('contentHash')), ('definitionHash', hashes.get('definitionHash')),
            ('sourceHash', hashes.get('sourceHash')), ('configHash', hashes.get('configHash')),
            ('amountMode', amount_mode), ('initialCapital', initial), ('book', book),
        ) if value is None]
        if not window_before:
            missing.append('beforeWindow')
        missing.append('afterWindow')
        stage = dict(opportunity='probe', checked_rejected='risk', attempt='intent', encoded='preflight',
                     no_fill='observe', filled='intent').get(kind, 'unknown')
        trace = dict(schemaVersion=1, atUs=now, marketStartUs=context.get('market', {}).get('startUs'),
                     marketEndUs=context.get('market', {}).get('endUs'), mode='paper', stage=stage, side=side,
                     sizing=account.get('sizing'), level=account.get('step', 0) + 1, budget=budget, cap=cap,
                     strategyId=account.get('rule'), **{k: v for k, v in hashes.items() if v is not None})
        trace['book'] = book
        trace['window'] = dict(before=window_before, after=[], missing=['afterWindow'])
        context_value = dict(policyVersion=2, allowDifferentRuntimeConfig=True,
            runtime=dict(mode='paper', sizing=account.get('sizing'), amountMode=amount_mode,
                         step=account.get('step'), initialCapital=initial, budget=budget, cap=cap),
            strategyBundle={key: value for key, value in hashes.items() if value is not None},
            evidence=dict(mode='candidate_window', windowBeforeUs=WINDOW_BEFORE_US, windowAfterUs=WINDOW_AFTER_US,
                          present=['decision', 'book'], missing=missing, networkRequestsAdded=False))
        return dict(comparisonContext=context_value, decisionTrace=trace, bookSummary=book,
                    riskReasons=[reason] if reason and not would_send else [],
                    reasonEvidence=dict(available=bool(reason), matched=bool(reason and not would_send),
                                        inputCount=1 if reason else 0),
                    wouldSend=would_send, blockReason=None if would_send else reason)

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
        evidence_context = self._candidate_evidence(engine, account, event, kind, context, pending, side, now, spec, decision)
        row.update(evidence_context)
        row.update(amountMode=evidence_context['comparisonContext']['runtime'].get('amountMode'),
                   initialCapital=evidence_context['comparisonContext']['runtime'].get('initialCapital'),
                   contentHash=evidence_context['comparisonContext']['strategyBundle'].get('contentHash'),
                   sourceHash=evidence_context['comparisonContext']['strategyBundle'].get('sourceHash'),
                   configHash=evidence_context['comparisonContext']['strategyBundle'].get('configHash'))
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
        entry_evidence = dict(evidence, **evidence_context)
        engine.entry_trace.event(account, row, pending, entry_evidence, context)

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
