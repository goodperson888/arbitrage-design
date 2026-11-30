"""Limit the order search/arrival window without moving the real settlement."""
from .round_cycles import BookTape, SECOND


class EntryDeadlineBookTape(BookTape):
    def __init__(self, rows, cutoff_seconds=0):
        if type(cutoff_seconds) is not int or not 0 <= cutoff_seconds < 300:
            raise ValueError('entry cutoff must be whole seconds in [0, 300)')
        super().__init__(rows)
        self.cutoff_seconds = cutoff_seconds

    def _order(self, case, side, at, budget, delay_ms):
        if not self.cutoff_seconds:
            return super()._order(case, side, at, budget, delay_ms)
        deadline = case['endUs']-self.cutoff_seconds*SECOND
        if deadline <= case['startUs']:
            raise ValueError('entry cutoff leaves no market window')
        # BookTape uses endUs only to bound search/arrival and to annotate the
        # returned fill. Restore the actual market fields before accounting.
        bounded = {**case, 'endUs': deadline}
        fill, counts = super()._order(bounded, side, at, budget, delay_ms)
        if fill:
            fill = {**fill, 'endUs': case['endUs'],
                    'remaining': (case['endUs']-fill['decisionUs'])/SECOND}
        return fill, counts
