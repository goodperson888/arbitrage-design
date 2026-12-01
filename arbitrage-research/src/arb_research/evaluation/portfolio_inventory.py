"""Read/reconcile the frozen T087 inventory without changing old experiments."""
from collections import defaultdict
import gzip
import hashlib
import json

from .portfolio import archived_items
from .round_accounting import chain_rounds
from ..features.ema import allows
from ..sizing.martingale import replay


OLD = {
    'T070': 't070_supertrend_direction_20261120',
    'T071': 't071_supertrend_robustness_20261120',
    'T072': 't072_supertrend_timeframes_20261120',
    'T073': 't073_ema_filters_20261120',
    'T074': 't074_entry_scope_20261121',
}
RECENT = {
    'reverse': 't079_extended_round_cycles_20261128/20261128T082237586770Z',
    'deadline': 't083_follow_entry_deadline_20261130/20261130T075307742253Z',
    'patterns': 't084_candle_pattern_cycles_20261130/20261130T081739192948Z',
    'follow': 't086_bounded_follow_20261130/20261130T124342280632Z',
}
KEEP = ('marketId', 'startUs', 'endUs', 'executionUs', 'releaseUs', 'decisionUs',
        'side', 'winner', 'won', 'quantity', 'fee', 'cost', 'pnl', 'budget',
        'bookSourceUs', 'bookReceivedUs', 'levels')


def load(path):
    with gzip.open(path, 'rt', encoding='utf-8') if str(path).endswith('.gz') else path.open(encoding='utf-8') as stream:
        return json.load(stream)


def array_items(path, chunk_size=65536):
    """Stream a JSON array, including across UTF-8/decoder boundaries."""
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
        whitespace()
        if not buffer.startswith('['):
            raise ValueError('expected JSON array')
        buffer = buffer[1:]
        decoder = json.JSONDecoder()
        first = True
        while True:
            whitespace()
            if buffer.startswith(']'):
                if buffer[1:].strip() or stream.read().strip():
                    raise ValueError('trailing array data')
                return
            if not first:
                if not buffer.startswith(','):
                    raise ValueError('missing array separator')
                buffer = buffer[1:]
                whitespace()
                if buffer.startswith(']'):
                    raise ValueError('trailing array comma')
            while True:
                try:
                    item, end = decoder.raw_decode(buffer)
                    # A numeric token may continue in the next chunk.
                    if (end == len(buffer) and not eof
                            or end < len(buffer) and buffer[end] not in ' \t\r\n,]'):
                        raise json.JSONDecodeError('need delimiter', buffer, end)
                except json.JSONDecodeError:
                    if eof:
                        raise
                    more = stream.read(chunk_size)
                    eof = not more
                    buffer += more
                    if len(buffer) > 64 * 1024 * 1024:
                        raise ValueError('array item exceeds 64 MiB')
                else:
                    buffer = buffer[end:]
                    yield item
                    break
            first = False


def legacy_rounds(summary, ledger, rounds=11):
    """Recover exact paid P&L partitions; preserve legacy gap carry semantics."""
    if rounds == 1:
        return dict(completedPnl=summary['netPnl'], completedRounds=len(ledger),
                    negativeWinningRounds=0, failurePnl=0., failures=0,
                    stopPnl=0., stopped=bool(summary['rejections'].get('bankroll_stop')),
                    unfinishedPnl=0., unfinishedLosses=0,
                    gapPnl=None, gapRounds=None, maxChainLosses=0,
                    partitionComplete=True, gapHandling='legacy_no_gap_reset')
    completed = failed = active = 0.
    completed_n = failed_n = negative = longest = losses = 0
    for t in ledger:
        active += t['pnl']
        losses = 0 if t['won'] else t['round']
        longest = max(longest, losses)
        if t['won']:
            completed += active
            completed_n += 1
            negative += active < -1e-8
            active = 0.
        elif t['round'] == 11:
            failed += active
            failed_n += 1
            active = 0.
            losses = 0
    stopped = bool(summary['rejections'].get('bankroll_stop'))
    assert abs(completed + failed + active - summary['netPnl']) < 1e-7
    return dict(completedPnl=completed, completedRounds=completed_n,
                negativeWinningRounds=negative, failurePnl=failed, failures=failed_n,
                stopPnl=active if stopped else 0., stopped=stopped,
                unfinishedPnl=0. if stopped else active,
                unfinishedLosses=0 if stopped else losses,
                gapPnl=None, gapRounds=None, maxChainLosses=longest,
                partitionComplete=True, gapHandling='legacy_no_gap_reset')


def recent_key(spec, profile, sizing):
    if spec['group'] == 'patterns':
        return 'patterns', '|'.join(map(str, (profile, spec['rule'], sizing, spec['minRemaining'], 'all')))
    if spec['group'] == 'reverse':
        capital = 100. if sizing == 'fixed' else 2047.
        return 'reverse', f"binance_closed|{profile}|{spec['rule']}|{sizing}|{capital}|all"
    if spec['minRemaining'] == 30:
        return 'deadline', f"binance_closed|{profile}|{spec['rule']}|{sizing}|2047.0|30|all"
    return 'follow', f"{spec['threshold']}|{spec['horizon']}|{spec['minRemaining']}|{sizing}|{profile}|all"


def recent_stat_key(source, row):
    if source == 'patterns':
        parts = (row['profile'], row['rule'], row['sizing'], row['cutoffSeconds'], row['split'])
    elif source == 'follow':
        parts = (row['threshold'], row['horizon'], row['cutoffSeconds'], row['sizing'], row['profile'], row['split'])
    else:
        parts = (row['source'], row['profile'], row['rule'], row['sizing'], row['capital'])
        if source == 'deadline':
            parts += (row['cutoffSeconds'],)
        parts += (row['split'],)
    return '|'.join(map(str, parts))


def verify(summary, ledger):
    assert len(ledger) == summary['n']
    assert sum(t['won'] for t in ledger) == summary['wins']
    for field in ('netPnl', 'fees', 'spent'):
        key = {'netPnl': 'pnl', 'fees': 'fee', 'spent': 'cost'}[field]
        assert abs(sum(t[key] for t in ledger) - summary[field]) < 1e-7
    for t in ledger:
        assert t['executionUs'] < t['endUs'] <= t['releaseUs']
        assert 0 <= t['executionUs'] - t['bookSourceUs'] <= 2_000_000
        assert 0 <= t['executionUs'] - t['bookReceivedUs'] <= 2_000_000


def old_candidates(base, study, specs, inputs):
    wanted = {s['rule'] for s in specs}
    grouped = defaultdict(list)
    if study == 'T073':
        decision_path = base / OLD[study] / 'ema_decisions.json.gz'
        inputs.add(decision_path)
        decisions = {r['decisionUs']: {int(k): v for k, v in r['features'].items()}
                     for r in array_items(decision_path)}
        paths = [base / 't068_atr_candidates_20261118/entries.json.gz',
                 base / OLD['T072'] / 'entries.json.gz']
        # T068's archive directory name is taken from the frozen source manifest.
        paths[0] = next(base.glob('t068_*/entries.json.gz'))
    else:
        decisions, paths = {}, [base / OLD[study] / 'entries.json.gz']
    for path in paths:
        inputs.add(path)
        for e in array_items(path):
            rule = e.get('rule', e['strategy'])
            if rule not in wanted or e['odds'] != 'gross_le_050' or e['delayMs'] not in (300, 1000):
                continue
            if (study in ('T071', 'T072', 'T074') or study == 'T073' and rule not in ('A5', 'A6', 'A7')) and e['publicationLagMs'] != 1000:
                continue
            variant = e.get('profile', '') if study == 'T074' else ''
            for spec in specs:
                if spec['rule'] != rule or study == 'T074' and spec['variant'] != variant:
                    continue
                if study == 'T073' and not allows(spec['variant'], e['side'], decisions[e['decisionUs']]):
                    continue
                profile = 'main' if e['delayMs'] == 300 else 'delay1000'
                grouped[spec['id'], profile].append(e)
    return grouped


def load_inventory(root, specs):
    base = root / 'outputs/research_tests'
    accounts, inputs = {}, set()
    for study in OLD:
        selected = [s for s in specs.values() if s['study'] == study]
        path = base / OLD[study] / 'results.json'
        inputs.update((path, path.with_name('manifest.json')))
        summaries = load(path)
        grouped = old_candidates(base, study, selected, inputs)
        for spec in selected:
            for profile in ('main', 'delay1000'):
                delay = 300 if profile == 'main' else 1000
                entries = grouped[spec['id'], profile]
                for sizing, original_size, capital, rounds in (('fixed', 'fixed', 100., 1), ('martin11', 'martin11_2047', 2047., 11)):
                    candidates = [r for r in summaries if r.get('rule', r.get('strategy')) == spec['rule']
                        and r['side'] == 'BOTH' and r['odds'] == 'gross_le_050'
                        and r['delayMs'] == delay and r['split'] == 'all' and r['sizing'] == original_size
                        and (study not in ('T071', 'T072', 'T074') or r['publicationLagMs'] == 1000)
                        and (study != 'T073' or r['variant'] == spec['variant'])
                        and (study != 'T074' or r['profile'] == spec['variant'])]
                    assert len(candidates) == 1, (spec['id'], profile, sizing, len(candidates))
                    expected = candidates[0]
                    summary, trades = replay(entries, rounds, capital)
                    for field in ('n', 'wins', 'netPnl', 'fees', 'spent', 'maxDrawdown', 'maxBudget', 'capLossCycles'):
                        assert abs(summary[field] - expected[field]) < 1e-7, (spec['id'], profile, sizing, field)
                    lookup = {(e['marketId'], e['side'], e['executionUs']): e for e in entries}
                    normalized = []
                    for t in trades:
                        e = lookup[t['marketId'], t['side'], t['executionUs']]
                        release = max(e['endUs'] + 60_000_000, e.get('labelAvailableUs') or 0)
                        normalized.append({**{k: e[k] for k in ('marketId', 'startUs', 'endUs', 'executionUs', 'decisionUs', 'side', 'winner', 'bookSourceUs', 'bookReceivedUs', 'levels')},
                                           **{k: t[k] for k in ('won', 'quantity', 'fee', 'cost', 'pnl', 'budget')}, 'releaseUs': release})
                    verify(summary, normalized)
                    accounts[spec['id'], profile, sizing] = dict(stats=summary, accounting=legacy_rounds(summary, trades, rounds), ledger=normalized)
        print(f'{study}: {len(selected)*4} original accounts replayed exactly', flush=True)
    wanted = defaultdict(dict)
    for spec in specs.values():
        if spec['study'] in OLD:
            continue
        for profile in ('main', 'delay1000'):
            for sizing in ('fixed', 'martin11'):
                source, encoded = recent_key(spec, profile, sizing)
                wanted[source][encoded] = (spec['id'], profile, sizing)
    for source, keys in wanted.items():
        folder = base / RECENT[source]
        kind = 'cycles.json.gz' if source == 'reverse' else 'episodes.json.gz'
        inputs.update(folder / n for n in ('manifest.json', 'statistics.json', 'ledgers.json.gz', kind))
        summaries = {recent_stat_key(source, r): r for r in load(folder / 'statistics.json')}
        chains = dict(archived_items(folder / kind, keys))
        for encoded, trades in archived_items(folder / 'ledgers.json.gz', keys):
            summary = summaries[encoded]
            ledger = [{k: t[k] for k in KEEP} for t in trades]
            verify(summary, ledger)
            accounts[keys[encoded]] = dict(stats=summary, accounting=chain_rounds(summary, chains[encoded]), ledger=ledger)
        print(f'{source}: {len(keys)} frozen accounts reconciled', flush=True)
    assert len(accounts) == len(specs) * 4
    for spec in specs.values():
        original = accounts[spec['id'], 'main', 'martin11']['stats']
        assert original['n'] == spec['historical']['n'], spec['id']
        assert abs(original['netPnl'] - spec['historical']['netPnl']) < 1e-7, spec['id']
    return accounts, inputs


def ledger_signature(trades):
    rows = [[t[k] for k in ('marketId', 'executionUs', 'releaseUs', 'side', 'quantity', 'cost', 'pnl')] for t in trades]
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()
