"""T080: one F1 attempt per fresh opportunity, a separate stake chain across them."""
from .round_cycles import CycleAccount, SECOND


class OpportunityMartingaleAccount(CycleAccount):
    def __init__(self, sizing='martin11', capital=2047., delay_ms=300):
        if sizing not in ('fixed', 'martin11') or capital <= 0:
            raise ValueError('invalid opportunity account')
        super().__init__('F1', 'fixed', capital, delay_ms)
        self.stake_sizing = sizing
        self.episode = None
        self.episodes = []
        self.next_episode = 0

    def _close_episode(self, status, at):
        self.episodes.append({**self.episode, 'status': status, 'endedUs': at})
        self.episode = None

    def _settle(self, now):
        if self.pending is None or self.pending['releaseUs'] > now:
            return
        super()._settle(now)  # Closes this one-shot opportunity, not the stake chain.
        entry = self.ledger[-1]
        self.episode['trades'] += 1
        self.episode['pnl'] += entry['pnl']
        self.episode['losses'] += int(not entry['won'])
        entry['episodePnlAfterSettlement'] = self.episode['pnl']
        if entry['won']:
            self._close_episode('first_win', entry['releaseUs'])
        elif self.episode['gapAbandoned']:
            self._close_episode('data_gap', entry['releaseUs'])
        elif self.stake_sizing == 'martin11' and self.episode['losses'] == 11:
            self._close_episode('eleven_losses', entry['releaseUs'])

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
            step = self.episode['losses']+1 if self.episode else 1
            budget = float(2**(step-1)) if self.stake_sizing == 'martin11' else 1.
            if budget > self.capital+self.pnl+1e-9:
                self.audit['bankroll_stop'] += 1
                self._close('bankroll_stop', now)
                if self.episode is not None:
                    self._close_episode('bankroll_stop', now)
                self.stopped = True
                return
            searched = True
            entry, counts = tape.order(case, self.cycle['side'], now, budget, self.delay_ms)
            self.audit.update(counts)
            if entry:
                if self.episode is None:
                    self.next_episode += 1
                    self.episode = {'episodeId': self.next_episode, 'startedUs': entry['decisionUs'],
                                    'trades': 0, 'losses': 0, 'pnl': 0., 'gapAbandoned': False}
                self.pending = {**entry, 'cycleId': self.cycle['cycleId'], 'round': 1,
                                'cycleSignalReadyUs': self.cycle['signalReadyUs'],
                                'episodeId': self.episode['episodeId'], 'episodeStep': step,
                                'releaseUs': max(entry['endUs']+60*SECOND, entry['labelAvailableUs'])}
        if self.cycle is not None and self.pending is None:
            self._close('one_shot_unfilled', end)

    def finish(self):
        result = super().finish()
        if self.episode is not None:
            last_settlement = self.ledger[-1]['releaseUs'] if self.ledger else 0
            self._close_episode('open_at_data_end', max(self.previous_end, last_settlement))
        result.update(episodesStarted=self.next_episode,
                      firstWinEpisodes=sum(e['status'] == 'first_win' for e in self.episodes),
                      negativeWinningEpisodes=sum(e['status'] == 'first_win' and e['pnl'] < -1e-9
                                                  for e in self.episodes),
                      elevenLossEpisodes=sum(e['status'] == 'eleven_losses' for e in self.episodes),
                      unfinishedEpisodes=sum(e['status'] == 'open_at_data_end' for e in self.episodes),
                      gapAbandonedEpisodes=sum(e['gapAbandoned'] for e in self.episodes),
                      maxEpisodeLosses=max((e['losses'] for e in self.episodes), default=0))
        return result
