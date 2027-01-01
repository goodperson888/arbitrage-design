"""Read-only explanation of saved five-minute decisions. Never pairs money or infers fills."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
import sqlite3
import time

from ..entry_records import BEIJING, SECOND, _finish, _read_day
from .sources import _scalars
from .follow import follow
from .trace_evidence import TRACE_CODES, describe

ROUND = 300 * SECOND
SIDES = ('UP', 'DOWN')
PHASES = ('signal', 'probe', 'resize', 'intent', 'preflight', 'observe', 'risk', 'retry', 'hold')
TRACE_FIELDS = (
    'atUs',
    'marketStartUs',
    'marketEndUs',
    'side',
    'sizing',
    'mode',
    'level',
    'budget',
    'amountMode',
    'stage',
    'probeAtUs',
    'probeAllowed',
    'probeQuotePassed',
    'spot',
    'spotSourceUs',
    'anchor',
    'barEndUs',
    'atr',
    'score',
    'askMin',
    'strategyCap',
    'feeRate',
    'feeExponent',
)
BOOK_FIELDS = (
    'state',
    'freshnessSource',
    'sourceUs',
    'receivedUs',
    'rawSourceUs',
    'rawReceivedUs',
    'verifiedUs',
    'wsSourceUs',
    'wsReceivedUs',
    'bestAsk',
    'bestAskShares',
    'tickSize',
    'cap',
    'availableShares',
    'levels',
)


def _mapping(x):
    return x if isinstance(x, dict) else {}


def _time(x):
    return type(x) is int and 0 < x < 2**53


def _stamp(text):
    return int(datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=BEIJING).timestamp()) * SECOND


def decision(raw, start):
    """Strictly project v1 fields; unknown versions or conflicting times are not downgraded."""
    t = _scalars(raw, TRACE_FIELDS)
    at = t.get('atUs')
    if (
        not t
        or raw.get('schemaVersion') != 1
        or not _time(start)
        or not _time(at)
        or start % ROUND
        or t.get('marketStartUs') != start
        or not start <= at < start + ROUND
        or t.get('marketEndUs', start + ROUND) != start + ROUND
        or t.get('mode') not in ('observe', 'live')
        or t.get('side') not in (*SIDES, None)
        or t.get('stage') not in PHASES
    ):
        raise ValueError('决策版本、场次或时间不符')
    probe = t.get('probeAtUs')
    if probe is not None and (not _time(probe) or not start <= probe <= at):
        raise ValueError('探测时间不符')
    for k in ('probeAllowed', 'probeQuotePassed'):
        if type(t.get(k)) is not bool:
            t.pop(k, None)
    t.update({k: raw[k] for k, choices in TRACE_CODES.items() if raw.get(k) in choices})
    if info := follow(raw.get('follow'), start, at):
        t['follow'] = info
    t['book'] = b = _scalars(raw.get('book'), BOOK_FIELDS)
    for key in ('source', 'received', 'rawSource', 'rawReceived', 'wsSource', 'wsReceived'):
        if _time(b.get(key + 'Us')):
            b[key + 'AgeUs'] = at - b[key + 'Us']
    return t


def _legacy(event, at):
    t = _scalars(event, ('side', 'mode', 'budget', 'level', 'amountMode'))
    t.update(atUs=at, secondsOnly=True, stage=event.get('code') if event.get('code') in PHASES else 'unknown')
    if t.get('side') not in SIDES:
        t.pop('side', None)
    metrics = _scalars(event.get('metrics'), ('共享核心距离分数', 'ATR'))
    t['score'], t['atr'] = metrics.get('共享核心距离分数'), metrics.get('ATR')
    network = _mapping(event.get('network') or event.get('networkEvidence'))
    book = _mapping(_mapping(network.get('books')).get(t.get('side')))
    t['book'] = _scalars(
        book, ('freshnessSource', 'sourceAgeUs', 'receivedAgeUs', 'rawSourceAgeUs', 'rawReceivedAgeUs')
    )
    stream = _mapping(book.get('stream'))
    if type(stream.get('sourceAgeUs')) is int:
        t['book']['wsSourceAgeUs'] = stream['sourceAgeUs']
    return t


def new_slot(start, mode):
    return dict(startUs=start, mode=mode, phases={}, books={}, first={}, probes={}, events={}, samples=0)


def add_trace(slot, trace, *, observation=False):
    """One bit per second per phase; evidence from events and observations may overlap."""
    at, side, stage = trace['atUs'], trace.get('side'), trace['stage']
    bit = 1 << ((at - slot['startUs']) // SECOND)
    if observation:
        slot['samples'] |= bit
    phases = slot['phases']
    phases[stage] = phases.get(stage, 0) | bit
    if trace.get('probeQuotePassed') is False:
        slot['thin'] = slot.get('thin', 0) | bit
    if side:
        slot['first'][side] = min(at, slot['first'].get(side, at))
        state = trace['book'].get('state')
        if state in ('missing', 'stale', 'empty', 'below_min', 'above_cap', 'in_range'):
            slot['books'][state] = slot['books'].get(state, 0) | bit
        probe = trace.get('probeAtUs')
        if probe and probe < slot['probes'].get(side, [2**53])[0]:
            slot['probes'][side] = [probe, trace.get('probeAllowed')]
    # Prefer the earliest actual intent over a probe, never the latest quiet second.
    rank = (
        stage == 'intent',
        stage in ('risk', 'resize', 'preflight'),
        bool(side),
        bool(trace.get('probeAtUs')),
        bool(trace['book']),
        -at,
    )
    if rank > slot.get('rank', ()):
        slot.update(rank=rank, trace=trace)


def report_slots(report):
    if (
        not isinstance(report, dict)
        or report.get('application') != 'arbitrage-live-v2'
        or report.get('reportType') != 'entryHistory'
        or report.get('schemaVersion') != 1
        or not isinstance(report.get('slots'), list)
        or not 1 <= len(report['slots']) <= 288
    ):
        raise ValueError('请选择 V2 导出的 entryHistory v1 报告（最多288场）')
    result = []
    for item in report['slots']:
        start = _stamp(item['start'])
        if start % ROUND or not isinstance(item['events'], list):
            raise ValueError('场次不完整')
        groups, marks, invalid = {}, {}, 0
        for event in item['events']:
            kind = event.get('type')
            if kind not in (
                'ENTRY_CHECK',
                'ATTEMPT',
                'PROBE_SEEN',
                'ORDER_SUBMITTING',
                'ORDER_ACK',
                'FILL_CONFIRMED',
                'RISK_REJECTED',
                'RESIZE_REJECTED',
            ):
                continue
            at = _stamp(event['time'])
            if not start <= at < start + ROUND:
                invalid += 1
                continue
            if kind != 'ENTRY_CHECK':
                marks[kind] = min(at, marks.get(kind, at))
                continue
            try:
                trace = (
                    decision(event['decisionTrace'], start) if 'decisionTrace' in event else _legacy(event, at)
                )
                if trace['atUs'] // SECOND != at // SECOND:
                    raise ValueError('时刻不符')
            except ValueError:
                invalid += 1
                continue
            mode = trace.get('mode') if trace.get('mode') in ('live', 'observe') else 'unknown'
            group = groups.setdefault(mode, new_slot(start, mode))
            add_trace(group, trace)
        if not groups:
            groups['unknown'] = new_slot(start, 'unknown')
        for slot in groups.values():
            # Redacted export does not identify which order/instance a mark belongs to.
            slot.update(anonymous=True, invalid=invalid, marketEvents=marks)
            result.append(slot)
    return result


def paper_slot(path, source, account, start):
    if not path or not path.is_file() or path.is_symlink():
        return {}
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.15)
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        rows = [r for r in _read_day(db, source, account, start, start + ROUND) if r['startUs'] == start]
        if len(rows) != 1 or rows[0]['endUs'] != start + ROUND:
            return {}
        row = rows[0]
        if source == 'inventory' and row['marketId'] != f'btc-updown-5m-{start // SECOND}':
            return {}
        stage = row.get('_stage')
        _finish(row, time.time_ns() // 1000, None)
        row['_mask'] = stage or {}
        return row
    finally:
        db.close()


def _same_second(mask, at):
    if not mask or not mask['startUs'] <= at <= mask['stopUs']:
        return '无对应窗口证据'
    bit = 1 << ((at - mask['startUs']) // SECOND)
    if not mask['seen'] & bit:
        return '该秒缺采'
    side = next((s for s in SIDES if mask.get(s, 0) & bit), '')
    reason = next(
        (
            key
            for group in ('directionBlocks', 'probeBlocks')
            for key, bits in mask.get(group, {}).items()
            if bits & bit
        ),
        '',
    )
    return ' · '.join(filter(None, (side, reason))) or '缺少方向记录'


def explain(slot, paper, *, strategy, sizing, instance='', orders=()):
    """An explanation is separate from compare() and never upgrades its confidence."""
    trace = describe(slot.get('trace', {}))
    stages = paper.get('stages', {})
    side, at = trace.get('side'), trace.get('atUs')
    reasons, warnings = [], []
    if slot.get('anonymous'):
        warnings.append('脱敏报告未核对身份，事件仅按场次列出，不归属账户')
    samples = slot['samples']
    unobserved = (
        samples.bit_length() - (samples & -samples).bit_length() + 1 - samples.bit_count() if samples else None
    )
    if unobserved:
        warnings.append(f'V2 首末逐秒证据间缺 {unobserved} 秒，可能是提前退出或未保存')
    if slot.get('invalid'):
        warnings.append('存在版本、时间或身份冲突的证据，已排除')
    if not trace or trace.get('secondsOnly'):
        warnings.append('无完整 decisionTrace，旧报告仅到秒，不能推断先后')
    if slot['mode'] != 'live':
        warnings.append('观察模式或模式不明，不据此判断漏单')
    if not stages:
        warnings.append('缺少纸上逐秒阶段证据，不能推断未触发')
    elif paper.get('partialTrace'):
        warnings.append('纸上部分时段缺少阶段统计')
    if trace.get('sizing') and trace['sizing'] != sizing:
        warnings.append('金额模式不同')
    if trace.get('amountMode') == 'principal':
        warnings.append('V2 按本金，纸上按含费预算')
    if paper.get('step') is not None and trace.get('level') is not None and paper['step'] + 1 != trace['level']:
        warnings.append('档位不同')
    try:
        if trace.get('budget') and paper.get('budget') and Decimal(trace['budget']) != Decimal(paper['budget']):
            warnings.append('预算不同')
    except (InvalidOperation, ValueError, TypeError):
        warnings.append('预算不可核对')
    same = _same_second(paper.get('_mask'), at) if at else None
    if side and same:
        if same.startswith(side):
            reasons.append('同秒方向一致')
        elif same.startswith(SIDES):
            reasons.append('同秒方向相反')
        elif same == '该秒缺采':
            reasons.append('V2 检查时纸上缺采')
        elif same != '无对应窗口证据':
            reasons.append('纸上同秒未见相同方向')
    if trace.get('book', {}).get('freshnessSource') == 'clob_rest_snapshot':
        reasons.append('V2 使用 REST 完整快照')
    if 'RISK_REJECTED' in slot['events']:
        reasons.append('V2 有明确风控拒绝事件')
    elif slot['phases'].get('risk'):
        reasons.append('V2 有风控阶段记录，非订单回执')
    if slot.get('thin'):
        reasons.append(f'V2 首次 1U 报价不足 {slot["thin"].bit_count()} 秒')
    if side in slot['probes'] and side in stages.get('firstProbe', {}):
        delta = slot['probes'][side][0] - stages['firstProbe'][side][0]
        reasons.append(f'首次 1U 时差（V2 − 纸上）{delta / 1000:+.3f} ms')
    if stages.get('firstDirection') and not stages.get('firstProbe'):
        reasons.append('纸上方向达标，未见首个 1U 机会')
    if stages.get('missing'):
        reasons.append(f'纸上窗口缺采 {stages["missing"]} 秒')
    if paper.get('reason'):
        reasons.append(paper['reason'])
    if slot.get('conflict'):
        warnings.append('策略、账户、配置或场次有冲突，不能逐单归因')
    facts = {
        k: stages[k]
        for k in (
            'samples',
            'expected',
            'missing',
            'firstDirection',
            'firstProbe',
            'firstEvidence',
            'directions',
            'directionBlocks',
            'probeBlocks',
            'staleAgeMs',
        )
        if k in stages
    }
    facts.update(_scalars(paper, ('status', 'budget', 'step', 'reason', 'firstUs', 'side', 'group')))
    attempts = paper.get('attempts', [])
    if attempts:
        facts['attempt'] = next((a for a in attempts if a.get('side') == side), attempts[0])
    if at and at // SECOND in paper.get('_ticks', {}):
        facts['sample'] = paper['_ticks'][at // SECOND]
    if slot.get('mode') == 'live' and orders and not slot.get('conflict') and not slot.get('anonymous'):
        relevant = [
            o
            for o in orders
            if o['side'] == side
            and not trace.get('secondsOnly')
            and o['live'].get('decisionUs') == at
            and at is not None
            and o.get('status') != 'ambiguous'
        ]
        if len(relevant) == 1:
            live = relevant[0]['live']
            recorded = relevant[0].get('paper') or {}
            if recorded:
                # The existing journal matcher can have a confirmed fill even
                # when the older diagnostics database contains no stage row.
                facts['ledger'] = recorded
            filled = ('filled', 'settled', 'partial_filled')
            paper_fill = recorded.get('status') in filled or paper.get('status') == 'filled'
            if live.get('status') in filled:
                if paper_fill:
                    reasons.append('双方均有成交记录，价格和金额见逐单对照')
                elif paper.get('status') in ('no_fill', 'rejected', 'idle', 'anomaly', 'blocked'):
                    reasons.append('V2 有成交，纸上该场未见成交')
                else:
                    warnings.append('V2 有成交，纸上结果证据不足')
            elif live.get('rejectOrigin') == 'local':
                reasons.append('该次实盘意图被本地拦截，未发送；不代表本场没有后续订单')
            elif paper_fill and live.get('status') in ('canceled', 'rejected'):
                reasons.append('纸上有成交，V2 订单取消或拒绝')
            elif live.get('status') in ('pending', 'unknown'):
                warnings.append('V2 订单结果未确认，不判作未成交')
        else:
            warnings.append('同场订单方向、时刻不符或不唯一，不自动归属')
    else:
        relevant = []
    return dict(
        startUs=slot['startUs'],
        strategyId=strategy,
        sizing=sizing,
        instanceId=instance,
        mode=slot['mode'],
        trace=trace,
        sameSecond=same,
        paper=facts,
        reasons=reasons,
        warnings=warnings,
        phases={k: v.bit_count() for k, v in slot['phases'].items()},
        bookStates={k: v.bit_count() for k, v in slot['books'].items()},
        observationSeconds=samples.bit_count(),
        observationHoles=unobserved,
        firstDirection=slot['first'],
        firstProbe=slot['probes'],
        events=slot['events'],
        marketEvents=slot.get('marketEvents', {}),
        order=relevant[0]['live'] if len(relevant) == 1 else None,
    )
