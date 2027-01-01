"""One read-only timeline per client instance. A record is not a fill."""
from collections import defaultdict, Counter
from decimal import Decimal, localcontext

from .follow import ROUND, TIMES, follow, valid
from .matcher import number
from .order_evidence import entry_motion, REASONS, MOVES
from .trace_evidence import REASON_LABELS

LIMIT = 288
FILLED = ('settled', 'partial_filled', 'filled')
EMPTY = ('rejected', 'no_fill', 'canceled', 'cancelled')
WAIT = ('position', 'release', 'wallet_wait', 'settlement_wait', 'risk')


def _side(rows, key):
    records = [r[key] for r in rows if r.get(key)]
    confirmed = [x for x in records if x.get('status') in FILLED]
    pending = [x for x in records if x.get('status') not in FILLED+EMPTY]
    # Prefer the actual fill over a prior local veto; don't sort by time of receipt.
    raw = next(iter(confirmed or pending or records), {})
    status = raw.get('status', 'missing')
    conflict = len(confirmed) > 1 or any(x.get('rejectOrigin') == 'conflict' for x in records)
    result = dict(status=status if status in FILLED+EMPTY+('pending','unknown','missing') else 'pending',
                  filled=bool(confirmed), pending=bool(pending))
    for k in ('decisionUs', *TIMES):
        if valid(raw.get(k)):
            result[k] = raw[k]
    result.update({k:raw[k] for k in ('move1','move3','move5') if raw.get(k) in MOVES})
    if key == 'paper' and (info := follow((raw.get('comparisonContext') or {}).get('follow'),
                                          rows[0]['startUs'],raw.get('decisionUs'))):
        result['follow'] = info
    if type(raw.get('step')) is int:
        result['level'] = raw['step'] + 1
    if status == 'settled' and (pnl := number(raw.get('pnl'))) is not None:
        result['pnl'] = str(pnl)
    return result, raw, conflict


def _market(start, rows, traces, trusted):
    live, order, a = _side(rows, 'live')
    paper, _, b = _side(rows, 'paper')
    codes = {c for r in rows for c in (r.get('match') or {}).get('classifications', [])}
    blocks = [r[k] for r in rows for k in ('blocking','priorLocalBlock') if r.get(k)]
    issues = {i.get('kind') for r in rows for i in r.get('paperIssues', [])}
    flags = []
    if 'live_fok_zero_fill' in codes:
        flags.append('fok_zero')
    for block in blocks:
        stage = block.get('stage')
        flags.append(stage if stage in ('pre_sign','pre_send','prepare','risk') else 'blocked')
    if 'NO_FILL' in issues:
        flags.append('paper_no_fill')  # Historical T121 event may have no side.
    if 'DATA_GAP' in issues:
        flags.append('gap')
    if not paper['filled'] and not any(r.get('paper') for r in rows) and 'NO_FILL' not in issues:
        flags.append('paper_missing')
    if not order:
        if blocks:
            live['status'] = 'blocked'
        else:
            flags.append('live_missing')
    if any(c in codes for c in ('initial_capital_mismatch','budget_mismatch')):
        flags.append('funds')
    sides = {r.get('side') for r in rows}
    if (not trusted or a or b or 'strategy_hash_mismatch' in codes or len({r.get('slug') for r in rows}) > 1
            or any(r.get('status') == 'ambiguous' for r in rows)):
        return dict(startUs=start, group='conflict', flags=['conflict'], live={}, paper={})
    if live['pending'] or paper['pending']:
        group = 'pending'
    elif live['filled'] and paper['filled']:
        if len(sides) != 1:
            group = 'opposite'
        elif 'level' not in live or 'level' not in paper:
            group = 'no_level'
        else:
            group = 'same' if live['level'] == paper['level'] else 'different'
    elif live['filled'] or paper['filled']:
        group = 'live' if live['filled'] else 'paper'
    else:
        group = 'missing' if 'paper_missing' in flags or 'live_missing' in flags else 'neither'
    side = next(iter(sides)) if len(sides) == 1 else None
    result = dict(startUs=start, side=side, group=group, live=live, paper=paper)
    if blocks and not order and len(blocks) == 1:
        runtime = (blocks[0].get('comparisonContext') or {}).get('runtime',{})
        if type(runtime.get('step')) is int:
            live['level'] = runtime['step'] + 1
    if 'level' in live and 'level' in paper:
        result['levelDelta'] = live['level'] - paper['level']
    if motion := entry_motion(order.get('entryMotion') or {}, side, order.get('decisionUs')):
        result['motion'] = motion
    target = order or (blocks[0] if len(blocks) == 1 else {})
    at = target.get('decisionUs')
    info = follow((target.get('comparisonContext') or {}).get('follow'), start, at)
    # Same-market waits are context only. For a decision never borrow a later
    # observation, or assign a different side's round to this order.
    eligible = [t for t in traces if t.get('mode') == 'live' and t.get('side') in (None,side)
                and start <= t['atUs'] < start+ROUND and (not at or t['atUs'] <= at)]
    for t in eligible:
        if t.get('reasonCode') in WAIT:
            flags.append('risk_check' if t['reasonCode']=='risk' else t['reasonCode'])
    if eligible:
        latest = max(eligible,key=lambda t:t['atUs'])
        result['lastCheckUs'] = latest['atUs']
        if latest.get('reasonCode') in REASON_LABELS:
            result['lastCheck'] = REASON_LABELS[latest['reasonCode']]
        checks = [t for t in eligible if (not target or at == t['atUs']) and t['atUs']==latest['atUs']
                  and t.get('side') == side and t.get('follow')]
        if len(checks) == 1:
            same = follow(checks[0]['follow'],start,latest['atUs'])
            if all(same[k] == info[k] for k in same.keys() & info.keys()):
                info = {**same, **info}
            else:
                flags.append('follow_conflict')
                info = {}
    if info:
        result['follow'] = info
        result['followAtUs'] = at or result.get('lastCheckUs')
        for key, code in [('positionUs','position'),('settlementUs','settlement_wait'),('walletUs','wallet_wait')]:
            if info.get('waits',{}).get(key):
                flags.append(code)
    result['reasons'] = list(dict.fromkeys(r for v in blocks for r in v.get('reasons',[]) if r in REASONS))[:8]
    result['flags'] = list(dict.fromkeys(flags))
    return result


def _path(markets, spans, active):
    fork = previous = prior_segment = None
    for index,row in enumerate(markets):
        row['sequence'] = index
        start = row['startUs']
        segment = tuple(next((i for i,w in enumerate(ranges) if w['fromUs'] <= start
                              and (w['toUs'] or 2**53) >= start+ROUND),None) for ranges in (spans,active))
        full = None not in segment
        usable = full and row['group'] not in ('conflict','missing','pending','no_level') and 'gap' not in row['flags']
        excluded = row.pop('_filtered',False)
        if not usable or segment != prior_segment or excluded:
            row['breakTrades'] = True
        prior_segment = segment if usable else None
        if not usable or not previous or previous['startUs']+ROUND != start:
            previous = fork = None
            row['breakBefore'] = True
        if not full:
            row['flags'].append('partial')
        if previous:
            row['priorLevels'] = {k:previous[k].get('level') for k in ('live','paper')}
            if 'levelDelta' in row and 'levelDelta' in previous:
                row['levelGapChange'] = abs(row['levelDelta']) - abs(previous['levelDelta'])
        divergent = row['group'] in ('different','live','paper','opposite') or bool(row.get('levelDelta'))
        if not fork and divergent and row['group'] not in ('pending','missing','conflict'):
            fork = start
        if fork:
            row['forkUs'] = fork
            row['distance'] = (start-fork)//ROUND
            if row['group'] == 'same':
                row['realigned'] = True
                fork = None
        previous = row if usable else None


def _totals(rows, key):
    pnl = Decimal(0)
    wins = settled = streak = longest = fills = trade_streak = max_trades = 0
    for row in rows:
        item = row[key]
        fills += int(bool(item.get('filled')))
        if row.get('breakBefore') or 'pnl' not in item:
            streak = 0
        if row.get('breakTrades') or ('pnl' not in item and item.get('status') not in (*EMPTY,'blocked')):
            trade_streak = 0
        if 'pnl' not in item:
            continue
        delta = Decimal(item['pnl'])
        pnl += delta
        settled += 1
        wins += int(delta > 0)
        streak = streak+1 if delta < 0 else 0
        longest = max(longest,streak)
        trade_streak = trade_streak+1 if delta < 0 else 0
        max_trades = max(max_trades,trade_streak)
    return dict(fills=fills,settled=settled,wins=wins,pnl=str(pnl) if settled else None,
                winRate=wins/settled if settled else None,longestLoss=longest, longestTradeLoss=max_trades)


def analyze(rows, spans, active, *, starts=None, traces=None, trusted=True):
    """Filter by market, never by order inside a market. No cross-gap attribution."""
    groups = defaultdict(list)
    excluded = set()
    for row in rows:
        start = row.get('startUs')
        if valid(start) and (starts is None or start in starts):
            groups[start].append(row)
        elif valid(start):
            excluded.add(start)
    if len(groups) > LIMIT:
        return dict(total=len(groups),limit=LIMIT,markets=[])
    markets = []
    skipped = False
    for start in sorted(groups.keys() | excluded):
        if start in excluded:
            skipped = True
            continue
        batch = groups[start]
        # Two disjoint partial packages can describe different pieces of the
        # same market. Never undo the matcher's refusal to pair across that gap.
        stamps = [(r.get(k) or {}).get('decisionUs') for r in batch for k in ('paper','live') if r.get(k)]
        instants = [t for t in stamps if valid(t)]
        span = next((w for w in spans if instants and w['fromUs'] <= min(instants)
                     and max(instants) < w['toUs']),None)
        verified = trusted and (len(batch)==1 or (span and len(stamps)==len(instants)))
        samples = [t for t in (traces or {}).get(start,()) if span and span['fromUs'] <= t['atUs'] < span['toUs']]
        markets.append(_market(start,batch,samples,verified))
        markets[-1]['_filtered'] = skipped
        skipped = False
    _path(markets,spans,active)
    with localcontext() as ctx:
        ctx.prec = 64
        return dict(total=len(markets),limit=LIMIT,markets=markets,counts=dict(Counter(m['group'] for m in markets)),
                    **{k:_totals(markets,k) for k in ('live','paper')})
