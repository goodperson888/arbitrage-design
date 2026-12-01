"""Combine frozen executions without inventing fills or a shared martingale chain."""
from collections import defaultdict
from datetime import datetime
import gzip
import json
import math
from zoneinfo import ZoneInfo

from ..execution.budget import buy_budget


def archived_items(path, wanted, chunk_size=65536):
    """Stream one top-level JSON value at a time; large archives stay bounded."""
    decoder = json.JSONDecoder()
    opener = gzip.open if str(path).endswith('.gz') else open
    with opener(path, 'rt', encoding='utf-8') as stream:
        buffer, eof = '', False

        def whitespace():
            nonlocal buffer, eof
            while not buffer.strip() and not eof:
                more = stream.read(chunk_size)
                eof = not more
                buffer += more
            buffer = buffer.lstrip()

        def value():
            nonlocal buffer, eof
            while True:
                try:
                    result, end = decoder.raw_decode(buffer)
                except json.JSONDecodeError:
                    if eof:
                        raise
                    more = stream.read(chunk_size)
                    eof = not more
                    buffer += more
                    if len(buffer) > 64 * 1024 * 1024:
                        raise ValueError('archive value exceeds 64 MiB')
                else:
                    buffer = buffer[end:]
                    return result

        whitespace()
        if not buffer.startswith('{'):
            raise ValueError('expected a top-level object')
        buffer = buffer[1:]
        while True:
            whitespace()
            if buffer.startswith('}'):
                buffer = buffer[1:]
                if buffer.strip() or stream.read().strip():
                    raise ValueError('trailing archive data')
                return
            key = value()
            if not isinstance(key, str):
                raise ValueError('non-string archive key')
            whitespace()
            if not buffer.startswith(':'):
                raise ValueError('missing archive separator')
            buffer = buffer[1:]
            whitespace()
            item = value()
            if key in wanted:
                yield key, item
            whitespace()
            if buffer.startswith(','):
                buffer = buffer[1:]
            elif not buffer.startswith('}'):
                raise ValueError('invalid archive separator')


def correlation(left, right):
    if len(left) != len(right) or len(left) < 2:
        return None
    x, y = sum(left) / len(left), sum(right) / len(right)
    a = sum((v - x) ** 2 for v in left)
    b = sum((v - y) ** 2 for v in right)
    return sum((u - x) * (v - y) for u, v in zip(left, right)) / math.sqrt(a * b) if a and b else None


def shared_depth(legs):
    """Audit identical same-side source snapshots; never claim re-execution."""
    groups = defaultdict(list)
    for name, trades in legs.items():
        for trade in trades:
            key = tuple(trade[k] for k in ('marketId', 'side', 'bookSourceUs', 'bookReceivedUs'))
            groups[key].append((name, trade))
    conflicts = shared = 0
    for orders in groups.values():
        if len({name for name, _ in orders}) < 2:
            continue
        shared += 1
        orders.sort(key=lambda row: (row[1]['executionUs'], row[0]))
        levels = sorted([[float(p), float(q)] for p, q in orders[0][1]['levels']])
        for _, trade in orders:
            fill = buy_budget(levels, trade['budget'])
            if (fill is None or abs(fill['quantity'] - trade['quantity']) > 1e-6
                    or abs(fill['cost'] - trade['cost']) > 1e-6):
                conflicts += 1
            remaining = trade['budget']
            for level in levels:
                price, size = level
                if not (0 < price <= .5 + 1e-10 and size > 0):
                    continue
                unit = price + .07 * price * (1 - price)
                take = math.floor((min(size, remaining / unit) + 1e-10) * 100) / 100
                if take > 0:
                    level[1] -= take
                    remaining -= take * unit
                if remaining <= .01 + 1e-9:
                    break
    return dict(sharedSameSideSnapshots=shared, conflictingOrders=conflicts,
                allocationOrder='execution time, then leg name; diagnostic only')


def portfolio(legs, capital_per_leg=2047., total_capital=4094., market_order=None,
              timezone='Asia/Jakarta'):
    """Actual release-time P&L plus a conservative open-position equity floor.

    Each leg retains its historical bankroll, signals and trades. Unused capital
    is cash; no borrowing, resizing, auto-merge or portfolio-level doubling.
    """
    if capital_per_leg <= 0 or total_capital < capital_per_leg * len(legs):
        raise ValueError('insufficient independently allocated starting capital')
    events, by_market, daily = defaultdict(list), defaultdict(list), defaultdict(lambda: defaultdict(float))
    fees = spent = 0.
    for name, trades in legs.items():
        for index, t in enumerate(trades):
            if not t['executionUs'] < t['endUs'] <= t['releaseUs']:
                raise ValueError('noncausal trade')
            if abs(t['pnl'] - ((t['quantity'] if t['won'] else 0.) - t['cost'])) > 1e-7:
                raise ValueError('unreconciled trade payoff')
            key = (name, index)
            events[t['executionUs']].append(('fill', key, t))
            events[t['releaseUs']].append(('release', key, t))
            by_market[t['marketId']].append((name, t))
            day = datetime.fromtimestamp(t['releaseUs'] / 1e6, ZoneInfo(timezone)).date().isoformat()
            daily[day][name] += t['pnl']
            fees += t['fee']
            spent += t['cost']
    cash = {name: capital_per_leg for name in legs}
    open_positions, curve = {}, []
    realized = peak = drawdown = locked_peak = risk_peak = floor_drawdown = 0.
    floor_peak = total_capital
    minimum_cash = total_capital
    minimum_leg_cash = capital_per_leg
    for at, batch in sorted(events.items()):
        # Batch simultaneous settlements so leg order cannot create false dips.
        for kind, key, t in sorted(batch, key=lambda e: e[0] != 'release'):
            if kind == 'release':
                del open_positions[key]
                realized += t['pnl']
                cash[key[0]] += t['quantity'] if t['won'] else 0.
            else:
                open_positions[key] = t
                cash[key[0]] -= t['cost']
        if min(cash.values(), default=0.) < -.010001:
            raise ValueError('archived fill exceeds independently allocated capital')
        locked = sum(t['cost'] for t in open_positions.values())
        shares = defaultdict(lambda: defaultdict(float))
        for t in open_positions.values():
            shares[t['marketId']][t['side']] += t['quantity']
        guaranteed = sum(min(q['UP'], q['DOWN']) for q in shares.values())
        free_cash = total_capital + realized - locked
        floor = free_cash + guaranteed
        peak = max(peak, realized)
        drawdown = max(drawdown, peak - realized)
        floor_peak = max(floor_peak, floor)
        floor_drawdown = max(floor_drawdown, floor_peak - floor)
        locked_peak = max(locked_peak, locked)
        risk_peak = max(risk_peak, max(0., locked - guaranteed))
        minimum_cash = min(minimum_cash, free_cash)
        minimum_leg_cash = min(minimum_leg_cash, *cash.values())
        curve.append(dict(timeUs=at, realizedPnl=realized, lockedCost=locked,
                          guaranteedPairedPayout=guaranteed, equityFloor=floor, freeCash=free_cash))
    assert not open_positions
    opposite = same = concurrent = 0
    matched_pnl = matched_quantity = residual_pnl = 0.
    both_rows = []
    for market, entries in by_market.items():
        if len(entries) != len({name for name, _ in entries}):
            raise ValueError('one leg traded a market twice')
        if len(entries) != 2:
            continue
        (_, a), (_, b) = entries
        if a['winner'] != b['winner']:
            raise ValueError('legs disagree on official outcome')
        overlap = max(a['executionUs'], b['executionUs']) < min(a['releaseUs'], b['releaseUs'])
        concurrent += int(overlap)
        if a['side'] == b['side']:
            same += 1
            continue
        opposite += 1
        q = min(a['quantity'], b['quantity'])
        locked_piece = q * (1 - a['cost'] / a['quantity'] - b['cost'] / b['quantity'])
        matched_quantity += q
        matched_pnl += locked_piece
        residual_pnl += a['pnl'] + b['pnl'] - locked_piece
        both_rows.append(dict(marketId=market, matchedQuantity=q, pairedNetPnl=locked_piece,
                              totalNetPnl=a['pnl'] + b['pnl'], concurrent=overlap,
                              quantityA=a['quantity'], quantityB=b['quantity']))
    names = list(legs)
    if market_order is None:
        market_order = sorted(by_market)
    market_pnl = {name: defaultdict(float) for name in names}
    for market, entries in by_market.items():
        for name, t in entries:
            market_pnl[name][market] += t['pnl']
    market_corr = correlation(*[[market_pnl[name][m] for m in market_order] for name in names]) if len(names) == 2 else None
    day_corr = correlation(*[[daily[d][name] for d in sorted(daily)] for name in names]) if len(names) == 2 else None
    returns = [sum(t['pnl'] for _, t in entries) for entries in by_market.values()]
    trades = [t for ts in legs.values() for t in ts]
    by_side = {}
    for side in ('UP', 'DOWN'):
        rows = [t for t in trades if t['side'] == side]
        wins = sum(t['won'] for t in rows)
        by_side[side] = dict(n=len(rows), wins=wins,
                             winRate=wins / len(rows) if rows else None,
                             netPnl=sum(t['pnl'] for t in rows),
                             spent=sum(t['cost'] for t in rows),
                             fees=sum(t['fee'] for t in rows))
    return dict(n=len(trades), wins=sum(t['won'] for t in trades),
                winRate=sum(t['won'] for t in trades) / len(trades) if trades else None,
                netPnl=realized, fees=fees, spent=spent, startingCapital=total_capital,
                returnOnCapital=realized / total_capital, maxDrawdown=drawdown,
                drawdownFraction=drawdown / total_capital,
                maxLockedCost=locked_peak, maxUnpairedCapitalAtRisk=risk_peak,
                maxEquityFloorDrawdown=floor_drawdown, minimumFreeCash=minimum_cash,
                minimumLegCash=minimum_leg_cash, tradedMarkets=len(by_market),
                profitableMarketRate=sum(p > 1e-8 for p in returns) / len(returns) if returns else None,
                oppositeMarkets=opposite, sameSideMarkets=same, concurrentMarkets=concurrent,
                oppositePnl=sum(r['totalNetPnl'] for r in both_rows),
                positivePairedMarkets=sum(r['pairedNetPnl'] > 1e-8 for r in both_rows),
                matchedQuantity=matched_quantity, matchedNetPnl=matched_pnl,
                oppositeResidualNetPnl=residual_pnl,
                marketPnlCorrelation=market_corr, activeUnionDayPnlCorrelation=day_corr,
                sharedDepth=shared_depth(legs), bySide=by_side,
                daily={d: dict(v) for d, v in sorted(daily.items())}), curve, both_rows
