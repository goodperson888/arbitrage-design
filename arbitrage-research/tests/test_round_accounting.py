import unittest

from arb_research.evaluation.round_accounting import chain_rounds, eligible, old_rounds


class RoundAccountingTests(unittest.TestCase):
    def old(self, **changes):
        return dict(n=37, netPnl=-32.55, unfinishedCyclePnl=-62.99,
                    unfinishedCycleTrades=6, closedCycles=20,
                    negativeWinningCycles=0, capLossCycles=0, rejections={},
                    maxConsecutiveLosses=6, **changes)

    def test_negative_total_unfinished_is_retained(self):
        r = self.old()
        a = old_rounds(r)
        self.assertAlmostEqual(a['completedPnl'], 30.44)
        self.assertEqual(a['unfinishedLosses'], 6)
        self.assertTrue(eligible(r, a))

    def test_bankroll_stop_is_not_end_of_data(self):
        r = self.old()
        r['rejections'] = {'bankroll_stop': 1}
        a = old_rounds(r)
        self.assertEqual(a['unfinishedPnl'], 0.)
        self.assertEqual(a['stopPnl'], -62.99)
        self.assertFalse(eligible(r, a))

    def test_failed_old_round_is_not_a_successful_round(self):
        r = self.old()
        r['capLossCycles'] = 1
        a = old_rounds(r)
        self.assertIsNone(a['completedPnl'])
        self.assertFalse(a['partitionComplete'])
        self.assertFalse(eligible(r, a))

    def test_eleven_losses_are_excluded(self):
        r = self.old()
        r['maxConsecutiveLosses'] = 11
        self.assertFalse(eligible(r, old_rounds(r)))

    def test_gap_tail_and_negative_winning_reset_are_separate(self):
        chains = [dict(status=s, pnl=p, trades=t, losses=l, gapAbandoned=g)
                  for s, p, t, l, g in [('first_win', -0.2, 2, 1, True),
                                        ('data_gap', -3., 2, 2, True),
                                        ('open_at_data_end', -1., 1, 1, False)]]
        a = chain_rounds(dict(netPnl=-4.2, n=5, stopped=False), chains)
        self.assertEqual(a['negativeWinningRounds'], 1)
        self.assertEqual(a['gapPnl'], -3.)
        self.assertEqual(a['unfinishedPnl'], -1.)
        self.assertAlmostEqual(a['completedPnl'] + a['gapPnl'] + a['unfinishedPnl'], -4.2)

    def test_inconsistent_total_is_rejected(self):
        with self.assertRaises(ValueError):
            chain_rounds(dict(netPnl=1., n=0, stopped=False), [])

    def test_one_shot_opportunities_are_not_doubling_rounds(self):
        with self.assertRaises(ValueError):
            chain_rounds(dict(netPnl=-1., n=1, stopped=False),
                         [dict(status='one_shot_loss', pnl=-1., trades=1)])
