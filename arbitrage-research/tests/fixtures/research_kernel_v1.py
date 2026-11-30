"""Pre-refactor kernels from f7540fa, retained only for independent regression tests.
Do not update this reference when changing the production implementation.
"""
import math
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from types import SimpleNamespace
SECOND = 1_000_000
MINUTE = 60 * SECOND
base = SimpleNamespace(SECOND=SECOND, MINUTE=MINUTE)
TIMEFRAMES = (1, 5, 15)

def local(us):
    return datetime.fromtimestamp(us / SECOND, ZoneInfo('Asia/Shanghai')).isoformat()

def aggregate_fives(bars):
    result, bucket = [], []
    for b in bars:
        if bucket and (b['open_us'] != bucket[-1]['end_us'] or
                       b['open_us'] // (5 * base.MINUTE) != bucket[0]['open_us'] // (5 * base.MINUTE)):
            bucket = []
        bucket.append(b)
        if len(bucket) == 5 and bucket[0]['open_us'] % (5 * base.MINUTE) == 0:
            result.append({'open_us': bucket[0]['open_us'], 'end_us': b['end_us'],
                           'open': bucket[0]['open'], 'high': max(x['high'] for x in bucket),
                           'low': min(x['low'] for x in bucket), 'close': b['close']})
            bucket = []
    return result


def build_atr(bars, period=14, rank_window=60):
    times, values, trs, atrs, previous = [], [], [], [], None
    tr_sum = atr = None
    for b in bars:
        if previous is None or b['open_us'] != previous['end_us']:
            trs, atrs, tr_sum, atr = [], [], None, None
        tr = (max(b['high'] - b['low'], abs(b['high'] - previous['close']),
                  abs(b['low'] - previous['close'])) if previous else b['high'] - b['low'])
        trs.append(tr)
        if tr_sum is None:
            if len(trs) == period:
                tr_sum = sum(trs); atr = tr_sum / period
        else:
            atr = (atr * (period - 1) + tr) / period
        atrs.append(atr)
        rank = None
        usable = [x for x in atrs[-rank_window:] if x is not None]
        if atr is not None and usable:
            rank = sum(x <= atr + 1e-15 for x in usable) / len(usable)
        values.append({'barEndUs': b['end_us'], 'atr': atr, 'tr': tr, 'rank': rank,
                       'atrBps': 10000 * atr / b['close'] if atr and b['close'] else None,
                       'close': b['close'],
                       'return': math.log(b['close'] / previous['close']) if previous and previous['close'] > 0 else None,
                       'previousTrAtr': (trs[-2] / atrs[-2] if len(trs) >= 2 and atrs[-2] else None)})
        times.append(b['end_us']); previous = b
    return times, values


def aggregate_bars(bars, minutes):
    """Keep only complete UTC-aligned groups; never roll across a missing minute."""
    if minutes not in TIMEFRAMES:
        raise ValueError('unsupported timeframe')
    groups = defaultdict(list)
    previous = None
    width = minutes * base.MINUTE
    for bar in bars:
        if (bar['open_us'] % base.MINUTE or bar['end_us'] - bar['open_us'] != base.MINUTE
                or previous is not None and bar['open_us'] <= previous):
            raise ValueError('minute bars must be aligned, ordered and unique')
        if not (0 < bar['low'] <= min(bar['open'], bar['close']) <= max(bar['open'], bar['close']) <= bar['high']):
            raise ValueError('invalid OHLC')
        groups[bar['open_us'] // width * width].append(bar)
        previous = bar['open_us']
    result, rejected = [], 0
    for start, rows in sorted(groups.items()):
        if len(rows) != minutes or any(r['open_us'] != start + i * base.MINUTE for i, r in enumerate(rows)):
            rejected += 1
            continue
        result.append({'open_us': start, 'end_us': start + width, 'open': rows[0]['open'],
                       'high': max(r['high'] for r in rows), 'low': min(r['low'] for r in rows),
                       'close': rows[-1]['close']})
    return result, {'inputMinuteBars': len(bars), 'completeBars': len(result), 'rejectedIncompleteBuckets': rejected}


def build_supertrend(bars, timeframe, period=14, factor=3.):
    """T070 recursion with an explicit bar duration, leaving frozen code intact."""
    if timeframe not in TIMEFRAMES or period < 1 or factor <= 0:
        raise ValueError('invalid Supertrend parameters')
    times, values, seed = [], [], []
    previous = None
    atr = upper = lower = direction = None
    confirmed = False
    for bar in bars:
        if bar['open_us'] % (timeframe * base.MINUTE) or bar['end_us'] - bar['open_us'] != timeframe * base.MINUTE:
            raise ValueError('wrong timeframe bar')
        if previous is None or bar['open_us'] != previous['end_us']:
            previous = None
            atr = upper = lower = direction = None
            seed, confirmed = [], False
        tr = bar['high'] - bar['low']
        if previous is not None:
            tr = max(tr, abs(bar['high'] - previous['close']), abs(bar['low'] - previous['close']))
        if atr is None:
            seed.append(tr)
            if len(seed) == period:
                atr = math.fsum(seed) / period
        else:
            atr = (atr * (period - 1) + tr) / period
        flip = None
        if atr is not None:
            midpoint = (bar['high'] + bar['low']) / 2
            basic_upper, basic_lower = midpoint + factor * atr, midpoint - factor * atr
            old_direction = direction
            upper = basic_upper if upper is None or basic_upper < upper or previous['close'] > upper else upper
            lower = basic_lower if lower is None or basic_lower > lower or previous['close'] < lower else lower
            if direction is None:
                direction = 'DOWN'
            elif direction == 'DOWN' and bar['close'] > upper:
                direction = 'UP'
            elif direction == 'UP' and bar['close'] < lower:
                direction = 'DOWN'
            if old_direction is not None and direction != old_direction:
                flip, confirmed = direction, True
        line = lower if direction == 'UP' else upper if direction == 'DOWN' else None
        values.append({'barEndUs': bar['end_us'], 'close': bar['close'], 'atr': atr, 'tr': tr,
                       'upper': upper, 'lower': lower, 'line': line, 'rawDirection': direction,
                       'direction': direction if confirmed and atr is not None and atr > 0 else None,
                       'flip': flip if atr is not None and atr > 0 else None})
        times.append(bar['end_us'])
        previous = bar
    return times, values


def merge_bars(warmup, original):
    rows, overlaps = {}, 0
    for bar in warmup + original:
        at = bar['open_us']
        if at in rows:
            if rows[at] != bar:
                raise ValueError('overlapping bars differ')
            overlaps += 1
        rows[at] = bar
    return [rows[k] for k in sorted(rows)], overlaps


def aggregate_ema_bars(bars, minutes):
    """Complete UTC buckets only; invalid input fails rather than being filled."""
    if minutes not in (15, 60):
        raise ValueError('unsupported EMA timeframe')
    width = minutes * base.MINUTE
    groups, previous = defaultdict(list), None
    for b in bars:
        if (b['open_us'] % base.MINUTE or b['end_us'] - b['open_us'] != base.MINUTE
                or previous is not None and b['open_us'] <= previous):
            raise ValueError('minute bars must be aligned, ordered and unique')
        vals = [b[k] for k in ('open', 'high', 'low', 'close')]
        if (not all(math.isfinite(v) and v > 0 for v in vals)
                or b['low'] > min(b['open'], b['close'])
                or b['high'] < max(b['open'], b['close']) or b['high'] < b['low']):
            raise ValueError('invalid OHLC')
        groups[b['open_us'] // width * width].append(b)
        previous = b['open_us']
    result = []
    for start, rows in sorted(groups.items()):
        if len(rows) != minutes or any(r['open_us'] != start + i * base.MINUTE for i, r in enumerate(rows)):
            continue
        result.append({'open_us': start, 'end_us': start + width, 'open': rows[0]['open'],
                       'high': max(r['high'] for r in rows), 'low': min(r['low'] for r in rows),
                       'close': rows[-1]['close']})
    return result, {'completeBars': len(result), 'incompleteBuckets': len(groups) - len(result)}


def build_ema(bars, minutes, period=20):
    times, rows, seed = [], [], []
    ema = previous_end = None
    for bar in bars:
        if previous_end is None or bar['open_us'] != previous_end:
            seed, ema = [], None
        prev = ema
        if ema is None:
            seed.append(bar['close'])
            if len(seed) == period:
                ema = sum(seed) / period
        else:
            ema += 2. / (period + 1) * (bar['close'] - ema)
        ready = ema is not None and prev is not None
        e = ('UP' if bar['close'] > ema else 'DOWN' if bar['close'] < ema else None) if ready else None
        slope = ('UP' if ema > prev else 'DOWN' if ema < prev else None) if ready else None
        end = bar['end_us']
        rows.append({'barEndUs': end, 'availableUs': end + base.SECOND,
                     'expiresUs': end + minutes * base.MINUTE, 'ema': ema, 'previousEma': prev,
                     'close': bar['close'], 'ready': ready, 'E': e, 'ES': e if e == slope else None})
        times.append(end + base.SECOND)
        previous_end = end
    return times, rows


def row_at(series, at):
    j = bisect_right(series[0], at) - 1
    if j < 0:
        return None
    row = series[1][j]
    return row if row['availableUs'] <= at < row['expiresUs'] else None


def allows(variant, side, features):
    if variant == 'NONE':
        return True
    tf, mode = variant.split('-')
    row = features[int(tf[:-1])]
    return bool(row and row['ready'] and (mode == 'X' or row[mode] == side))


def build_indicators(bars):
    """Wilder RSI(14), closed 5m EMA12/26, trailing closed-minute volatility."""
    fives, bucket = [], []
    for b in bars:
        if bucket and (b['open_us'] != bucket[-1]['end_us'] or b['open_us'] // (5 * MINUTE) != bucket[0]['open_us'] // (5 * MINUTE)):
            bucket = []
        bucket.append(b)
        if len(bucket) == 5 and bucket[0]['open_us'] % (5 * MINUTE) == 0:
            fives.append((b['end_us'], b['close']))
            bucket = []
    five_times, trends = [], []
    segment, e12, e26, prev = [], None, None, None
    for at, close in fives:
        if prev is not None and at - prev != 5 * MINUTE:
            segment, e12, e26 = [], None, None
        segment.append(close)
        if len(segment) == 12:
            e12 = sum(segment[-12:]) / 12
        elif e12 is not None:
            e12 += 2 / 13 * (close - e12)
        if len(segment) == 26:
            e26 = sum(segment[-26:]) / 26
        elif e26 is not None:
            e26 += 2 / 27 * (close - e26)
        five_times.append(at)
        trends.append(None if e26 is None else ('UP' if e12 > e26 else 'DOWN' if e12 < e26 else None))
        prev = at

    times, values = [], []
    closes, changes, rsis = [], [], []
    gain = loss = previous_rsi = None
    state = None
    prev_end = None
    for b in bars:
        if prev_end is not None and b['open_us'] != prev_end:
            closes, changes, rsis = [], [], []
            gain = loss = previous_rsi = state = None
        delta = b['close'] - closes[-1] if closes else None
        closes.append(b['close'])
        rsi = None
        if delta is not None:
            changes.append(delta)
            if len(changes) == 14:
                gain = sum(max(x, 0) for x in changes) / 14
                loss = sum(max(-x, 0) for x in changes) / 14
            elif len(changes) > 14:
                gain = (gain * 13 + max(delta, 0)) / 14
                loss = (loss * 13 + max(-delta, 0)) / 14
            if gain is not None:
                rsi = 50. if gain == loss == 0 else 100. if loss == 0 else 100 - 100 / (1 + gain / loss)
        m2 = m3 = None
        if rsi is not None:
            if rsi >= 80:
                state = 'DOWN'
            elif rsi <= 20:
                state = 'UP'
            if previous_rsi is not None:
                if previous_rsi >= 80 > rsi and delta < 0:
                    m2 = 'DOWN'
                elif previous_rsi <= 20 < rsi and delta > 0:
                    m2 = 'UP'
                j = bisect_right(five_times, b['end_us']) - 1
                trend = trends[j] if j >= 0 and b['end_us'] - five_times[j] < 5 * MINUTE else None
                if trend == 'UP' and previous_rsi < 50 <= rsi and any(x <= 45 for x in rsis[-3:]) and delta > 0:
                    m3 = 'UP'
                elif trend == 'DOWN' and previous_rsi > 50 >= rsi and any(x >= 55 for x in rsis[-3:]) and delta < 0:
                    m3 = 'DOWN'
            previous_rsi = rsi
            rsis.append(rsi)
        sigma = None
        if len(closes) >= 61:
            returns = [math.log(v / u) for u, v in zip(closes[-61:-1], closes[-60:])]
            sigma = max(.00005, math.sqrt(sum(x * x for x in returns) / 60))
        times.append(b['end_us'])
        values.append({'rsi': rsi, 'M1': state, 'M2': m2, 'M3': m3, 'sigma': sigma,
                       'close': b['close'], 'barEndUs': b['end_us']})
        prev_end = b['end_us']
    return times, values


def indicator_at(indicators, at):
    times, values = indicators
    j = bisect_right(times, at) - 1
    return values[j] if j >= 0 and 0 <= at - times[j] < MINUTE else None


def probability_price_cap(probability):
    """Known at decision time; enforces edge on every possible filled share."""
    lo, hi = 0., .5
    for _ in range(45):
        mid = (lo + hi) / 2
        if mid + .07 * mid * (1 - mid) <= probability - .05:
            lo = mid
        else:
            hi = mid
    return lo


def probability_feature(cross, indicator, remaining):
    if cross is None or indicator is None or indicator['sigma'] is None or remaining <= 0:
        return None
    z = math.log(cross[2] / cross[3]) / (indicator['sigma'] * math.sqrt(remaining / 60))
    return max(-8., min(8., z))


def predict(model, z):
    if not model or z is None:
        return None
    score = max(-30., min(30., model['intercept'] + model['slope'] * z))
    return 1 / (1 + math.exp(-score))


def buy_budget(levels, budget, fee_mult=1., cap=.5):
    remaining, quantity, principal, fee, worst = budget, 0., 0., 0., 0.
    for price, size in sorted((float(p), float(q)) for p, q in levels):
        if not (0 < price <= cap + 1e-10 and size > 0):
            continue
        unit_fee = .07 * fee_mult * price * (1 - price)
        take = math.floor((min(size, remaining / (price + unit_fee)) + 1e-10) * 100) / 100
        if take <= 0:
            continue
        quantity += take
        principal += take * price
        fee += take * unit_fee
        remaining -= take * (price + unit_fee)
        worst = price
        if remaining <= .01 + 1e-9:
            break
    if remaining > .01 + 1e-9 or quantity <= 0:
        return None
    return {'quantity': quantity, 'principal': principal, 'fee': fee, 'cost': principal + fee,
            'vwap': principal / quantity, 'effectivePrice': (principal + fee) / quantity, 'worst': worst}


def wilson(wins, n):
    if not n:
        return None
    z = 1.95996398454
    p = wins / n; den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [center - half, center + half]


def replay(entries, rounds=1, bankroll=100., settlement_delay=60, fee_mult=1.):
    """Only settled past outcomes affect the next budget; never scale a fill."""
    pnl = peak = drawdown = fees = spent = cycle_pnl = 0.
    available = step = streak = max_streak = wins = negative_win_cycles = cap_hits = cycles = 0
    losses_followed = losses_followed_by_loss = 0
    previous_won = None
    ledger, reasons, daily = [], Counter(), defaultdict(lambda: [0., 0., 0])
    max_budget = 0.
    for e in sorted(entries, key=lambda r: r['executionUs']):
        if e['executionUs'] < available:
            reasons['waiting_for_settlement'] += 1
            continue
        budget = float(2 ** step)
        if budget > bankroll + pnl + 1e-9:
            reasons['bankroll_stop'] += 1
            break
        planned = buy_budget(e.get('decisionLevels', e['levels']), budget, fee_mult)
        if planned is None:
            reasons['insufficient_decision_depth'] += 1
            continue
        fill = buy_budget(e['levels'], budget, fee_mult)
        if fill is None:
            reasons['insufficient_full_stake_depth'] += 1
            continue
        if fee_mult == 1. and e['odds'] == 'net_cost_le_050' and fill['effectivePrice'] > .50 + 1e-9:
            reasons['resized_price_constraint'] += 1
            continue
        if fee_mult == 1. and e['strategy'] == 'M6' and (e['pOutcome'] is None or e['pOutcome'] - fill['effectivePrice'] < .05 - 1e-9):
            reasons['resized_probability_edge'] += 1
            continue
        net = (fill['quantity'] if e['won'] else 0.) - fill['cost']
        pnl += net; cycle_pnl += net; spent += fill['cost']; fees += fill['fee']
        peak = max(peak, pnl); drawdown = max(drawdown, peak - pnl)
        max_budget = max(max_budget, budget)
        if previous_won is False:
            losses_followed += 1
            losses_followed_by_loss += int(not e['won'])
        previous_won = e['won']
        streak = 0 if e['won'] else streak + 1
        max_streak = max(max_streak, streak)
        wins += int(e['won'])
        available = max(e['endUs'] + settlement_delay * SECOND, e.get('labelAvailableUs') or 0)
        day = local(e['executionUs'])[:10]
        daily[day][0] += net; daily[day][1] += fill['cost']; daily[day][2] += 1
        ledger.append({'marketId': e['marketId'], 'entryTime': local(e['executionUs']),
                       'executionUs': e['executionUs'], 'side': e['side'], 'remaining': e['remaining'],
                       'round': step + 1, 'budget': budget, 'won': e['won'], **fill,
                       'pnl': net, 'cumulativePnl': pnl, 'cashAfterSettlement': bankroll + pnl,
                       'cyclePnlAtTrade': cycle_pnl})
        cap_loss = not e['won'] and step + 1 >= rounds
        if e['won'] or cap_loss:
            cycles += 1
            negative_win_cycles += int(e['won'] and cycle_pnl < -1e-8)
            cap_hits += int(cap_loss and rounds > 1)
            step = 0; cycle_pnl = 0.
        else:
            step += 1
    n = len(ledger)
    prices = [r['vwap'] for r in ledger]
    summary = {'n': n, 'wins': wins, 'losses': n - wins, 'winRate': wins / n if n else None,
               'winRateCI95': wilson(wins, n), 'netPnl': pnl, 'spent': spent, 'fees': fees,
               'roi': pnl / spent if spent else None, 'maxDrawdown': drawdown,
               'maxConsecutiveLosses': max_streak, 'maxBudget': max_budget,
               'lossFollowCount': losses_followed,
               'lossAfterLoss': losses_followed_by_loss / losses_followed if losses_followed else None,
               'closedCycles': cycles, 'negativeWinningCycles': negative_win_cycles,
               'capLossCycles': cap_hits, 'unfinishedCycleTrades': step, 'unfinishedCyclePnl': cycle_pnl,
               'startingBankroll': bankroll, 'endingBankroll': bankroll + pnl,
               'settlementDelaySeconds': settlement_delay, 'feeMultiplier': fee_mult,
               'rejections': dict(reasons), 'averageVwap': sum(prices) / n if n else None,
               'daily': dict(daily)}
    return summary, ledger
