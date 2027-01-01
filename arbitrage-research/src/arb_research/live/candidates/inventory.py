"""Additive T087 portfolio: isolated paper journals sharing existing market data."""
from collections import deque
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D
import gzip
import hashlib
import json
import os
from pathlib import Path
import threading
from time import perf_counter
from uuid import uuid4

from ...platform_io import exclusive_lock
from ..log_storage import partition_lock
from .engine import SECOND, buy_budget, fresh, week_key
from .inventory_signals import ROUND, direction, ema_allows, trigger
from ...portable_strategy.liquidity import book_allowed, price_cap
from ...portable_strategy.runtime import probe as portable_probe, decide as portable_decide
from .governance import failure_stop, metadata, public_account
from . import gap_paths
from itertools import chain
from ..execution_quality import execution_evidence
from ..journal_resume import JournalResume

REGISTRY = json.loads(Path(__file__).with_name('inventory_registry.json').read_text(encoding='utf-8'))
MODEL = dict(version=REGISTRY['version'], orderDelayMs=300, maxAgeMs=2000,
             maxSchedulerLatenessMs=1000, feeRate='.07', quantityStep='.01',
             bankroll='2047', levels=11, settlementHoldSeconds=60,
             gapDetection='skipped_market_or_worker_pause_over_10_seconds',
             entries='first_1u_probe_then_resize_once', registry=REGISTRY)
FINGERPRINT = hashlib.sha256(json.dumps(MODEL, sort_keys=True).encode()).hexdigest()


class InventoryEngine:
    def __init__(self, directory: Path, started_us: int, strategies=None, *,
                 stop_after_failure=False, batch_id="existing-inventory",
                 batch_label="原81候选", definition_version="T087-v1",
                 account_namespace=None, record_observations=True, execution_identity=None):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.writer_lock = exclusive_lock(directory / 'writer.lock')
        self.journal = directory / 'accounts.ndjson'
        self.stop_after_failure = bool(stop_after_failure)
        # Runtime-only descriptors for independent paper diagnostics; these do
        # not enter account journals or change sizing/settlement semantics.
        self.initial_capital = MODEL['bankroll']
        self.amount_mode = 'budget'
        self.batch_id, self.batch_label = batch_id, batch_label
        self.definition_version = definition_version
        self.account_namespace = account_namespace or REGISTRY['version']
        self.record_observations = bool(record_observations)
        self.lock = threading.RLock()
        self.specs = {r['id']: r for r in (REGISTRY['strategies'] if strategies is None else strategies)}
        self.fingerprint = FINGERPRINT if strategies is None else hashlib.sha256(json.dumps(strategies, sort_keys=True).encode()).hexdigest()
        if execution_identity is not None:
            self.fingerprint = hashlib.sha256(json.dumps(dict(strategies=list(self.specs.values()),
                execution=execution_identity), sort_keys=True).encode()).hexdigest()
        self.accounts, self.recent, self.buffer = {}, deque(maxlen=80), []
        self.controls = {}
        self.last_flush_ms = 0
        self.defer_flush = None
        self.last_rejections = {}
        self.probes, self.labels, self.reasons = {}, {}, {}
        self.last_market = None
        self.last_tick = started_us
        self.first_us = started_us
        self.last_grid = None
        self.trail = deque(maxlen=65)
        self.failure = None
        self.coverage = dict(ticks=0, missedSeconds=0, gaps=0, freshBothBookSeconds=0)
        self.observation, self.partition = None, None
        self.observation_lock = None
        self.observation_feature_key = None
        self.closed = False
        self._resume = JournalResume(self.journal, f'inventory-v1:{self.account_namespace}:{self.fingerprint}')
        try:
            for spec in self.specs.values():
                for sizing in ('fixed', 'martin11'):
                    a = self._new_account(spec, sizing, started_us)
                    self.accounts[a['id']] = a
            if self.journal.exists():
                for row in self._resume.rows():
                    if row['fingerprint'] != self.fingerprint:
                        raise ValueError('新增候选规则指纹不匹配，保留原账本并暂停')
                    if row['type'] == 'GAP_CONTROL':
                        b = row['control']
                        if b['id'] != row['parent']+'|keep' or row['parent'] not in self.accounts:
                            raise ValueError('断档对照账户不匹配')
                        self.controls[row['parent']] = b
                        continue
                    if 'account' in row:
                        a = row['account']
                        if a['id'] not in self.accounts:
                            raise ValueError('未知新增候选账户')
                        self.accounts[a['id']] = a
                    if row['type'] == 'CHECKPOINT':
                        self.last_market = row['market']
                        self.last_tick = row['atUs']
                        self.probes = row['probes']
                        self.labels = row['labels']
                        self.coverage = row['coverage']
                        self._restore_checkpoint(row)
                    self.first_us = min(self.first_us, row['atUs'])
                    if row['type'] != 'CHECKPOINT':
                        if 'accountId' in row:
                            self._remember_rejection(row['type'], row['atUs'], row['accountId'], row)
                        self.recent.append({k: v for k, v in row.items() if k != 'account'})
            for a in self._paths():
                if not a['registered']:
                    a['registered'] = True
                    self._event('ACCOUNT_STARTED', started_us, a)
                self._apply_failure_stop(a, started_us)
            self._flush()
            self.public_state = self.state()
            self._resume.validated = True
            self._resume.save(force=True)
        except BaseException:
            self.writer_lock.close()
            raise

    def _paths(self):
        return chain(self.accounts.values(), getattr(self,'controls',{}).values())

    def _new_account(self, spec, sizing, at):
        return dict(id=f'{self.account_namespace}:{spec["id"]}:{sizing}', rule=spec['id'],
                    sizing=sizing, startedUs=at, registered=False, cash='2047', pnl='0', spent='0', fees='0',
                    wins=0, losses=0, lossStreak=0, maxLossStreak=0, segmentLossStreak=0, maxSegmentLossStreak=0,
                    step=0, maxBudget='0', peakPnl='0', maxDrawdown='0', cyclePnl='0', cycleTrades=0,
                    completedPnl='0', completedRounds=0, gapPnl='0', gapRounds=0,
                    failurePnl='0', capLossCycles=0, stopPnl='0', stopped=False, negativeWinCycles=0,
                    fills=0, noFills=0, pending=None, position=None, availableUs=0,
                    window=None, seenTrigger=None, attempted=[], gapPending=False, segmentResetPending=False, weekly={},
                    byOutcome={s: dict(wins=0, losses=0, pnl='0') for s in ('UP', 'DOWN')})

    def _remember_rejection(self, kind, now, key, details):
        # Only use events already returned by the journal resume index.
        if kind in ('NO_FILL', 'RESIZE_REJECTED'):
            self.last_rejections[key] = dict(atUs=now, reason=details.get('reason') or '限价内深度不足',
                                             side=details.get('side'), rules=details.get('executionRules'))

    def _event(self, kind, now, account=None, **details):
        if account:
            self._remember_rejection(kind, now, account['id'], details)
        row = dict(type=kind, atUs=now, fingerprint=self.fingerprint, **details)
        row['metadata'] = metadata(account or {}, batch_id=self.batch_id,
                                   definition_version=self.definition_version,
                                   stop_after_failure=self.stop_after_failure, label=self.batch_label)
        if account is not None:
            row.update(accountId=account['id'], account=deepcopy(account))
        self.buffer.append(row)
        if account and 'forkUs' in account:
            # Execution subclasses still enrich the buffered event. Strip the
            # normal account keys at flush so analytics never double count it.
            return
        diagnostics = getattr(self, 'execution_diagnostics', None)
        if diagnostics is not None:
            diagnostics.event(self, row)
        if kind != 'CHECKPOINT':
            self.recent.append({k: v for k, v in row.items() if k != 'account'})

    def _apply_failure_stop(self, a, now):
        if failure_stop(a, now, self.stop_after_failure):
            if a['pending']:
                self._no_fill(a, now, '11档失败归档，取消尚未执行的模拟订单')
            self.reasons[a['id']] = '11档失败，账户已归档；持仓继续结算'
            self._event('FAILURE_STOP', now, a, reason='11档失败')

    def _flush(self):
        if not self.buffer:
            return
        started = perf_counter()
        with self.journal.open('ab') as stream:
            for row in self.buffer:
                if 'forkUs' in (row.get('account') or {}):
                    row = dict(type='GAP_CONTROL', atUs=row['atUs'], fingerprint=self.fingerprint,
                               parent=row['accountId'].removesuffix('|keep'), control=row['account'], metadata=row['metadata'])
                encoded = (json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')
                offset = stream.tell()
                stream.write(encoded)
                self._resume.note(row, offset, encoded)
            stream.flush()
            os.fsync(stream.fileno())
        self.buffer.clear()
        self._resume.save()
        self.last_flush_ms = (perf_counter() - started) * 1000

    def _checkpoint(self, now):
        self._event('CHECKPOINT', now, market=self.last_market, probes=self.probes,
                    labels=self.labels, coverage=self.coverage, **self._checkpoint_extra())

    def _checkpoint_extra(self):
        return {}

    def _restore_checkpoint(self, row):
        pass

    def _finish_chain(self, a, kind):
        key = dict(win='completedPnl', gap='gapPnl', failure='failurePnl', stop='stopPnl')[kind]
        a[key] = str(D(a[key]) + D(a['cyclePnl']))
        if kind == 'win':
            a['completedRounds'] += 1
            a['negativeWinCycles'] += int(D(a['cyclePnl']) < 0)
        elif kind == 'gap':
            a['gapRounds'] += int(a['cycleTrades'] > 0)
        elif kind == 'failure':
            a['capLossCycles'] += 1
        a['cyclePnl'], a['cycleTrades'] = '0', 0
        if kind != 'stop':
            a['step'] = 0

    def _gap(self, now):
        self.coverage['gaps'] += 1
        if hasattr(self, 'controls'):
            for a in self.accounts.values():
                if self.specs[a['rule']]['gapReset'] and a['id'] not in self.controls:
                    b = gap_paths.fork(a,now)
                    if b:
                        self.controls[a['id']] = b
        for a in self._paths():
            # A pre-gap holding still belongs to the previous segment. Count
            # its eventual loss there, then start the next segment at zero.
            if a['position']:
                a['segmentResetPending'] = True
            else:
                a['segmentLossStreak'] = 0
            if self.specs[a['rule']]['gapReset']:
                a['window'] = None
                if 'forkUs' not in a:
                    if a['position']:
                        a['gapPending'] = True
                    else:
                        self._finish_chain(a, 'gap')
            if a['pending']:
                self._no_fill(a, now, '数据断档，待执行单不补成交')
            self._event('DATA_GAP', now, a)

    def _no_fill(self, a, now, reason, book=None, time_sync=None):
        p, a['pending'] = a['pending'], None
        a['noFills'] += 1
        self.reasons[a['id']] = reason
        self._event('NO_FILL', now, a, marketId=p['market']['marketId'], side=p['side'], reason=reason,
                    executionEvidence=execution_evidence(p, book, now, reason=reason, time_sync=time_sync))

    def _execution_quote(self, book, budget, cap):
        return buy_budget(book['asks'], D(budget), D(cap))

    def _execute(self, a, market, books, feed, now):
        p = a['pending']
        if now < p['dueUs']:
            return
        book = books.get(p['side'])
        spec = self.specs[a['rule']]
        if now - p['dueUs'] > SECOND:
            return self._no_fill(a, now, '执行调度超过1秒', book, feed.get('timeSync'))
        if not market or market['marketId'] != p['market']['marketId']:
            return self._no_fill(a, now, '市场切换', book, feed.get('timeSync'))
        remaining = (market['endUs'] - now) / SECOND
        if now >= market['endUs'] or remaining < spec['minRemaining']:
            return self._no_fill(a, now, '执行时已超过入场截止', book, feed.get('timeSync'))
        if feed.get('timeSync', {}).get('status') != 'synced':
            return self._no_fill(a, now, '执行时校时不可用', book, feed.get('timeSync'))
        if not fresh(book, now):
            return self._no_fill(a, now, '执行时盘口缺失或超过2秒', book, feed.get('timeSync'))
        fill = self._execution_quote(book, p['budget'], p['cap'])
        if not fill:
            return self._no_fill(a, now, '执行时限价内深度不足完整预算', book, feed.get('timeSync'))
        a['pending'] = None
        a['position'] = dict(p, **fill, executionUs=now, actualDelayMs=(now - p['decisionUs']) / 1000,
                             executionEvidence=execution_evidence(p, book, now, fill=fill, time_sync=feed.get('timeSync')),
                             executionSourceUs=book['sourceUs'], executionReceivedUs=book['receivedUs'],
                             slippage=str(D(fill['vwap']) - D(p['decisionVwap'])))
        for key, delta in (('cash', -D(fill['cost'])), ('spent', D(fill['cost'])), ('fees', D(fill['fee']))):
            a[key] = str(D(a[key]) + delta)
        a['fills'] += 1
        a['maxBudget'] = str(max(D(a['maxBudget']), D(p['budget'])))
        week = week_key(now)
        a['weekly'][week] = a['weekly'].get(week, 0) + 1
        self._event('FILLED', now, a, marketId=market['marketId'], side=p['side'],
                    budget=p['budget'], slippage=a['position']['slippage'], **fill,
                    executionEvidence=a['position']['executionEvidence'])

    def _advance_round(self, a, won):
        cap = not won and a['sizing'] == 'martin11' and a['step'] == 10
        if won:
            self._finish_chain(a, 'win')
        elif cap:
            self._finish_chain(a, 'failure')
        elif a['sizing'] == 'martin11':
            a['step'] += 1
        if a['gapPending'] and not won and not cap:
            self._finish_chain(a, 'gap')
        if won or cap or a['gapPending']:
            a['window'] = None

    def _settle(self, a, now):
        p = a['position']
        label = self.labels.get(p['market']['marketId']) if p else None
        if not label or now < max(label['receivedUs'], p['market']['endUs'] + 60 * SECOND):
            return
        won = p['side'] == label['winner']
        payout = D(p['quantity']) if won else D(0)
        pnl = payout - D(p['cost'])
        a['cash'], a['pnl'] = str(D(a['cash']) + payout), str(D(a['pnl']) + pnl)
        a['cyclePnl'] = str(D(a['cyclePnl']) + pnl)
        a['cycleTrades'] += 1
        a['wins' if won else 'losses'] += 1
        for current, maximum in (('lossStreak', 'maxLossStreak'), ('segmentLossStreak', 'maxSegmentLossStreak')):
            a[current] = 0 if won else a[current] + 1
            a[maximum] = max(a[maximum], a[current])
        if a.get('segmentResetPending'):
            a['segmentLossStreak'], a['segmentResetPending'] = 0, False
        a['peakPnl'] = str(max(D(a['peakPnl']), D(a['pnl'])))
        a['maxDrawdown'] = str(max(D(a['maxDrawdown']), D(a['peakPnl']) - D(a['pnl'])))
        stats = a['byOutcome'][p['side']]
        stats['wins' if won else 'losses'] += 1
        stats['pnl'] = str(D(stats['pnl']) + pnl)
        self._advance_round(a, won)
        a['gapPending'], a['position'] = False, None
        a['availableUs'] = max(label['receivedUs'], p['market']['endUs'] + 60 * SECOND)
        self._event('SETTLED', now, a, marketId=p['market']['marketId'], side=p['side'],
                    winner=label['winner'], won=won, pnl=str(pnl))
        self._apply_failure_stop(a, now)

    def _probe(self, spec, market, books, feed, data, now):
        result = portable_probe(spec, market, books, feed, data, now, self.trail, self.probes)
        if result:
            first = result['probe']
            # Persist rejected first opportunities before any later decision.
            self._event('PROBE_SEEN', now, rule=spec['id'], side=first['side'], allowed=first['allowed'])

    _cap = staticmethod(price_cap)
    _book_allowed = staticmethod(book_allowed)

    def _decision(self, a, spec, market, books, feed, data, now):
        return portable_decide(
            a, spec, market, books, feed, data, now, self.trail, self.probes,
            emit=lambda kind, **details: self._event(kind, now, a, **details),
            finish_chain=lambda reason: self._finish_chain(a, reason))

    def _explain_probe(self, reason, spec, market, books, feed, data, now):
        # A diagnostic only. Never mark a probe, re-quote or retry here.
        if reason != '等待首个1U可成交机会':
            return reason
        side, _, _ = direction(spec, market, feed, data, now, self.trail)
        book = books.get(side)
        if not fresh(book, now) or not book.get('asks'):
            return f'{reason} · {side}盘口缺失、陈旧或时间无效'
        if not book_allowed(spec, book, now):
            return f'{reason} · {side}卖一不在入场范围'
        if getattr(self, 'venue_model', None):
            meta = feed.get('executionMetadata') or {}
            if meta.get('status') != 'ready':
                return f'{reason} · 等待有效费率及执行参数'
        return f'{reason} · {side}限价内深度未通过1U检查'

    def tick(self, market, books, feed, data, labels, now):
        with self.lock:
            if self.failure or self.closed:
                return
            try:
                started = perf_counter()
                self.last_flush_ms = 0
                self.labels.update(labels)
                if labels:
                    self._event('LABELS_RECEIVED', now, labels=labels)
                changed = market and (not self.last_market or market['marketId'] != self.last_market['marketId'])
                gap = now - self.last_tick > 10 * SECOND or bool(changed and self.last_market and market['startUs'] != self.last_market['endUs'])
                if gap:
                    self._gap(now)
                for a in self._paths():
                    self._settle(a, now)
                self.last_tick = now
                if changed:
                    self.last_market, self.probes = dict(market), {}
                    for a in self._paths():
                        a['attempted'] = []
                for a in self._paths():
                    if a['pending']:
                        self._execute(a, market, books, feed, now)
                grid = now // SECOND
                new_grid = grid != self.last_grid
                if new_grid:
                    self.coverage['ticks'] += 1
                    if self.last_grid is not None:
                        self.coverage['missedSeconds'] += max(0, grid - self.last_grid - 1)
                    self.last_grid = grid
                    self.coverage['freshBothBookSeconds'] += int(all(fresh(books.get(s), now) for s in ('UP', 'DOWN')))
                    spot = feed.get('spot')
                    if fresh(spot, now):
                        self.trail.append(dict(spot))
                    healthy = feed.get('timeSync', {}).get('status') == 'synced'
                    if market and healthy:
                        for spec in self.specs.values():
                            remaining = (market['endUs'] - now) / SECOND
                            if spec['minRemaining'] <= remaining <= spec['maxRemaining']:
                                self._probe(spec, market, books, feed, data, now)
                    diagnostics = getattr(self, 'execution_diagnostics', None)
                    if market and diagnostics is not None and getattr(self, 'diagnostic_source', '') == 'inventory':
                        diagnostics.stages(self, market, books, feed, data, now)
                    for a in self._paths():
                        spec = self.specs[a['rule']]
                        reason = self._decision(a, spec, market, books, feed, data, now)
                        self.reasons[a['id']] = self._explain_probe(reason, spec, market, books, feed, data, now)
                        diagnostics = getattr(self, 'execution_diagnostics', None)
                        if diagnostics is not None and 'forkUs' not in a:
                            diagnostics.check(self, a, now, self.reasons[a['id']])
                    # At most one shared compressed snapshot per second, never
                    # one copy per account. Account journals reference atUs.
                    if market and self.record_observations:
                        partition = datetime.fromtimestamp(now / SECOND, timezone.utc).strftime('%Y-%m-%d/%H')
                        if partition != self.partition:
                            self._close_observation()
                            path = self.directory / 'observations' / f'{partition}.part-{uuid4().hex}.ndjson.gz'
                            path.parent.mkdir(parents=True, exist_ok=True)
                            self.observation_lock = partition_lock(path)
                            try:
                                self.observation = gzip.open(path, 'xt', encoding='utf-8', compresslevel=3)
                            except BaseException:
                                self._close_observation()
                                raise
                            self.partition = partition
                            self.observation_feature_key = None
                        feature_key = tuple((k, v[-1]['barEndUs'] if v else 0) for k, v in sorted(data.get('rows', {}).items()))
                        observation = dict(atUs=now, market=market, books=books,
                                           spot=feed.get('spot'), timeSync=feed.get('timeSync'),
                                           anchor=feed.get('opens', {}).get(str(market['startUs'])))
                        if feature_key != self.observation_feature_key:
                            observation['features'] = data
                            self.observation_feature_key = feature_key
                        self.observation.write(json.dumps(observation, separators=(',', ':')) + '\n')
                        self.observation.flush()
                    # Labels for held positions must never be evicted by age.
                    held = {a['position']['market']['marketId'] for a in self._paths() if a['position']}
                    self.labels = {k: v for k, v in self.labels.items() if k in held or v['receivedUs'] >= now - ROUND}
                periodic = new_grid and grid % 60 == 0
                if self.buffer or periodic:
                    self._checkpoint(now)
                    if self.defer_flush is not None:
                        self.defer_flush(self, started)
                        return
                    self._flush()
                    self.coverage['lastTickMs'] = (perf_counter() - started) * 1000
                    self.public_state = self.state()
                elif new_grid:
                    self.coverage['lastTickMs'] = (perf_counter() - started) * 1000
                    self.public_state = self.state()
            except Exception as exc:
                self.failure = f'{type(exc).__name__}: {exc}'
                self.public_state = self.state()
                raise

    def open_markets(self):
        return [deepcopy(p['market']) for a in self._paths() for p in (a['pending'], a['position']) if p]

    def state(self):
        rows = []
        previous = {a['id']: a for a in getattr(self, 'public_state', {}).get('accounts', ())}
        for a in self.accounts.values():
            r = public_account(a, batch_id=self.batch_id, definition_version=self.definition_version,
                               stop_after_failure=self.stop_after_failure, label=self.batch_label,
                               previous=previous.get(a['id']))
            recent = self.last_rejections.get(a['id'])
            persisted = r.get('lastExecutionRejection') or {}
            if recent and recent['atUs'] >= persisted.get('atUs', 0):
                r['lastExecutionRejection'] = {**recent, **persisted}
            for key in ('attempted', 'registered', 'seenTrigger'):
                r.pop(key, None)
            r.setdefault('initialCapital', '2047')
            n = a['wins'] + a['losses']
            r.update(name=self.specs[a['rule']]['name'], group=self.specs[a['rule']]['group'],
                     winRate=a['wins'] / n if n else None,
                     nextBudget=str(D(2) ** a['step'] if a['sizing'] == 'martin11' else D(1)),
                     reason=self.reasons.get(a['id'], '等待行情'), unfinishedPnl=a['cyclePnl'])
            if a['sizing']=='martin11' and self.specs[a['rule']]['gapReset']:
                r['gapPair'] = gap_paths.projection(a,self.controls.get(a['id']))
            rows.append(r)
        return dict(enabled=True, version=REGISTRY['version'], fingerprint=self.fingerprint,
                    batchId=self.batch_id, label=self.batch_label,
                    definitionVersion=self.definition_version, observedAtUs=self.last_tick,
                    groups=REGISTRY['groups'], definitions=list(self.specs.values()), firstRecordedUs=self.first_us,
                    failure=self.failure, coverage=dict(self.coverage), accounts=rows,
                    recentEvents=list(self.recent)[-40:])

    def close(self):
        with self.lock:
            if self.closed:
                return
            try:
                self._checkpoint(self.last_tick)
                self._flush()
                self._resume.save(force=True)
            finally:
                try:
                    self._close_observation()
                finally:
                    self.closed = True
                    self.writer_lock.close()

    def _close_observation(self):
        try:
            if self.observation:
                self.observation.close()
        finally:
            self.observation, self.partition = None, None
            if self.observation_lock:
                self.observation_lock.close()
                self.observation_lock = None
