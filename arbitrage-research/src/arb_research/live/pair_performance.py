"""Shared by on-demand pair details and offline comparison benchmarks."""
from decimal import Decimal as D

PAIR_CAPITAL = D(4094)  # Two original paper accounts, each funded with 2047U.


def performance(pnl, peak, trough, drawdown, market_loss):
    """Settled returns only; committed position costs are not realized losses."""
    return dict(capital=float(PAIR_CAPITAL), returnRate=float(pnl / PAIR_CAPITAL),
                currentDrawdown=float(peak - pnl), maxDrawdown=float(drawdown),
                maxNetLoss=float(max(D(0), -trough)), maxMarketLoss=float(market_loss))
