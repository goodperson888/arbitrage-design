"""Independent migration regression against kernels frozen before extraction."""
import importlib.util
from pathlib import Path
import random
import unittest

from arb_research.features import MINUTE
from arb_research.features import atr, candles, ema, probability, rsi, supertrend
from arb_research.execution.budget import buy_budget
from arb_research.sizing.martingale import replay

spec = importlib.util.spec_from_file_location("frozen_research_kernel_v1", Path(__file__).parent / "fixtures/research_kernel_v1.py")
frozen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(frozen)


def sample_bars():
    rng = random.Random(1024)
    close = 10000.
    rows = []
    for i in range(2000):
        opening = close
        close = opening + rng.uniform(-40, 40)
        if 960 <= i < 975:  # Missing source data must not be filled.
            continue
        rows.append({"open_us": i * MINUTE, "end_us": (i + 1) * MINUTE, "open": opening,
                     "close": close, "high": max(opening, close) + 3, "low": min(opening, close) - 2})
    return rows


class KernelMigrationTest(unittest.TestCase):
    def test_atr_and_rsi_match_independent_frozen_results(self):
        bars = sample_bars()
        self.assertEqual(atr.aggregate_fives(bars), frozen.aggregate_fives(bars))
        for period in (10, 14):
            self.assertEqual(atr.build_atr(bars, period), frozen.build_atr(bars, period))
        self.assertEqual(rsi.build_indicators(bars), frozen.build_indicators(bars))

    def test_every_supertrend_timeframe_and_factor_matches(self):
        bars = sample_bars()
        for timeframe in (1, 5, 15):
            aggregated = candles.aggregate_bars(bars, timeframe)
            self.assertEqual(aggregated, frozen.aggregate_bars(bars, timeframe))
            for period in (10, 14):
                for factor in (1.5, 2., 3.):
                    self.assertEqual(supertrend.build_supertrend(aggregated[0], timeframe, period, factor),
                                     frozen.build_supertrend(aggregated[0], timeframe, period, factor))

    def test_ema_preserves_seeding_availability_and_gap_semantics(self):
        for minutes in (15, 60):
            rows, quality = ema.aggregate_bars(sample_bars(), minutes)
            self.assertEqual((rows, quality), frozen.aggregate_ema_bars(sample_bars(), minutes))
            series = ema.build_ema(rows, minutes)
            self.assertEqual(series, frozen.build_ema(rows, minutes))
            for at in (0, 1200 * MINUTE, 1200 * MINUTE + 999999, 1200 * MINUTE + 1000000):
                self.assertEqual(ema.row_at(series, at), frozen.row_at(series, at))

    def test_execution_probability_and_doubling_match(self):
        levels = [[.4, 3], [.45, 10], [.5, 1000], [.6, 10000]]
        for budget in (1., 2., 4., 32., 1024.):
            for fee in (1., 2.):
                self.assertEqual(buy_budget(levels, budget, fee), frozen.buy_budget(levels, budget, fee))
        for p in (.45, .55, .70, .9):
            self.assertEqual(probability.probability_price_cap(p), frozen.probability_price_cap(p))
        for remaining in (1, 30, 90, 270):
            cross, indicator = [0, 0, 100., 99.], {"sigma": .001}
            self.assertEqual(probability.probability_feature(cross, indicator, remaining),
                             frozen.probability_feature(cross, indicator, remaining))
        entries = [{"marketId": str(i), "executionUs": i * 600000000, "endUs": (i * 600 + 300) * 1000000,
                    "levels": levels, "decisionLevels": levels, "odds": "gross_le_050", "strategy": "D1",
                    "side": "UP" if i % 2 else "DOWN", "remaining": 90, "won": i % 4 == 3,
                    "labelAvailableUs": (i * 600 + 370) * 1000000} for i in range(20)]
        for rounds, bankroll in ((1, 100), (3, 100), (11, 100), (11, 2047)):
            self.assertEqual(replay(entries, rounds, bankroll), frozen.replay(entries, rounds, bankroll))
