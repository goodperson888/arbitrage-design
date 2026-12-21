"""Prospective T092–T095 accounts using the existing paper money ledger.

Signal evaluation is deliberately isolated from the frozen original registry.
Only checkpoint evidence actually available at that time may create an intent.
"""
from copy import deepcopy
from decimal import Decimal as D

from .engine import SECOND, buy_budget
from .new_methods_features import fresh
from .inventory import InventoryEngine


def execution_model_version(delay_ms):
    return f'new-methods-full-budget-delay{delay_ms}-strict-age2000-fee0.07-v1'


class NewMethodEngine(InventoryEngine):
    def __init__(self, *args, execution_delay_ms=300, execution_group_id=None, **kwargs):
        if execution_delay_ms not in (300, 1000):
            raise ValueError('新方法仅支持冻结的300毫秒或1秒执行观察')
        self.execution_delay_ms = execution_delay_ms
        self.execution_model_version = execution_model_version(execution_delay_ms)
        self.execution_group_id = execution_group_id
        self.session_started_us = args[1] if len(args) > 1 else kwargs['started_us']
        super().__init__(*args, **kwargs)

    def _event(self, kind, now, account=None, **details):
        evidence_rows = [details.get('executionEvidence')]
        if account and account.get('position'):
            evidence_rows.append(account['position'].get('executionEvidence'))
        for evidence in evidence_rows:
            if isinstance(evidence, dict):
                evidence.update(model=self.execution_model_version,
                                plannedDelayMs=self.execution_delay_ms, sourceFutureToleranceMs=0)
                if evidence.get('sourceAgeMs') is not None and evidence['sourceAgeMs'] < 0:
                    evidence.setdefault('flags', []).append('book_stale_or_future')
                    evidence['flags'] = list(dict.fromkeys(evidence['flags']))
                    evidence['status'] = 'observed_anomaly'
        super()._event(kind, now, account, **details)
        self.buffer[-1]['metadata'].update(executionModelVersion=self.execution_model_version,
                                         executionDelayMs=self.execution_delay_ms)

    @staticmethod
    def _checkpoint_us(spec, market):
        if spec['family'] == 'T092':
            return market['startUs'] + spec.get('signalLagSeconds', 1) * SECOND
        return market['endUs'] - (spec['checkpoint'] - spec.get('checkpointOffsetSeconds', 1)) * SECOND

    def _probe(self, spec, market, books, feed, data, now):
        from .new_methods import evaluate_signal, books_at

        key = spec['id']
        checkpoint = self._checkpoint_us(spec, market)
        if key in self.probes or now < checkpoint:
            return
        # A late start or missed checkpoint never creates a historical order.
        reason = None
        if data.get('featureError'):
            reason = '特征模块异常，本场暂停开仓；原持仓继续结算'
        elif self.session_started_us > checkpoint or now >= checkpoint + SECOND:
            reason = '决策检查点已错过，不补历史订单'
        elif feed.get('timeSync', {}).get('status') != 'synced':
            reason = '检查点校时不可用，本场不补找'
        if reason:
            side, evidence = None, {}
        else:
            decision_books = books_at(data, market, checkpoint)
            side, reason, evidence = evaluate_signal(spec, market, decision_books, feed, data, checkpoint)
        from .new_methods import reason_text
        reason = reason_text(reason)
        eligible = [a['id'] for a in self.accounts.values() if a['rule'] == key
                    and not a['stopped'] and not a['position'] and not a['pending']
                    and a['availableUs'] <= checkpoint]
        self.probes[key] = dict(side=side, reason=reason, features=evidence or {},
                                checkpointUs=checkpoint, eligible=eligible)
        self._event('SIGNAL_EVALUATED', now, rule=key, side=side, reason=reason,
                    checkpointUs=checkpoint, features=evidence or {})

    def _decision(self, a, spec, market, books, feed, data, now):
        from .new_methods import books_at

        if a['stopped']:
            return '11档失败，账户已归档' if a.get('failureStopped') else '余额不足，账户已停止'
        if not market:
            return '等待市场'
        if data.get('featureError'):
            return '特征模块异常，暂停开仓；原持仓继续结算'
        self._probe(spec, market, books, feed, data, now)
        signal = self.probes.get(spec['id'])
        if not signal:
            return '等待本场固定决策检查点'
        if not signal['side']:
            return signal['reason'] or '检查点条件不满足，本场不补找'
        if a['id'] not in signal['eligible']:
            return '信号到达时账户占用或不可用，本场不排队'
        if a['position'] or a['pending']:
            return '已有持仓或待执行订单'
        flag = market['marketId']
        if flag in a['attempted']:
            return '本场已处理首次机会，不补单'
        if now >= market['endUs'] - 60 * SECOND:
            return '剩余不超过60秒，停止入场'
        checkpoint = signal['checkpointUs']
        sequence = spec['family'] == 'T092'
        at = now if sequence else checkpoint
        decision_books = books if sequence else books_at(data, market, checkpoint)
        side = signal['side']
        book = (decision_books or {}).get(side)
        cap = min(D(str(signal['features'].get('priceCap', '.50'))), D('.50').next_minus())
        if not sequence:
            a['attempted'].append(flag)
        if feed.get('timeSync', {}).get('status') != 'synced' or not fresh(book, at):
            return '决策盘口缺失、陈旧或校时无效'
        budget = D(2) ** a['step'] if a['sizing'] == 'martin11' else D(1)
        if D(a['cash']) < budget:
            a['stopped'], a['stopReason'] = True, '余额不足'
            self._finish_chain(a, 'stop')
            self._event('BANKROLL_STOP', now, a, budget=str(budget))
            return '余额不足下一档，账户停止'
        fill = self._quote_budget(book['asks'], budget, cap, now=at, side=side)
        if not fill:
            if sequence:
                return '等待当前注额限价内足额深度的首个秒级机会'
            a['noFills'] += 1
            self._event('RESIZE_REJECTED', now, a, marketId=flag, side=side,
                        budget=str(budget), features=signal['features'])
            return '当前注额深度不足，本场不补找'
        if sequence:
            a['attempted'].append(flag)
        a['pending'] = dict(market=deepcopy(market), side=side, budget=str(budget), cap=str(cap),
                            decisionUs=at, dueUs=at + self.execution_delay_ms * 1000,
                            decisionVwap=fill['vwap'], executionDelayMs=self.execution_delay_ms,
                            features=deepcopy(signal['features']))
        self._event('ATTEMPT', now, a, marketId=flag, side=side, budget=str(budget),
                    checkpointUs=checkpoint, executionDelayMs=self.execution_delay_ms)
        return f'已提交模拟订单，等待{self.execution_delay_ms}毫秒执行'

    @staticmethod
    def _quote_budget(levels, budget, cap, *, now=None, side=None):
        return buy_budget(levels, budget, cap)

    def _execute(self, a, market, books, feed, now):
        pending = a['pending']
        if now < pending['dueUs']:
            return
        if now >= pending['market']['endUs'] - 60 * SECOND:
            return self._no_fill(a, now, '执行时剩余不超过60秒', books.get(pending['side']), feed.get('timeSync'))
        if not fresh(books.get(pending['side']), now):
            return self._no_fill(a, now, '执行时盘口缺失、超过2秒或来自未来', books.get(pending['side']), feed.get('timeSync'))
        return super()._execute(a, market, books, feed, now)

    def state(self):
        result = super().state()
        result.update(version='new-methods-v1', newFamily=True, executionGroupId=self.execution_group_id,
                      executionDelayMs=self.execution_delay_ms, exportSupported=False,
                      executionModelVersion=self.execution_model_version,
                      groups={key: label for key, label in (
                          ('T092', '连续局序列'), ('T093', '距离概率'),
                          ('T094', '现货响应'), ('T095', '报价与成交流'))})
        for account in result['accounts']:
            account['executionDelayMs'] = self.execution_delay_ms
            account['executionModelVersion'] = self.execution_model_version
        return result
