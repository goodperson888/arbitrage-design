"""Local, on-demand paper/live evidence. Never serialize raw source dictionaries."""
from collections import defaultdict
import json
import math
import re
import sqlite3
import time
import zlib

from .decision_window import DIRECTION_REASONS, inventory_spec, plan, window
from .paper_seconds import Samples
from .order_evidence import LOCAL, MAX_REASONS, MOVES, REASONS, safe_details
from .history import DecisionHistory, diagnostics_path
from .matcher import DETAIL_LABELS, LABELS
from .replay import PHASES, ROUND, SECOND, SIDES, paper_slot
from .follow import TIMES, context, follow, reason_evidence, valid
from .trace_evidence import TRACE_CODES, describe
from .sources import MAX_BODY, ScanLimit, _decode, resolve_v2_path


_STATUS = (*LABELS, 'settled', 'partial_filled', 'filled', 'pending', 'canceled', 'unknown',
           'rejected', 'idle', 'anomaly', 'no_fill', 'blocked')
_STATES = ('missing', 'stale', 'empty', 'below_min', 'above_cap', 'in_range')
_BLOCKS = ('盘口缺失', '盘口时间戳缺失', '盘口来源超过2秒', '盘口接收超过2秒', '盘口时间超前',
           '有效卖盘缺失', '卖一低于下限', '卖一超出上限', '限价内深度未通过1U检查',
           '校时未就绪或已过期', '等待新鲜已收盘指标', 'Spot陈旧或缺少本场精确开盘价',
           'ATR或价格预热中', '等待本场60秒Spot历史', '距离时间分数不足1', '趋势与距离方向不一致',
           '等待同向真实翻转交集', '盘口陈旧', '盘口超过2秒', *DIRECTION_REASONS)
_ENUMS = dict(status=_STATUS, statusDetail=tuple(DETAIL_LABELS), side=SIDES, sizing=('fixed', 'martin11'),
              mode=('live', 'paper'), stage=(*PHASES, 'pre_sign', 'pre_send', 'prepare', 'unknown'),
              rejectStage=(*LOCAL, 'RISK_REJECTED'), rejectOrigin=('local', 'venue', 'unknown', 'conflict'),
              move1=MOVES, move3=MOVES, move5=MOVES,
              state=_STATES, source=('inventory', 'legacy', 't121-v1'),
              freshnessSource=('market_stream', 'clob_rest_snapshot', 'missing'),
              amountMode=('principal', 'budget', 'total', 'fee_inclusive'),
              confidence=('candidate', 'decision_id', 'unmatched', 'ambiguous'), reason=(*_BLOCKS, *REASONS), **TRACE_CODES)
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_OPTIONAL_STRINGS = {'mode', 'side', 'stage', 'sizing', 'amountMode', 'state', 'freshnessSource',
                     'strategyId', 'definitionHash', 'sourceHash', 'contentHash', 'configHash',
                     'blockReason', 'reason', 'source'}

_BOOLS = ('executionComparable', 'accountComparable', 'settledComparable', 'probeAllowed',
          'probeQuotePassed', 'synced', 'clockSynced', 'fok', 'secondsOnly',
          'decisionDerived', 'quantityDerived', 'oppositeOrder')
_NUMBERS = '''atUs rejectedUs decisionUs executionUs startUs endUs marketStartUs marketEndUs submittedUs acknowledgedUs
confirmedUs budget step level initialCapital quantity vwap fee cost pnl probeAtUs spot spotSourceUs anchor
barEndUs barReceivedUs atr score askMin strategyCap feeRate feeExponent bestAsk bestAskShares tickSize cap
availableShares minShares sourceUs receivedUs verifiedUs requestedUs rawSourceUs rawReceivedUs wsSourceUs
wsReceivedUs sourceAgeUs receivedAgeUs rawSourceAgeUs rawReceivedAgeUs wsSourceAgeUs wsReceivedAgeUs
clockRound clockUncertaintyUs rttMs localAheadMs sourceAgeMs receivedAgeMs referenceAsk ask actualDelayMs
plannedDelayMs schedulerLatenessMs priceCap depthAtCapShares samples expected missing firstUs'''.split()


def _numeric(value):
    return ((type(value) in (float, int) and abs(value) < 2**53 and math.isfinite(value)) or
            (isinstance(value, str) and re.fullmatch(r'-?(?:[0-9]{1,16}(?:\.[0-9]{1,32})?|\.[0-9]{1,32})', value)))


def _optional_mapping(value, depth=0):
    """Project v0.3.6 optional evidence without allowing arbitrary source text."""
    if not isinstance(value, dict) or depth > 3:
        return {}
    result = {}
    for key, item in list(value.items())[:32]:
        if not isinstance(key, str) or len(key) > 64:
            continue
        if isinstance(item, dict):
            child = _optional_mapping(item, depth + 1)
            if child:
                result[key] = child
        elif isinstance(item, list):
            if key in ('riskReasons', 'missing', 'present'):
                values = [v for v in item[:16] if isinstance(v, str) and len(v) <= 180]
                if values:
                    result[key] = values
        elif type(item) in (bool, int, float) or _numeric(item):
            result[key] = item
        elif key in _OPTIONAL_STRINGS and isinstance(item, str) and len(item) <= 180:
            if key.endswith('Hash') and not _HASH.fullmatch(item):
                continue
            if key == 'blockReason' and item not in (*_BLOCKS, *REASONS):
                continue
            result[key] = item
    return result


def _fields(obj):
    if not isinstance(obj, dict):
        return {}
    result = {k: obj[k] for k in _NUMBERS if k in obj and _numeric(obj[k])}
    result.update({k: obj[k] for k in _BOOLS if type(obj.get(k)) is bool})
    result.update({k: obj[k] for k, choices in _ENUMS.items() if obj.get(k) in choices})
    result.update({k:obj[k] for k in TIMES if valid(obj.get(k))})
    if obj.get('riskStatus') in ('blocked','allowed','unknown'):
        result['riskStatus'] = obj['riskStatus']
    for key, project in [('comparisonContext',context),('reasonEvidence',reason_evidence),('follow',follow)]:
        if clean := project(obj.get(key)):
            result[key] = clean
    for key in ('book', 'decisionBook', 'executionBook', 'bookSummary', 'decisionTrace'):
        if isinstance(obj.get(key), dict):
            result[key] = _optional_mapping(obj[key])
            if key in ('book', 'decisionBook', 'executionBook', 'bookSummary'):
                levels = obj[key].get('levels')
                if isinstance(levels, list):
                    result[key]['levels'] = [v for v in levels[:32] if isinstance(v, list) and len(v) == 2
                                             and all(_numeric(x) for x in v)]
    for key in ('riskReasons',):
        if isinstance(obj.get(key), list):
            result[key] = [v for v in obj[key][:16] if isinstance(v, str) and len(v) <= 180 and
                           (v in (*_BLOCKS, *REASONS))]
    for key in ('wouldSend',):
        if type(obj.get(key)) is bool:
            result[key] = obj[key]
    if isinstance(obj.get('blockReason'), str) and obj['blockReason'] in (*_BLOCKS, *REASONS):
        result['blockReason'] = obj['blockReason']
    for key in ('definitionHash', 'sourceHash', 'contentHash', 'configHash'):
        if isinstance(obj.get(key), str) and _HASH.fullmatch(obj[key]):
            result[key] = obj[key]
    return result


def _block(block):
    result = _fields(block)
    reasons = block.get('reasons')
    if isinstance(reasons, list):
        result['reasons'] = [r for r in reasons[:MAX_REASONS] if r in REASONS]
    return result


def _comparison(row):
    result = _fields(row)
    from ..candidates.inventory import REGISTRY
    if (re.fullmatch(r'T[0-9]{3}(?:_[A-Z0-9]{1,12}){1,5}', row.get('strategyId', '')) or
            any(s['id'] == row.get('strategyId') for s in REGISTRY['strategies'])):
        result['strategyId'] = row['strategyId']
    if re.fullmatch(r'(?:btc|eth|sol|xrp)-updown-5m-[0-9]{10}', row.get('slug', '')):
        result['slug'] = row['slug']
    for key in ('paper', 'live', 'match'):
        result[key] = _fields(row[key]) if row.get(key) else None
    result['blocking'] = _block(row['blocking']) if row.get('blocking') else None
    if row.get('priorLocalBlock'):
        result['priorLocalBlock'] = _block(row['priorLocalBlock'])
    result['delta'] = {k:v for k,v in row.get('delta',{}).items()
                       if k in ('decisionMs','executionMs','vwap','quantity','fee','cost','pnl') and _numeric(v)}
    if row.get('paperIssues'):
        from .client_candle import _ISSUES, _REASONS
        result['paperIssues'] = [dict(atUs=i['atUs'],kind=i['kind'],reason=i.get('reason') if i.get('reason') in _REASONS else None)
                                 for i in row['paperIssues'][:8] if i.get('kind') in _ISSUES and _numeric(i.get('atUs'))]
    if result['live'] is not None:
        live = result['live']
        live.update(safe_details(row['live'], result.get('side'), live.get('decisionUs')))
        live['fok'] = live['orderType'] == 'FOK' if live.get('orderType') else None
    if result['match'] is not None:
        result['match']['classifications'] = [k for k in DETAIL_LABELS if k in row['match'].get('classifications', ())]
    return result


def _first(directions, probes):
    return dict(firstDirection={k: directions[k] for k in SIDES if _numeric(directions.get(k))},
                firstProbe={k: [v[0], v[1] if type(v[1]) is bool else None] for k, v in probes.items()
                            if k in SIDES and isinstance(v, list) and len(v) == 2 and _numeric(v[0])})


def _paper(directory, inst, row, lookup=None):
    source, account = inst['source'], inst['paperAccountId']
    if source == 't121-v1':
        # Never use inventory snapshots or the first 1U probe for a candle strategy.
        return (dict(ledger=_fields(row['paper'])) if row.get('paper') else {}), {}
    if source == 'inventory' and not inventory_spec(inst):
        return {}, {}
    data = lookup(row['startUs']) if lookup else paper_slot(diagnostics_path(directory), source, account, row['startUs'])
    if not data or data['marketId'] != row['slug']:
        return {}, {}
    stages = data.get('stages', {})
    result = dict(_fields(data), **_fields(stages), **_first(stages.get('firstDirection', {}), stages.get('firstProbe', {})))
    result['attempts'] = [_fields(a) for a in data.get('attempts', []) if a.get('side') == row['side']][:32]
    result['firstEvidence'] = {s: _fields(v) for s, v in stages.get('firstEvidence', {}).items() if s in SIDES}
    for group in ('directionBlocks', 'probeBlocks'):
        result[group] = {k: v for k, v in stages.get(group, {}).items() if k in _BLOCKS and _numeric(v)}
    result['gaps'] = [g for g in stages.get('gaps', []) if len(g) == 2 and all(_numeric(x) for x in g)]
    return result, data


def _read(path, targets):
    """One bounded read per export, never stored in the polling snapshot."""
    history, traces = DecisionHistory(), defaultdict(dict)
    if not targets:
        return history.groups, traces
    starts = sorted({start for _, start in targets})
    budget, deadline = [64 * 1024 * 1024], time.monotonic() + 8
    db = sqlite3.connect(resolve_v2_path(str(path)).as_uri() + '?mode=ro', uri=True, timeout=.15)
    try:
        db.execute('PRAGMA query_only=ON')
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('events', 'observations'):
            if table not in tables:
                continue
            obs = table == 'observations'
            where = '' if obs else "kind='ENTRY_CHECK' AND "
            # Sparse date selections: avoid fetching bodies of unrelated rounds.
            sql = (f'SELECT at_us, CASE WHEN length(body)<=? THEN body END FROM {table} WHERE {where}'
                   f'at_us>=? AND at_us<? AND (at_us / {ROUND}) IN ({",".join("?" for _ in starts)}) LIMIT 100001')
            params = (MAX_BODY, starts[0], starts[-1] + ROUND, *(s // ROUND for s in starts))
            for i, (at, body) in enumerate(db.execute(sql, params)):
                if i == 100000 or time.monotonic() > deadline:
                    raise ScanLimit('导出读取量过大，请缩小日期范围')
                if body is None:
                    continue
                try:
                    if obs and isinstance(body, bytes) and not body.startswith((b'Z', b'{')):
                        body = b'Z' + body
                    value = _decode(body, budget)
                    raw = value.get('decisionTrace') or {}
                    iid = raw.get('instanceId') or value.get('instanceId')
                    key = iid, at // ROUND * ROUND
                    if key not in targets or (raw or value).get('mode') != 'live':
                        continue
                    inst = targets[key]
                    trace = history._ingest(at, value, 'observation' if obs else 'event', {iid: inst})
                    if not trace:
                        continue
                    book = raw.get('book') or {}
                    if isinstance(book, dict) and isinstance(book.get('levels'), list):
                        trace['book']['levels'] = book['levels'][:32]
                    marker = at, trace['stage'], trace.get('side')
                    if len(traces[key]) >= 900 and marker not in traces[key]:
                        raise ScanLimit('单场记录过多，无法导出')
                    saved = traces[key].setdefault(marker, _fields(trace))
                    for field in (*TRACE_CODES, 'follow'):
                        if field in trace:
                            if saved.setdefault(field, trace[field]) != trace[field]:
                                history.groups[(*key, 'live')]['conflict'] = True
                except ScanLimit:
                    raise
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError, zlib.error):
                    continue  # Never infer a decision from missing or conflicting evidence.
    finally:
        db.close()
    return history.groups, traces


def _target(row, instances):
    ids, start = row.get('instanceIds', []), row.get('startUs')
    if (len(ids) != 1 or row['status'] == 'ambiguous' or not start or start % ROUND or
            row.get('endUs') not in (None, start + ROUND) or row.get('slug') != f'btc-updown-5m-{start // SECOND}' or
            'strategy_hash_mismatch' in row['match'].get('classifications', ())):
        return None
    inst = instances.get(ids[0])
    if not inst or any(not inst.get(k) or inst[k] != row.get(k) for k in ('strategyId', 'sizing', 'source', 'paperAccountId')):
        return None
    return ids[0], start


def _timeline(traces, anchor):
    ordered = sorted(traces.values(), key=lambda t: t['atUs'])
    if not anchor:
        return ordered[:5], None
    sec = anchor // SECOND
    before = [t for t in ordered if t['atUs'] // SECOND < sec]
    same = [t for t in ordered if t['atUs'] // SECOND == sec]
    after = [t for t in ordered if t['atUs'] // SECOND > sec]
    return before[-3:] + same + after[:3], bool(same)


def build(path, directory, selected, instances, *, evidence=None, paper_lookup=None):
    by_id = {i['instanceId']: i for i in instances}
    keys = [_target(row, by_id) for row in selected]
    try:
        # Imported snapshots provide their own validated traces. They must never
        # fall through to the connected database, even with no saved samples.
        groups, traces = evidence if evidence is not None else _read(path, {key: by_id[key[0]] for key in keys if key})
    except (sqlite3.Error, OSError, ScanLimit) as exc:
        raise ValueError('诊断读取失败或超出限额，请检查关联或缩小日期范围') from exc
    wanted, candle_wanted, specs = set(), set(), {}
    for row, key in zip(selected, keys):
        if key and not groups.get((*key, 'live'), {}).get('conflict'):
            if key[0] not in specs:
                specs[key[0]] = inventory_spec(by_id[key[0]])
            center = plan(row)
            if specs[key[0]] and center:
                wanted.update(center[2])
            elif center and row.get('source') == 't121-v1' and evidence is not None:
                # Only verified client profiles enter by_id. Do not mix inventory and T121 frames.
                candle_wanted.update(center[2])
    paper_samples = Samples(directory, wanted)
    candle_samples = Samples(directory,candle_wanted,candle=True) if candle_wanted else None
    records, size = [], 0
    for n, (row, key) in enumerate(zip(selected, keys), 1):
        diagnostics = []
        comparison = _comparison(row)
        boundary = '场次、规则或身份不唯一，不自动归属'
        if key:
            slot = groups.get((*key, 'live'), {})
            if not slot.get('conflict'):
                anchor = (row.get('paper') or {}).get('decisionUs')
                try:
                    paper, raw = _paper(directory, by_id[key[0]], row, paper_lookup)
                except (sqlite3.Error, ValueError, OSError, KeyError, TypeError, IndexError, AttributeError, RecursionError, zlib.error):
                    paper, raw = {}, {}
                anchor = anchor or (row.get('live') or {}).get('decisionUs')
                timeline, same = _timeline(traces[key], anchor)
                samples = slot.get('samples', 0)
                blocks = [comparison[k] for k in ('priorLocalBlock', 'blocking') if comparison.get(k)]
                frames = candle_samples if row.get('source') == 't121-v1' else paper_samples
                paired = window(row, raw, specs[key[0]], frames, traces[key], _fields, _BLOCKS, blocks=blocks)
                diagnostics.append(dict(paper=paper, anchorUs=anchor, traceTimeline=[describe(t) for t in timeline], decisionWindow=paired,
                    sameSecondSaved=same, observationSeconds=samples.bit_count(),
                    observationHoles=(samples.bit_length() - (samples & -samples).bit_length() + 1 - samples.bit_count()) if samples else None,
                    phases={k: v.bit_count() for k, v in slot.get('phases', {}).items() if k in PHASES},
                    bookStates={k: v.bit_count() for k, v in slot.get('books', {}).items() if k in _STATES},
                    **_first(slot.get('first', {}), slot.get('probes', {}))))
                if row.get('source') == 't121-v1':
                    boundary = ('T121 纸上订单可核对' if paper else '未取得可归属的 T121 纸上订单') + '，无完整逐秒阶段'
                else:
                    boundary = '纸上阶段记录可用' if paper else '纸上阶段证据缺失或无法核对'
                boundary += '；' + (
                    '原时间线锚点同秒有实盘记录' if same else '原时间线锚点未取得实盘同秒证据，不代表未触发')
        record = dict(number=n, comparison=comparison, diagnostics=diagnostics, evidenceBoundary=boundary)
        size += len(json.dumps(record, ensure_ascii=False).encode())
        if size > 12 * 1024 * 1024:
            raise ValueError('文件过大，请缩小日期范围')
        records.append(record)
    return records
