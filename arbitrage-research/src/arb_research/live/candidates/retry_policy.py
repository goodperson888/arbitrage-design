"""Versioned retry observation policy and bounded, shared signal calculations."""
from decimal import Decimal as D
import json

from ...portable_strategy.signals import direction, ema_allows, trigger
from ...portable_strategy.liquidity import price_cap

VERSION = 'paper-retry-v1'
POLICIES = {'continuous': '连续满足时重试', 'resume': '条件恢复后重试'}
TERMINAL_CODES = {'minimum_shares', 'reserve_balance', 'minimum_principal', 'unsupported_tick', 'invalid_cap',
                  'encoding_precision', 'budget_exceeded', 'missing_order_evidence'}


def identity(policy):
    if policy not in POLICIES:
        raise ValueError('未知纸上重试策略')
    return dict(version=VERSION, policy=policy, intervalMs=1000, requireNewBook=True,
                oneFillPerMarket=True, sameInitialSide=True,
                newMethodSignals='continuous-from-checkpoint-v1')


def stats():
    return dict(checks=0, submissions=0, zeroFills=0, rejectedChecks=0, filledMarkets=0)


def attribution():
    return {key: dict(fills=0, wins=0, losses=0, pnl='0', peakPnl='0',
                     maxDrawdown='0', lossStreak=0, maxLossStreak=0)
            for key in ('first', 'continuous', 'resumed')}


class SignalCache:
    """One snapshot only; no network, history growth or account mutations."""
    def __init__(self):
        self.at = None
        self.results, self.calculations = {}, {}
        self.evaluations = 0

    def get(self, spec, market, books, feed, data, now, trail):
        at = (market['marketId'], now)
        if at != self.at:
            self.at = at
            self.results.clear()
            self.calculations.clear()
        key = json.dumps(spec, sort_keys=True, separators=(',', ':'))
        if key in self.results:
            return self.results[key]
        self.evaluations += 1
        if spec['mode'] == 'NEW':
            from .new_methods import evaluate_signal, reason_text
            from .new_methods_engine import NewMethodEngine
            if now < NewMethodEngine._checkpoint_us(spec, market):
                result = (None, '等待本场连续观察起点', {}, None, None)
            elif data.get('featureError'):
                result = (None, '特征模块异常，暂停开仓', {}, None, None)
            else:
                side, reason, features = evaluate_signal(spec, market, books, feed, data, now,
                    continuous=True, cache=self.calculations)
                cap = min(D(str(features.get('priceCap', '.50'))), price_cap(spec))
                result = (side, reason_text(reason), features, cap, None)
        elif spec['mode'] in ('window', 'engulfing'):
            result = (None, '等待新的同向阈值或吞没信号', {}, price_cap(spec),
                      trigger(spec, market, data, now))
        else:
            side, reason, features = direction(spec, market, feed, data, now, trail)
            if side and not ema_allows(spec, side, data, now):
                side, reason = None, '当前EMA方向不符合'
            result = (side, reason, features, price_cap(spec), None)
        self.results[key] = result
        return result


def book_stamp(book):
    # Receiver time advances even when a venue repeats the same source time.
    return [int((book or {}).get(k, 0)) for k in ('sourceUs', 'receivedUs')]


def new_state(market, side, now, ask):
    return dict(marketId=market['marketId'], side=side, phase='active',
                firstOpportunityUs=now, firstAsk=str(ask), lastAsk=str(ask),
                lastCheckUs=0, lastBook=None, checks=0, attempts=0, zeroFills=0,
                rejections=0, hadBreak=False, segment=1, lastReason=None)


def fill_group(state):
    return 'resumed' if state['hadBreak'] else 'continuous' if state['attempts'] or state['rejections'] else 'first'
