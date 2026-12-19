"""Append-only paper execution cohorts with V2's FOK and exchange constraints."""
from copy import deepcopy
from decimal import Decimal as D
import hashlib
import json

from ...execution import venue_fok as orders
from ...portable_strategy.runtime import probe, decide
from ...portable_strategy.liquidity import fresh
from ..execution_quality import execution_evidence
from .inventory import InventoryEngine
from .new_methods_engine import NewMethodEngine


class VenueExecution:
    new_methods = False

    def __init__(self, *args, execution_delay_ms=300, execution_identity_extra=None, book_policy=None, **kwargs):
        if execution_delay_ms not in (300, 1000):
            raise ValueError('执行对照只支持300毫秒或1秒')
        self.execution_delay_ms = execution_delay_ms
        self.venue_model = f'{orders.PROFILE}-delay{execution_delay_ms}'
        self.execution_context = ({}, None, 0)
        self.quote_error = None
        specs = args[2] if len(args) > 2 else kwargs.get('strategies')
        if specs is None:
            from .inventory import REGISTRY
            specs = REGISTRY['strategies']
        comparable = [{k: v for k, v in spec.items() if k != 'executionDelayMs'} for spec in specs]
        self.opportunity_group = hashlib.sha256(json.dumps(comparable, sort_keys=True).encode()).hexdigest()
        identity = dict(orders.POLICY, delayMs=execution_delay_ms)
        self.book_policy, self.selected_books = book_policy, {}
        if book_policy:
            identity['bookPolicy'] = book_policy
        identity.update(execution_identity_extra or {})
        kwargs['execution_identity'] = identity
        if self.new_methods:
            kwargs['execution_delay_ms'] = execution_delay_ms
        super().__init__(*args, **kwargs)

    def tick(self, market, books, feed, data, labels, now):
        with self.lock:
            self.execution_context = (feed.get('executionMetadata') or {}, market, now)
            if self.book_policy:
                self.selected_books = books
                if market and not self.closed and not self.failure and now//1_000_000 != self.last_grid:
                    for side, book in books.items():
                        if book.get('freshnessSource') == 'clob_rest_snapshot' and fresh(book, now):
                            key = f'reserve{side}Seconds'
                            self.coverage[key] = self.coverage.get(key, 0) + 1
            return super().tick(market, books, feed, data, labels, now)

    def _quote_budget(self, levels, budget, cap, *, now=None):
        self.quoted_levels = levels
        metadata, market, observed = self.execution_context
        try:
            fee = orders.metadata_fee(metadata, market, observed if now is None else now)
            return orders.quote_budget(levels, budget, cap, **fee)
        except orders.OrderRejected as exc:
            self.quote_error = exc
            return None

    def _probe(self, spec, market, books, feed, data, now):
        if self.new_methods:
            return super()._probe(spec, market, books, feed, data, now)
        result = probe(spec, market, books, feed, data, now, self.trail, self.probes,
                       quote_budget=self._quote_budget)
        if result:
            first = result['probe']
            self._event('PROBE_SEEN', now, rule=spec['id'], side=first['side'], allowed=first['allowed'])

    def _decision(self, a, spec, market, books, feed, data, now):
        before = a['pending']
        self.quote_error = None
        self.quoted_levels = None
        if self.new_methods:
            reason = super()._decision(a, spec, market, books, feed, data, now)
        else:
            reason = decide(a, spec, market, books, feed, data, now, self.trail, self.probes,
                emit=lambda kind, **details: self._event(kind, now, a, **details),
                finish_chain=lambda kind: self._finish_chain(a, kind),
                quote_budget=self._quote_budget, order_delay_us=self.execution_delay_ms*1000)
        pending = a['pending']
        if not pending or pending is before:
            return str(self.quote_error) if self.quote_error else reason
        return self._encode_pending(a, market, books, feed, now)

    def _encode_pending(self, a, market, books, feed, now):
        pending = a['pending']
        metadata, _, _ = self.execution_context
        try:
            rules = orders.constraints(metadata, market, pending['side'], pending['decisionUs'])
            pending.update(executionRules=rules, executionMetadata=deepcopy(metadata))
            plan = orders.prepare(self.quoted_levels or books[pending['side']]['asks'],
                                  pending['budget'], pending['cap'], rules)
        except orders.OrderRejected as exc:
            self._no_fill(a, now, str(exc), books.get(pending['side']), feed.get('timeSync'), code=exc.code)
            return str(exc)
        pending.update(strategyCap=pending['cap'], cap=plan['cap'], executionOrder=plan,
                       executionMetadata=deepcopy(metadata), executionDelayMs=self.execution_delay_ms)
        self._event('ORDER_ENCODED', now, a, marketId=market['marketId'], side=pending['side'],
                    budget=pending['budget'], executionOrder=plan, metadataAtUs=metadata['atUs'])
        return f'已编码FOK模拟订单，等待{self.execution_delay_ms}毫秒；整单{plan["shares"]}份'

    def _no_fill(self, a, now, reason, book=None, time_sync=None, *, code='execution_rejected'):
        pending, a['pending'] = a['pending'], None
        a['noFills'] += 1
        a.setdefault('rejectionCounts', {})[code] = a.get('rejectionCounts', {}).get(code, 0) + 1
        a['lastExecutionRejection'] = dict(code=code, reason=reason, atUs=now,
                                         stepBefore=a['step'], stepAfter=a['step'])
        self.reasons[a['id']] = reason
        self._event('NO_FILL', now, a, marketId=pending['market']['marketId'], side=pending['side'],
            reason=reason, rejectionCode=code, stepBefore=a['step'], stepAfter=a['step'],
            executionOrder=pending.get('executionOrder'),
            executionRules=pending.get('executionRules'), executionMetadata=pending.get('executionMetadata'),
            executionEvidence=execution_evidence(pending, book, now, reason=reason, time_sync=time_sync))

    def _execute(self, a, market, books, feed, now):
        p = a['pending']
        if now < p['dueUs']:
            return
        book = books.get(p['side'])
        reason = None
        spec = self.specs[a['rule']]
        if now - p['dueUs'] > 1_000_000:
            reason = '执行调度超过计划1秒，不用后来盘口补成交'
        elif not market or market['marketId'] != p['market']['marketId']:
            reason = '执行时市场已切换'
        elif now >= market['endUs'] or (market['endUs'] - now) / 1_000_000 < spec['minRemaining']:
            reason = '执行时已过入场截止'
        elif self.new_methods and now >= market['endUs'] - 60_000_000:
            reason = '执行时剩余不超过60秒'
        elif feed.get('timeSync', {}).get('status') != 'synced' or not fresh(book, now):
            reason = '执行时盘口或校时无效'
        if reason:
            return self._no_fill(a, now, reason, book, feed.get('timeSync'))
        metadata, _, _ = self.execution_context
        try:
            plan = p.get('executionOrder')
            if not plan:
                raise orders.OrderRejected('missing_order_evidence', '重启后缺少原订单编码，禁止猜测成交')
            rules = orders.constraints(metadata, market, p['side'], now)
            if rules != plan['rules']:
                raise orders.OrderRejected('rules_changed', '签名前后费率、价格步长或最小份额改变，本场不补单')
            # Like V2's send review, check the full budget before the FOK fill.
            if not orders.quote_budget(book['asks'], D(p['budget']), D(p['cap']),
                                       rate=rules['rate'], exponent=rules['exponent']):
                raise orders.OrderRejected('insufficient_depth', '发送前限价内不足完整含费预算')
            fill = orders.fill_fok(book['asks'], plan)
        except orders.OrderRejected as exc:
            return self._no_fill(a, now, str(exc), book, feed.get('timeSync'), code=exc.code)
        a['pending'] = None
        evidence = execution_evidence(p, book, now, fill=fill, time_sync=feed.get('timeSync'))
        evidence.update(executionOrder=deepcopy(plan), executionMetadataAtUs=metadata.get('atUs'))
        a['position'] = dict(p, **fill, executionUs=now, actualDelayMs=(now-p['decisionUs'])/1000,
            executionSourceUs=book['sourceUs'], executionReceivedUs=book['receivedUs'],
            executionEvidence=evidence, slippage=str(D(fill['vwap'])-D(p['decisionVwap'])))
        for key, delta in (('cash', -D(fill['cost'])), ('spent', D(fill['cost'])), ('fees', D(fill['fee']))):
            a[key] = str(D(a[key])+delta)
        a['fills'] += 1
        a['maxBudget'] = str(max(D(a['maxBudget']), D(p['budget'])))
        from .engine import week_key
        week = week_key(now)
        a['weekly'][week] = a['weekly'].get(week, 0) + 1
        self._event('FILLED', now, a, marketId=market['marketId'], side=p['side'], budget=p['budget'],
                    executionOrder=plan, slippage=a['position']['slippage'], **fill, executionEvidence=evidence)

    def _event(self, kind, now, account=None, **details):
        if self.book_policy and kind in ('PROBE_SEEN', 'ATTEMPT', 'FILLED', 'NO_FILL', 'RESIZE_REJECTED'):
            from ..paper_rest import book_evidence
            side = details.get('side') or ((account or {}).get('pending') or {}).get('side')
            if not details.get('marketId') or details['marketId'] == (self.execution_context[1] or {}).get('marketId'):
                details['bookProof'] = book_evidence(self.selected_books.get(side))
                if kind == 'ATTEMPT' and account and account.get('pending'):
                    account['pending']['decisionProof'] = details['bookProof']
                if details.get('executionEvidence'):
                    details['executionEvidence']['bookProof'] = details['bookProof']
        if kind == 'RESIZE_REJECTED' and account is not None:
            code = self.quote_error.code if self.quote_error else 'insufficient_depth'
            reason = str(self.quote_error) if self.quote_error else '当前含费预算在策略限价内深度不足，不补单'
            account.setdefault('rejectionCounts', {})[code] = account.get('rejectionCounts', {}).get(code, 0) + 1
            account['lastExecutionRejection'] = dict(code=code, reason=reason, atUs=now,
                stepBefore=account['step'], stepAfter=account['step'])
            details.update(reason=reason, rejectionCode=code, stepBefore=account['step'], stepAfter=account['step'])
        super()._event(kind, now, account, **details)
        if self.book_policy:
            self.buffer[-1]['metadata']['bookPolicy'] = self.book_policy
        self.buffer[-1]['metadata'].update(executionModelVersion=self.venue_model,
            feeModelVersion='market-rate-exponent-v1', executionDelayMs=self.execution_delay_ms,
            executionProfile=orders.PROFILE)
        for evidence in (details.get('executionEvidence'),
                         (account or {}).get('position', {}).get('executionEvidence') if (account or {}).get('position') else None):
            if isinstance(evidence, dict):
                evidence.update(model=self.venue_model, plannedDelayMs=self.execution_delay_ms,
                                executionProfile=orders.PROFILE, orderType='FOK')
        # Parent snapshots are deep copies; set the event's evidence as well.
        row = self.buffer[-1]
        if isinstance(row.get('executionEvidence'), dict):
            row['executionEvidence'].update(model=self.venue_model, plannedDelayMs=self.execution_delay_ms,
                                            executionProfile=orders.PROFILE, orderType='FOK')
        if account is not None:
            row['account'] = deepcopy(account)

    def state(self):
        result = super().state()
        if self.book_policy:
            result['bookPolicy'] = self.book_policy
        metadata, _, _ = self.execution_context
        result.update(executionProfile=orders.PROFILE, executionPolicy=dict(orders.POLICY),
            opportunityGroup=self.opportunity_group,
            executionModelVersion=self.venue_model, executionDelayMs=self.execution_delay_ms,
            executionMetadata={k: v for k, v in metadata.items() if k != 'books'},
            exportSupported=False, exportDisabledReason='本批次是V2成交条件对照；导出相同信号请在原策略批次选择。')
        result['executionMetadata']['limits'] = {side: {k: book.get(k) for k in ('tickSize', 'minShares')}
            for side, book in (metadata.get('books') or {}).items()}
        for a in result['accounts']:
            a.update(executionModelVersion=self.venue_model, feeModelVersion='market-rate-exponent-v1',
                     executionProfile=orders.PROFILE, executionDelayMs=self.execution_delay_ms)
        return result


class VenueInventoryEngine(VenueExecution, InventoryEngine):
    pass


class VenueNewMethodEngine(VenueExecution, NewMethodEngine):
    new_methods = True
