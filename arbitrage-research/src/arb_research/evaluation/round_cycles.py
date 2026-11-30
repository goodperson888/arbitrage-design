"""T078 stateful rounds: fixed-side reversal to first win, or one flip entry."""
from collections import Counter
import json

from .direction_reversion import ROUND
from ..data_access.alignment import book_at
from ..execution.budget import buy_budget

SECOND = 1_000_000


def direction(bar):
    if bar is None or bar['close'] == bar['open']:
        return None
    return 'UP' if bar['close'] > bar['open'] else 'DOWN'


def trigger(case, rule, source, bars, lag_seconds=1):
    """A new threshold crossing needs an observed opposite-side boundary."""
    k = {'R2': 2, 'R3': 3, 'F1': 1}[rule]
    if source == 'binance_closed':
        reference = case['proxyPreviousSide']
        if reference is None or case['proxyRunLengthCapped5'] != k:
            return None
        boundary = direction(bars.get(case['startUs'] - (k+1)*ROUND))
        if boundary is None or boundary == reference:
            return None
        ready = case['startUs'] + lag_seconds*SECOND
    elif source == 'official':
        if case['runLength'] != k:
            return None
        required = case['historyAvailabilityUs'][:k+1]
        if len(required) != k+1 or any(t is None for t in required):
            return None
        reference = case['previousWinner']
        ready = max([case['startUs'], *required])
    else:
        raise ValueError('unknown direction source')
    side = reference if rule == 'F1' else ('DOWN' if reference == 'UP' else 'UP')
    return {'side': side, 'readyUs': ready, 'referenceSide': reference,
            'marketId': case['marketId'], 'source': source}


class BookTape:
    def __init__(self, rows):
        self.rows = {s: sorted((r for r in rows if r['outcome'] == s),
                               key=lambda r: (r['received_us'], r['source_us'])) for s in ('UP', 'DOWN')}
        self.times = {s: [r['received_us'] for r in rs] for s, rs in self.rows.items()}
        self.decoded = {}
        self.orders = {}

    def at(self, side, us):
        return book_at(self.rows[side], self.times[side], us)

    def levels(self, row):
        key = id(row)
        if key not in self.decoded:
            self.decoded[key] = [[float(p), float(q)] for p, q in json.loads(row['asks_json'])
                                 if 0 < float(p) < .5 and float(q) > 0]
        return self.decoded[key]

    def order(self, case, side, ready, budget, delay_ms):
        start = max(case['startUs'], (ready+SECOND-1)//SECOND*SECOND)
        key = (side, start, budget, delay_ms)
        if key not in self.orders:
            self.orders[key] = self._order(case, side, start, budget, delay_ms)
        return self.orders[key]

    def _order(self, case, side, at, budget, delay_ms):
        counts = Counter()
        for now in range(at, case['endUs'], SECOND):
            planned_book = self.at(side, now)
            if planned_book is None:
                counts['decision_stale_or_missing_seconds'] += 1
                continue
            if not 0 < float(planned_book['best_ask']) < .5:
                counts['decision_price_outside_seconds'] += 1
                continue
            planned = self.levels(planned_book)
            if buy_budget(planned, budget) is None:
                counts['decision_insufficient_budget_depth_seconds'] += 1
                continue
            counts['submitted'] = 1
            execution = now+delay_ms*1000
            actual_book = self.at(side, execution) if execution < case['endUs'] else None
            if actual_book is None:
                counts['execution_stale_missing_or_closed'] = 1
                return None, dict(counts)
            actual = self.levels(actual_book)
            fill = buy_budget(actual, budget)
            if fill is None:
                counts['execution_insufficient_budget_depth'] = 1
                return None, dict(counts)
            counts['filled'] = 1
            return {'marketId': case['marketId'], 'startUs': case['startUs'], 'endUs': case['endUs'],
                    'day': case['day'], 'split': case['split'], 'side': side,
                    'winner': case['winner'], 'won': side == case['winner'],
                    'labelAvailableUs': case['labelAvailableUs'],
                    'decisionUs': now, 'executionUs': execution, 'budget': budget,
                    'remaining': (case['endUs']-now)/SECOND,
                    'decisionLevels': planned, 'levels': actual,
                    'decisionBookSourceUs': planned_book['source_us'],
                    'decisionBookReceivedUs': planned_book['received_us'],
                    'bookSourceUs': actual_book['source_us'], 'bookReceivedUs': actual_book['received_us'],
                    **fill}, dict(counts)
        counts['no_eligible_decision'] = 1
        return None, dict(counts)


class CycleAccount:
    def __init__(self, rule, sizing='fixed', capital=100., delay_ms=300):
        if rule not in ('R2', 'R3', 'F1') or sizing not in ('fixed', 'martin11'):
            raise ValueError('unknown cycle rule or sizing')
        if rule == 'F1' and sizing != 'fixed':
            raise ValueError('one-shot following has no implicit martingale')
        self.rule, self.sizing, self.capital, self.delay_ms = rule, sizing, capital, delay_ms
        self.cycle = self.pending = None
        self.ledger, self.cycles, self.audit = [], [], Counter()
        self.pnl = self.spent = self.fees = self.peak = self.drawdown = 0.
        self.streak = self.max_streak = self.next_cycle = 0
        self.previous_end = None
        self.stopped = False

    def _close(self, status, at):
        self.cycles.append({**self.cycle, 'status': status, 'endedUs': at})
        self.audit['cycles_'+status] += 1
        self.cycle = None

    def _settle(self, now):
        if self.pending is None or self.pending['releaseUs'] > now:
            return
        e, self.pending = self.pending, None
        net = (e['quantity'] if e['won'] else 0.)-e['cost']
        self.pnl += net; self.spent += e['cost']; self.fees += e['fee']
        self.peak = max(self.peak, self.pnl)
        self.drawdown = max(self.drawdown, self.peak-self.pnl)
        self.streak = 0 if e['won'] else self.streak+1
        self.max_streak = max(self.max_streak, self.streak)
        self.cycle['trades'] += 1
        self.cycle['pnl'] += net
        self.cycle['losses'] += int(not e['won'])
        self.ledger.append({**e, 'pnl': net, 'cumulativePnl': self.pnl,
                            'cyclePnlAfterSettlement': self.cycle['pnl'],
                            'cashAfterSettlement': self.capital+self.pnl})
        if e['won']:
            self._close('first_win', e['releaseUs'])
        elif self.cycle['gapAbandoned']:
            self._close('data_gap', e['releaseUs'])
        elif self.rule == 'F1':
            self._close('one_shot_loss', e['releaseUs'])
        elif self.sizing == 'martin11' and self.cycle['losses'] >= 11:
            self._close('eleven_losses', e['releaseUs'])

    def process(self, case, new_trigger, tape):
        if self.stopped:
            return
        start, end = case['startUs'], case['endUs']
        self._settle(start)
        if self.previous_end is not None and self.previous_end != start and self.cycle is not None:
            self.cycle['gapAbandoned'] = True
            self.audit['active_cycle_hit_gap'] += 1
            if self.pending is None:
                self._close('data_gap', start)
        self.previous_end = end
        if new_trigger:
            self.audit['raw_triggers'] += 1
            if new_trigger['readyUs'] >= end:
                self.audit['trigger_unavailable_before_close'] += 1
                new_trigger = None
        trigger_at = ((new_trigger['readyUs']+SECOND-1)//SECOND*SECOND) if new_trigger else None
        events = {start}
        if trigger_at is not None and trigger_at < end:
            events.add(trigger_at)
        if self.pending and start < self.pending['releaseUs'] < end:
            events.add(self.pending['releaseUs'])
        searched = False
        for now in sorted(events):
            self._settle(now)
            if new_trigger and now == trigger_at:
                if self.cycle is not None or self.pending is not None:
                    self.audit['trigger_ignored_while_busy'] += 1
                else:
                    self.next_cycle += 1
                    self.cycle = {'cycleId': self.next_cycle, 'side': new_trigger['side'],
                                  'triggerMarketId': case['marketId'], 'startedUs': now,
                                  'signalReadyUs': new_trigger['readyUs'],
                                  'referenceSide': new_trigger['referenceSide'],
                                  'losses': 0, 'trades': 0, 'pnl': 0., 'gapAbandoned': False}
                    self.audit['cycles_started'] += 1
            if searched or self.cycle is None or self.pending is not None:
                continue
            budget = float(2**self.cycle['losses']) if self.sizing == 'martin11' else 1.
            if budget > self.capital+self.pnl+1e-9:
                self.audit['bankroll_stop'] += 1
                self._close('bankroll_stop', now)
                self.stopped = True
                return
            searched = True
            e, counts = tape.order(case, self.cycle['side'], now, budget, self.delay_ms)
            self.audit.update(counts)
            if e:
                self.pending = {**e, 'cycleId': self.cycle['cycleId'],
                                'round': self.cycle['losses']+1,
                                'cycleSignalReadyUs': self.cycle['signalReadyUs'],
                                'releaseUs': max(e['endUs']+60*SECOND, e['labelAvailableUs'])}
        if self.rule == 'F1' and self.cycle is not None and self.pending is None:
            self._close('one_shot_unfilled', end)

    def finish(self):
        if self.pending:
            self._settle(self.pending['releaseUs'])
        if self.cycle is not None:
            last_settlement = self.ledger[-1]['releaseUs'] if self.ledger else 0
            self._close('open_at_data_end', max(self.previous_end, last_settlement))
        n = len(self.ledger); wins = sum(t['won'] for t in self.ledger)
        winner_cycles = [c for c in self.cycles if c['status'] == 'first_win']
        positive = sorted((t['pnl'] for t in self.ledger if t['pnl'] > 0), reverse=True)
        by_side = {}
        for side in ('UP', 'DOWN'):
            ts = [t for t in self.ledger if t['side'] == side]
            by_side[side] = {'n': len(ts), 'wins': sum(t['won'] for t in ts), 'netPnl': sum(t['pnl'] for t in ts)}
        return {'n': n, 'wins': wins, 'winRate': wins/n if n else None,
                'netPnl': self.pnl, 'spent': self.spent, 'fees': self.fees,
                'roi': self.pnl/self.spent if self.spent else None,
                'maxConsecutiveLosses': self.max_streak, 'maxDrawdown': self.drawdown,
                'startingCapital': self.capital, 'endingCapital': self.capital+self.pnl,
                'stopped': self.stopped, 'maxBudget': max((t['budget'] for t in self.ledger), default=0.),
                'cyclesStarted': self.next_cycle, 'firstWinCycles': len(winner_cycles),
                'negativeWinningCycles': sum(c['pnl'] < -1e-9 for c in winner_cycles),
                'elevenLossCycles': sum(c['status'] == 'eleven_losses' for c in self.cycles),
                'unfinishedCycles': sum(c['status'] == 'open_at_data_end' for c in self.cycles),
                'gapAbandonedCycles': sum(c['gapAbandoned'] for c in self.cycles),
                'netWithoutBestTrade': self.pnl-(positive[0] if positive else 0.),
                'averageVwap': sum(t['vwap'] for t in self.ledger)/n if n else None,
                'bySide': by_side, 'audit': dict(self.audit)}
