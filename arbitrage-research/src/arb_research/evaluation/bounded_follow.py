"""Fixed-direction follow windows; the doubling chain survives window expiry."""
from .direction_reversion import ROUND
from .opportunity_martingale import OpportunityMartingaleAccount
from .round_cycles import SECOND


class BoundedFollowAccount(OpportunityMartingaleAccount):
    def __init__(self, horizon, sizing='martin11', capital=2047., delay_ms=300):
        if type(horizon) is not int or not 1 <= horizon <= 5:
            raise ValueError('follow horizon must be 1 through 5 target markets')
        super().__init__(sizing, capital, delay_ms)
        self.horizon = horizon
        self.window = None
        self.windows = []
        self.next_window = 0

    def _close_window(self, status, at):
        self.windows.append({**self.window, 'status': status, 'endedUs': at})
        self.window = None

    def _settle(self, now):
        if self.pending is None or self.pending['releaseUs'] > now:
            return
        super()._settle(now)
        trade = self.ledger[-1]
        assert self.window is not None and trade['windowId'] == self.window['windowId']
        self.window['trades'] += 1
        self.window['losses'] += int(not trade['won'])
        self.window['pnl'] += trade['pnl']
        at = trade['releaseUs']
        if trade['won']:
            self._close_window('first_win', at)
        elif self.window['gapAbandoned']:
            self._close_window('data_gap', at)
        elif self.stake_sizing == 'martin11' and trade['episodeStep'] == 11:
            self._close_window('eleven_losses', at)
        elif at >= self.window['expiresUs']:
            self._close_window('horizon_end', at)

    def process(self, case, new_trigger, tape):
        if self.stopped:
            return
        start, end = case['startUs'], case['endUs']
        self._settle(start)
        if self.previous_end is not None and self.previous_end != start:
            if self.cycle is not None:
                self.cycle['gapAbandoned'] = True
                self.audit['active_cycle_hit_gap'] += 1
                if self.pending is None:
                    self._close('data_gap', start)
            if self.episode is not None:
                self.episode['gapAbandoned'] = True
                if self.pending is None:
                    self._close_episode('data_gap', start)
            if self.window is not None:
                self.window['gapAbandoned'] = True
                if self.pending is None:
                    self._close_window('data_gap', start)
        self.previous_end = end
        if new_trigger:
            self.audit['raw_triggers'] += 1
            if new_trigger['readyUs'] >= end:
                self.audit['trigger_unavailable_before_close'] += 1
                new_trigger = None
        trigger_at = ((new_trigger['readyUs'] + SECOND - 1) // SECOND * SECOND) if new_trigger else None
        events = {start}
        if trigger_at is not None and trigger_at < end:
            events.add(trigger_at)
        if self.pending and start < self.pending['releaseUs'] < end:
            events.add(self.pending['releaseUs'])
        searched = False
        for now in sorted(events):
            self._settle(now)
            if self.window is not None and self.pending is None and now >= self.window['expiresUs']:
                self._close_window('horizon_end', now)
            if new_trigger and now == trigger_at:
                if self.window is not None or self.cycle is not None or self.pending is not None:
                    self.audit['trigger_ignored_while_busy'] += 1
                else:
                    self.next_window += 1
                    self.window = dict(windowId=self.next_window, side=new_trigger['side'],
                                       referenceSide=new_trigger['referenceSide'],
                                       triggerMarketId=case['marketId'], startedUs=now,
                                       signalReadyUs=new_trigger['readyUs'], targetStartUs=start,
                                       expiresUs=start + self.horizon * ROUND,
                                       trades=0, losses=0, pnl=0., gapAbandoned=False)
            if (searched or self.window is None or self.pending is not None
                    or self.window['gapAbandoned'] or now >= self.window['expiresUs']):
                continue
            self.next_cycle += 1
            self.cycle = dict(cycleId=self.next_cycle, side=self.window['side'],
                              triggerMarketId=case['marketId'], startedUs=now,
                              signalReadyUs=self.window['signalReadyUs'],
                              referenceSide=self.window['referenceSide'],
                              losses=0, trades=0, pnl=0., gapAbandoned=False)
            self.audit['cycles_started'] += 1
            step = self.episode['losses'] + 1 if self.episode else 1
            budget = float(2 ** (step - 1)) if self.stake_sizing == 'martin11' else 1.
            if budget > self.capital + self.pnl + 1e-9:
                self.audit['bankroll_stop'] += 1
                self._close('bankroll_stop', now)
                if self.episode is not None:
                    self._close_episode('bankroll_stop', now)
                self._close_window('bankroll_stop', now)
                self.stopped = True
                return
            searched = True
            entry, counts = tape.order(case, self.window['side'], now, budget, self.delay_ms)
            self.audit.update(counts)
            if entry:
                if self.episode is None:
                    self.next_episode += 1
                    self.episode = dict(episodeId=self.next_episode, startedUs=entry['decisionUs'],
                                        trades=0, losses=0, pnl=0., gapAbandoned=False)
                self.pending = {**entry, 'cycleId': self.cycle['cycleId'], 'round': 1,
                                'cycleSignalReadyUs': self.cycle['signalReadyUs'],
                                'episodeId': self.episode['episodeId'], 'episodeStep': step,
                                'releaseUs': max(entry['endUs'] + 60 * SECOND, entry['labelAvailableUs']),
                                'windowId': self.window['windowId'],
                                'windowTriggerMarketId': self.window['triggerMarketId'],
                                'windowTargetStartUs': self.window['targetStartUs'],
                                'windowExpiresUs': self.window['expiresUs'],
                                'windowMarketOffset': (start - self.window['targetStartUs']) // ROUND}
        if self.cycle is not None and self.pending is None:
            self._close('one_shot_unfilled', end)
        if self.window is not None and self.pending is None and end >= self.window['expiresUs']:
            self._close_window('horizon_end', end)

    def finish(self):
        result = super().finish()
        if self.window is not None:
            last_release = self.ledger[-1]['releaseUs'] if self.ledger else 0
            self._close_window('open_at_data_end', max(self.previous_end, last_release))
        result.update(windowsStarted=self.next_window,
                      firstWinWindows=sum(w['status'] == 'first_win' for w in self.windows),
                      horizonEndedWindows=sum(w['status'] == 'horizon_end' for w in self.windows),
                      gapEndedWindows=sum(w['status'] == 'data_gap' for w in self.windows),
                      unfinishedWindows=sum(w['status'] == 'open_at_data_end' for w in self.windows))
        return result
