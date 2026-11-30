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

REGISTRY = json.loads(Path(__file__).with_name('inventory_registry.json').read_text(encoding='utf-8'))
MODEL = dict(version=REGISTRY['version'], orderDelayMs=300, maxAgeMs=2000,
             maxSchedulerLatenessMs=1000, feeRate='.07', quantityStep='.01',
             bankroll='2047', levels=11, settlementHoldSeconds=60,
             gapDetection='skipped_market_or_worker_pause_over_10_seconds',
             entries='first_1u_probe_then_resize_once', registry=REGISTRY)
FINGERPRINT = hashlib.sha256(json.dumps(MODEL, sort_keys=True).encode()).hexdigest()


class InventoryEngine:
    def __init__(self, directory: Path, started_us: int, strategies=None):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.writer_lock = exclusive_lock(directory / 'writer.lock')
        self.journal = directory / 'accounts.ndjson'
        self.lock = threading.RLock()
        self.specs = {r['id']: r for r in (REGISTRY['strategies'] if strategies is None else strategies)}
        self.fingerprint = FINGERPRINT if strategies is None else hashlib.sha256(json.dumps(strategies, sort_keys=True).encode()).hexdigest()
        self.accounts, self.recent, self.buffer = {}, deque(maxlen=80), []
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
        try:
            for spec in self.specs.values():
                for sizing in ('fixed', 'martin11'):
                    a = self._new_account(spec, sizing, started_us)
                    self.accounts[a['id']] = a
            if self.journal.exists():
                with self.journal.open(encoding='utf-8') as stream:
                    for line in stream:
                        row = json.loads(line)
                        if row['fingerprint'] != self.fingerprint:
                            raise ValueError('新增候选规则指纹不匹配，保留原账本并暂停')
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
                        self.first_us = min(self.first_us, row['atUs'])
                        if row['type'] != 'CHECKPOINT':
                            self.recent.append({k: v for k, v in row.items() if k != 'account'})
            for a in self.accounts.values():
                if not a['registered']:
                    a['registered'] = True
                    self._event('ACCOUNT_STARTED', started_us, a)
            self._flush()
            self.public_state = self.state()
        except BaseException:
            self.writer_lock.close()
            raise

    def _new_account(self, spec, sizing, at):
        return dict(id=f'{REGISTRY["version"]}:{spec["id"]}:{sizing}', rule=spec['id'],
                    sizing=sizing, startedUs=at, registered=False, cash='2047', pnl='0', spent='0', fees='0',
                    wins=0, losses=0, lossStreak=0, maxLossStreak=0, segmentLossStreak=0, maxSegmentLossStreak=0,
                    step=0, maxBudget='0', peakPnl='0', maxDrawdown='0', cyclePnl='0', cycleTrades=0,
                    completedPnl='0', completedRounds=0, gapPnl='0', gapRounds=0,
                    failurePnl='0', capLossCycles=0, stopPnl='0', stopped=False, negativeWinCycles=0,
                    fills=0, noFills=0, pending=None, position=None, availableUs=0,
                    window=None, seenTrigger=None, attempted=[], gapPending=False, segmentResetPending=False, weekly={},
                    byOutcome={s: dict(wins=0, losses=0, pnl='0') for s in ('UP', 'DOWN')})

    def _event(self, kind, now, account=None, **details):
        row = dict(type=kind, atUs=now, fingerprint=self.fingerprint, **details)
        if account is not None:
            row.update(accountId=account['id'], account=deepcopy(account))
        self.buffer.append(row)
        if kind != 'CHECKPOINT':
            self.recent.append({k: v for k, v in row.items() if k != 'account'})

    def _flush(self):
        if not self.buffer:
            return
        with self.journal.open('a', encoding='utf-8') as stream:
            for row in self.buffer:
                stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        self.buffer.clear()

    def _checkpoint(self, now):
        self._event('CHECKPOINT', now, market=self.last_market, probes=self.probes,
                    labels=self.labels, coverage=self.coverage)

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
        for a in self.accounts.values():
            # A pre-gap holding still belongs to the previous segment. Count
            # its eventual loss there, then start the next segment at zero.
            if a['position']:
                a['segmentResetPending'] = True
            else:
                a['segmentLossStreak'] = 0
            if self.specs[a['rule']]['gapReset']:
                a['window'] = None
                if a['position']:
                    a['gapPending'] = True
                else:
                    self._finish_chain(a, 'gap')
            if a['pending']:
                self._no_fill(a, now, '数据断档，待执行单不补成交')
            self._event('DATA_GAP', now, a)

    def _no_fill(self, a, now, reason):
        p, a['pending'] = a['pending'], None
        a['noFills'] += 1
        self.reasons[a['id']] = reason
        self._event('NO_FILL', now, a, marketId=p['market']['marketId'], side=p['side'], reason=reason)

    def _execute(self, a, market, books, feed, now):
        p = a['pending']
        if now < p['dueUs']:
            return
        spec = self.specs[a['rule']]
        if now - p['dueUs'] > SECOND:
            return self._no_fill(a, now, '执行调度超过1秒')
        if not market or market['marketId'] != p['market']['marketId']:
            return self._no_fill(a, now, '市场切换')
        remaining = (market['endUs'] - now) / SECOND
        if now >= market['endUs'] or remaining < spec['minRemaining']:
            return self._no_fill(a, now, '执行时已超过入场截止')
        if feed.get('timeSync', {}).get('status') != 'synced':
            return self._no_fill(a, now, '执行时校时不可用')
        book = books.get(p['side'])
        if not fresh(book, now):
            return self._no_fill(a, now, '执行时盘口缺失或超过2秒')
        fill = buy_budget(book['asks'], D(p['budget']), D(p['cap']))
        if not fill:
            return self._no_fill(a, now, '执行时限价内深度不足完整预算')
        a['pending'] = None
        a['position'] = dict(p, **fill, executionUs=now, actualDelayMs=(now - p['decisionUs']) / 1000,
                             executionSourceUs=book['sourceUs'], executionReceivedUs=book['receivedUs'],
                             slippage=str(D(fill['vwap']) - D(p['decisionVwap'])))
        for key, delta in (('cash', -D(fill['cost'])), ('spent', D(fill['cost'])), ('fees', D(fill['fee']))):
            a[key] = str(D(a[key]) + delta)
        a['fills'] += 1
        a['maxBudget'] = str(max(D(a['maxBudget']), D(p['budget'])))
        week = week_key(now)
        a['weekly'][week] = a['weekly'].get(week, 0) + 1
        self._event('FILLED', now, a, marketId=market['marketId'], side=p['side'],
                    budget=p['budget'], slippage=a['position']['slippage'], **fill)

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
        a['gapPending'], a['position'] = False, None
        a['availableUs'] = max(label['receivedUs'], p['market']['endUs'] + 60 * SECOND)
        self._event('SETTLED', now, a, marketId=p['market']['marketId'], side=p['side'],
                    winner=label['winner'], won=won, pnl=str(pnl))

    def _probe(self, spec, market, books, feed, data, now):
        if spec['mode'] in ('window', 'engulfing'):
            return None
        side, _, features = direction(spec, market, feed, data, now, self.trail)
        key = f'{spec["id"]}|{side}'
        if not side or key in self.probes:
            return
        book = books.get(side)
        if not self._book_allowed(spec, book, now):
            return
        fill = buy_budget(book['asks'], D(1), self._cap(spec))
        if fill:
            self.probes[key] = dict(side=side, atUs=now, allowed=ema_allows(spec, side, data, now), features=features)
            # Persist rejected first opportunities too: a restart must not turn
            # an EMA rejection into a later, more favourable entry.
            self._event('PROBE_SEEN', now, rule=spec['id'], side=side, allowed=self.probes[key]['allowed'])

    @staticmethod
    def _cap(spec):
        # Prices are supplied as decimal strings; strict <.50 has an exact,
        # exclusive boundary rather than a binary floating epsilon.
        return D('.499999999999999999') if spec['strictCap'] else D('.50')

    @staticmethod
    def _book_allowed(spec, book, now):
        if not fresh(book, now) or not book['asks']:
            return False
        prices = [D(str(x[0])) for x in book['asks'] if D(str(x[1])) > 0 and D(str(x[0])) > 0]
        if not prices:
            return False
        best = min(prices)
        return D(str(spec['askMin'])) <= best < D('.50') if spec['strictCap'] else D(str(spec['askMin'])) <= best <= D('.50')

    def _decision(self, a, spec, market, books, feed, data, now):
        if a['stopped']:
            return '余额不足，账户已停止'
        if not market:
            return '等待市场'
        remaining = (market['endUs'] - now) / SECOND
        if not spec['minRemaining'] <= remaining <= spec['maxRemaining'] or now >= market['endUs']:
            return f'等待剩余{spec["maxRemaining"]}–{spec["minRemaining"]}秒'
        if feed.get('timeSync', {}).get('status') != 'synced':
            return '校时未就绪或已过期'
        if a['window'] and not a['position'] and now >= a['window']['expiresUs']:
            a['window'] = None
            self._event('WINDOW_ENDED', now, a)
        if spec['mode'] in ('window', 'engulfing'):
            signal = trigger(spec, market, data, now)
            key = market['marketId']
            if signal and a['seenTrigger'] != key:
                a['seenTrigger'] = key
                if not a['window'] and not a['position'] and not a['pending']:
                    horizon = spec.get('horizon', 1)
                    a['window'] = dict(side=signal['side'], targetStartUs=market['startUs'],
                                       expiresUs=market['startUs'] + horizon * ROUND if horizon else 2 ** 63 - 1)
                self._event('TRIGGER_SEEN', now, a)
            if not a['window']:
                return '等待新的同向阈值或吞没信号'
            side, features = a['window']['side'], dict(window=a['window'])
        else:
            side, reason, features = direction(spec, market, feed, data, now, self.trail)
            if not side:
                return reason
        if a['position'] or a['pending']:
            return '已有持仓或待执行订单'
        if now < a['availableUs']:
            return '等待官方结果和结束后60秒资金释放'
        flag = f'{market["marketId"]}|{side}'
        if flag in a['attempted']:
            return '本场该方向已提交，不补单'
        probe = None if spec['mode'] in ('window', 'engulfing') else self.probes.get(f'{spec["id"]}|{side}')
        if spec['mode'] not in ('window', 'engulfing') and not probe:
            return '等待首个1U可成交机会'
        if probe and not probe['allowed']:
            return '首个机会被EMA拒绝，本场该方向不补找'
        if probe and probe['atUs'] != now:
            return '首个可成交机会已过去，不在本场补找'
        budget = D(2) ** a['step'] if a['sizing'] == 'martin11' else D(1)
        if D(a['cash']) < budget:
            a['stopped'] = True
            self._finish_chain(a, 'stop')
            self._event('BANKROLL_STOP', now, a, budget=str(budget))
            return '余额不足下一档，账户停止'
        book = books.get(side)
        if not self._book_allowed(spec, book, now):
            return '盘口陈旧或卖一不在入场范围'
        if not buy_budget(book['asks'], D(1), self._cap(spec)):
            return '等待首个1U完整深度机会'
        # Historical funding models resized the first 1U candidate once. Do
        # not keep searching later favourable depth after a resized rejection.
        a['attempted'].append(flag)
        fill = buy_budget(book['asks'], budget, self._cap(spec))
        if not fill:
            a['noFills'] += 1
            self._event('RESIZE_REJECTED', now, a, marketId=market['marketId'], side=side, budget=str(budget))
            return '当前倍投金额深度不足，本场该方向不补单'
        a['pending'] = dict(market=market, side=side, budget=str(budget), cap=str(self._cap(spec)),
                            decisionUs=now, dueUs=now + 300_000, decisionVwap=fill['vwap'], features=features)
        self._event('ATTEMPT', now, a, marketId=market['marketId'], side=side, budget=str(budget))
        return '已提交模拟订单，等待300毫秒执行'

    def tick(self, market, books, feed, data, labels, now):
        with self.lock:
            if self.failure or self.closed:
                return
            try:
                started = perf_counter()
                self.labels.update(labels)
                if labels:
                    self._event('LABELS_RECEIVED', now, labels=labels)
                changed = market and (not self.last_market or market['marketId'] != self.last_market['marketId'])
                gap = now - self.last_tick > 10 * SECOND or bool(changed and self.last_market and market['startUs'] != self.last_market['endUs'])
                if gap:
                    self._gap(now)
                for a in self.accounts.values():
                    self._settle(a, now)
                self.last_tick = now
                if changed:
                    self.last_market, self.probes = dict(market), {}
                    for a in self.accounts.values():
                        a['attempted'] = []
                for a in self.accounts.values():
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
                    for a in self.accounts.values():
                        self.reasons[a['id']] = self._decision(a, self.specs[a['rule']], market, books, feed, data, now)
                    # At most one shared compressed snapshot per second, never
                    # one copy per account. Account journals reference atUs.
                    if market:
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
                    held = {a['position']['market']['marketId'] for a in self.accounts.values() if a['position']}
                    self.labels = {k: v for k, v in self.labels.items() if k in held or v['receivedUs'] >= now - ROUND}
                periodic = new_grid and grid % 60 == 0
                if self.buffer or periodic:
                    self._checkpoint(now)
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
        return [deepcopy(p['market']) for a in self.accounts.values() for p in (a['pending'], a['position']) if p]

    def state(self):
        rows = []
        for a in self.accounts.values():
            r = {k: deepcopy(v) for k, v in a.items() if k not in ('attempted', 'registered', 'seenTrigger')}
            n = a['wins'] + a['losses']
            r.update(name=self.specs[a['rule']]['name'], group=self.specs[a['rule']]['group'],
                     winRate=a['wins'] / n if n else None,
                     nextBudget=str(D(2) ** a['step'] if a['sizing'] == 'martin11' else D(1)),
                     reason=self.reasons.get(a['id'], '等待行情'), unfinishedPnl=a['cyclePnl'])
            rows.append(r)
        return dict(enabled=True, version=REGISTRY['version'], fingerprint=self.fingerprint,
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
