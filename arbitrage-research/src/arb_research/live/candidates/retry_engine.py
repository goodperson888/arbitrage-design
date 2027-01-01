"""Append-only paper retries; old opportunity rules and balances stay frozen."""
from copy import deepcopy
from decimal import Decimal as D

from ...portable_strategy.liquidity import SECOND, book_allowed
from ...portable_strategy.signals import ROUND
from . import retry_policy as policy
from .venue_engine import VenueInventoryEngine, VenueNewMethodEngine


class RetryExecution:
    def __init__(self, *args, retry_policy, signal_cache=None, **kwargs):
        self.retry_policy = retry_policy
        self.retry_identity = policy.identity(retry_policy)
        self.signal_cache = signal_cache or policy.SignalCache()
        self.retry_dirty = set()
        self.retry_data = {}
        self.settling_retry = None
        self.no_fill_retry = None
        kwargs['execution_identity_extra'] = dict(retry=self.retry_identity)
        super().__init__(*args, **kwargs)

    def _new_account(self, *args):
        return dict(super()._new_account(*args), retry=None, retryStats=policy.stats(),
                    retryAttribution=policy.attribution())

    def tick(self, market, books, feed, data, labels, now):
        with self.lock:
            self.retry_data = data
            return super().tick(market, books, feed, data, labels, now)

    def _probe(self, *args):
        # Current signals are cached across both policies and sizing accounts.
        pass

    def _current(self, a, spec, market, books, feed, data, now):
        if feed.get('timeSync', {}).get('status') != 'synced':
            return None, '校时未就绪或已过期', {}, None
        side, reason, features, cap, signal = self.signal_cache.get(
            spec, market, books, feed, data, now, self.trail)
        if spec['mode'] in ('window', 'engulfing'):
            if a['window'] and now >= a['window']['expiresUs']:
                a['window'] = None
                self._event('WINDOW_ENDED', now, a)
            if signal and a['seenTrigger'] != market['marketId']:
                a['seenTrigger'] = market['marketId']
                if not a['window']:
                    horizon = spec.get('horizon', 1)
                    a['window'] = dict(side=signal['side'], targetStartUs=market['startUs'],
                        expiresUs=market['startUs']+horizon*ROUND if horizon else 2**63-1)
                self._event('TRIGGER_SEEN', now, a)
            if a['window']:
                side, reason, features = a['window']['side'], '活动窗口内', dict(window=a['window'])
        if not side:
            return None, reason, features, cap
        if self.new_methods:
            from .new_methods_features import fresh
            if not fresh(books.get(side), now):
                return None, '当前盘口陈旧、缺失或来自未来', features, cap
        if not book_allowed(spec, books.get(side), now):
            return None, '当前盘口陈旧、缺失或卖一不在入场范围', features, cap
        return side, reason, features, cap

    def _interrupt(self, a, now, reason, *, terminal=False):
        state = a.get('retry')
        if not state or state['phase'] in ('ended', 'filled'):
            return reason
        phase = 'ended' if terminal or self.retry_policy == 'continuous' else 'paused'
        state['lastReason'] = reason
        self.retry_dirty.add(a['id'])
        if phase != state['phase']:
            state.update(phase=phase, hadBreak=True, lastReason=reason)
            self._event('RETRY_ENDED' if phase == 'ended' else 'RETRY_PAUSED', now, a,
                        marketId=state['marketId'], side=state['side'], reason=reason)
        return reason

    def _decision(self, a, spec, market, books, feed, data, now):
        state = a.get('retry')
        if market and state and state['marketId'] != market['marketId']:
            self._interrupt(a, now, '市场已切换', terminal=True)
            state = None
        if a['stopped']:
            return self._interrupt(a, now, a.get('stopReason') or '账户已停止', terminal=True)
        if not market:
            return self._interrupt(a, now, '等待市场')
        if a['position'] or a['pending']:
            return '已有持仓或待执行订单'
        if state and state['phase'] in ('filled', 'ended'):
            return '本场已成交，不再开仓' if state['phase'] == 'filled' else f'本场已停止重试：{state["lastReason"]}'
        remaining = (market['endUs']-now)/SECOND
        minimum = max(60, spec['minRemaining']) if self.new_methods else spec['minRemaining']
        if now >= market['endUs'] or remaining < minimum or (self.new_methods and remaining <= 60):
            return self._interrupt(a, now, '已过入场截止', terminal=True)
        if remaining > spec['maxRemaining']:
            return '等待入场时间窗口'
        if now < a['availableUs']:
            return '等待官方结果和资金释放'
        side, reason, features, cap = self._current(a, spec, market, books, feed, data, now)
        if not side or (state and side != state['side']):
            return self._interrupt(a, now, reason if not side else '当前方向偏离首次信号')
        book = books[side]
        ask = min(D(str(p)) for p, q in book['asks'] if D(str(q)) > 0)
        if not state:
            state = a['retry'] = policy.new_state(market, side, now, ask)
            self._event('RETRY_STARTED', now, a, marketId=market['marketId'], side=side)
        elif state['phase'] == 'paused':
            state.update(phase='active', segment=state['segment']+1, lastReason=None)
            self._event('RETRY_RESUMED', now, a, marketId=market['marketId'], side=side)
        state['checks'] += 1
        a['retryStats']['checks'] += 1
        self.retry_dirty.add(a['id'])
        stamp = policy.book_stamp(book)
        previous = state['lastBook']
        if now-state['lastCheckUs'] < SECOND or (previous and
                (stamp[0] < previous[0] or stamp[1] <= previous[1])):
            return '等待至少1秒且有新盘口后再尝试'
        state.update(lastCheckUs=now, lastBook=stamp, lastAsk=str(ask))
        budget = D(2)**a['step'] if a['sizing'] == 'martin11' else D(1)
        if D(a['cash']) < budget:
            a.update(stopped=True, stopReason='余额不足')
            self._finish_chain(a, 'stop')
            self._interrupt(a, now, '余额不足下一档', terminal=True)
            self._event('BANKROLL_STOP', now, a, budget=str(budget))
            return '余额不足下一档，账户停止'
        self.quote_error, self.quoted_levels = None, None
        # Preserve the theoretical 1U depth gate on original-family opportunities.
        # A low ask can make the encoded order smaller than this probe.
        check_base = self.principal_mode and not self.new_methods
        if check_base and not self._quote_budget(book['asks'], D(1), cap, now=now):
            fill = None
            waiting = '含费1U探测深度不足，等待新盘口'
        else:
            fill = self._quote_budget(book['asks'], budget, cap, now=now, side=side)
            waiting = '当前注额限价内深度不足，等待新盘口'
        if not fill:
            a['retryStats']['rejectedChecks'] += 1
            state['rejections'] += 1
            state['lastReason'] = str(self.quote_error) if self.quote_error else waiting
            return state['lastReason']
        retry = dict(attemptNo=state['attempts']+1, group=policy.fill_group(state),
                     firstOpportunityUs=state['firstOpportunityUs'], firstAsk=state['firstAsk'],
                     decisionAsk=str(ask), segment=state['segment'])
        state['lastReason'] = None
        a['pending'] = dict(market=deepcopy(market), side=side, budget=str(budget), cap=str(cap),
            decisionUs=now, dueUs=now+self.execution_delay_ms*1000,
            decisionVwap=fill['vwap'], features=deepcopy(features), retry=retry)
        self._event('ATTEMPT', now, a, marketId=market['marketId'], side=side, budget=str(budget), retry=retry)
        return self._encode_pending(a, market, books, feed, now)

    def _execute(self, a, market, books, feed, now):
        p = a['pending']
        if now < p['dueUs']:
            return
        if a['stopped']:
            self._interrupt(a, now, a.get('stopReason') or '账户已停止', terminal=True)
            return self._no_fill(a, now, '账户已停止，取消待执行订单', books.get(p['side']), feed.get('timeSync'))
        if D(a['cash']) < D(p['budget']):
            a.update(stopped=True, stopReason='余额不足')
            self._finish_chain(a, 'stop')
            self._interrupt(a, now, '执行前余额不足', terminal=True)
            self._no_fill(a, now, '执行前余额不足，取消待执行订单', books.get(p['side']), feed.get('timeSync'))
            self._event('BANKROLL_STOP', now, a, budget=p['budget'])
            return
        if market and market['marketId'] == p['market']['marketId']:
            side, reason, _, cap = self._current(a, self.specs[a['rule']], market,
                                               books, feed, self.retry_data, now)
            if side != p['side'] or cap is None or D(p['cap']) > cap:
                self._interrupt(a, now, reason if not side else '执行前方向或价格条件已变化')
                return self._no_fill(a, now, '执行前最新入场条件不满足', books.get(p['side']), feed.get('timeSync'))
        return super()._execute(a, market, books, feed, now)

    def _no_fill(self, a, now, reason, book=None, time_sync=None, *, code='execution_rejected'):
        p = a['pending']
        if p and p.get('executionOrder'):
            a['retryStats']['zeroFills'] += 1
            a['retry']['zeroFills'] += 1
        else:
            a['retryStats']['rejectedChecks'] += 1
            if a.get('retry'):
                a['retry']['rejections'] += 1
        reason = reason.replace('本场不补单', '本次取消，保留原档位等待新机会').replace('零成交，不补单', '零成交，保留原档位等待新机会')
        if a.get('retry'):
            a['retry']['lastReason'] = reason
        if code in policy.TERMINAL_CODES:
            self._interrupt(a, now, reason, terminal=True)
        self.no_fill_retry = (p or {}).get('retry')
        try:
            super()._no_fill(a, now, reason, book, time_sync, code=code)
        finally:
            self.no_fill_retry = None

    def _gap(self, now):
        super()._gap(now)
        for a in self._paths():
            self._interrupt(a, now, '数据断档，连续性无法确认')

    def _settle(self, a, now):
        self.settling_retry = (a.get('position') or {}).get('retry')
        try:
            return super()._settle(a, now)
        finally:
            self.settling_retry = None

    def _event(self, kind, now, account=None, **details):
        if account is not None:
            a, state = account, account.get('retry')
            if kind == 'ORDER_ENCODED':
                a['retryStats']['submissions'] += 1
                state['attempts'] += 1
                details['retry'] = a['pending']['retry']
            if kind == 'NO_FILL' and self.no_fill_retry:
                details['retry'] = self.no_fill_retry
            if kind == 'FILLED':
                retry = a['position']['retry']
                state.update(phase='filled', filledUs=now,
                             filledAsk=retry['decisionAsk'], filledVwap=a['position']['vwap'], lastReason=None)
                a['retryStats']['filledMarkets'] += 1
                a['retryAttribution'][retry['group']]['fills'] += 1
                details['retry'] = retry
            if kind == 'SETTLED' and self.settling_retry:
                retry = self.settling_retry
                group = a['retryAttribution'][retry['group']]
                won = details['won']
                group['wins' if won else 'losses'] += 1
                group['pnl'] = str(D(group['pnl'])+D(details['pnl']))
                group['peakPnl'] = str(max(D(group['peakPnl']), D(group['pnl'])))
                group['maxDrawdown'] = str(max(D(group['maxDrawdown']), D(group['peakPnl'])-D(group['pnl'])))
                group['lossStreak'] = 0 if won else group['lossStreak']+1
                group['maxLossStreak'] = max(group['maxLossStreak'], group['lossStreak'])
                details['retry'] = retry
        super()._event(kind, now, account, **details)
        self.buffer[-1]['metadata'].update(retryPolicy=self.retry_policy, retryVersion=policy.VERSION)
        if account is not None:
            self.retry_dirty.discard(account['id'])

    def _checkpoint_extra(self):
        return dict(retryProgress={key: {field: deepcopy((self.accounts.get(key) or self.controls[key.removesuffix('|keep')])[field])
            for field in ('retry', 'retryStats')} for key in sorted(self.retry_dirty)})

    def _restore_checkpoint(self, row):
        for key, fields in row.get('retryProgress', {}).items():
            (self.accounts.get(key) or self.controls[key.removesuffix('|keep')]).update(fields)
            self.retry_dirty.add(key)

    def state(self):
        result = super().state()
        result.update(retryPolicy=self.retry_policy, retryPolicyLabel=policy.POLICIES[self.retry_policy],
                      retryIdentity=self.retry_identity,
                      exportDisabledReason='本批次是独立的纸上重试对照，尚未接入实盘执行。')
        return result


class RetryInventoryEngine(RetryExecution, VenueInventoryEngine):
    pass


class RetryNewMethodEngine(RetryExecution, VenueNewMethodEngine):
    pass
