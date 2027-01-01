"""ClientComparison v1: project untrusted, user-selected JSON before persistence."""
from collections import defaultdict
import json
import re

from .follow import context, follow, reason_evidence as _reason_evidence
from .diagnostic_export import _fields
from .matcher import live_records
from .order_evidence import LOCAL, event_reasons, project
from .replay import ROUND, SECOND, SIDES, decision
from .sources import EVENT_KINDS, KINDS, _entity
from .trace_evidence import merge_trace

MAX_FILE = 16 * 1024**2
IDENTITY = '匿名实例、订单或策略身份冲突，未保存此包'
BOUNDS = ('LIVE_ENABLED', 'LIVE_PAUSED', 'INSTANCE_STOPPED', 'STRATEGY_ACTIVATED', 'PROCESS_STARTED')


def encoded(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('JSON 含重复字段，不能确定身份或金额')
        result[key] = value
    return result


def _invalid(_):
    raise ValueError('对照包包含非有限数值')


def decode(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_FILE:
        raise ValueError('对照包必须为不超过 16 MiB 的 UTF-8 JSON 文件')
    try:
        data = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique, parse_constant=_invalid)
    except (ValueError, RecursionError, UnicodeError) as exc:
        raise ValueError('对照包无法解析，请使用原始 UTF-8 JSON，不能含重复字段') from exc
    try:
        return normalize(data)
    except (AttributeError, TypeError, KeyError, IndexError, RecursionError, OverflowError, ArithmeticError) as exc:
        raise ValueError('对照包记录结构不符合约定，未保存') from exc


def _text(value, pattern, error=IDENTITY):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(error)
    return value


def anonymous(value):
    return _text(value, '[a-f0-9]{32}')


def _hash(value):
    return _text(value, '[a-f0-9]{64}')


def _us(value):
    if type(value) is not int or not 0 < value < 2**53:
        raise ValueError('对照包时间戳无效')
    return value


def _same(value, expected):
    if value is not None and value != expected:
        raise ValueError(IDENTITY)


def _money(value):
    if value is None:
        return None
    if type(value) not in (str, int, float) or not re.fullmatch(r'-?(?:\d{1,16}(?:\.\d{1,32})?|\.\d{1,32})', str(value), re.ASCII):
        raise ValueError('金额或数量格式无效')
    return value


def _market(raw):
    start = _us(raw['startUs'])
    slug = raw.get('slug') or raw.get('marketId')
    if start % ROUND or raw.get('endUs') != start+ROUND or slug != f'btc-updown-5m-{start//SECOND}':
        raise ValueError('市场标识与五分钟场次不符')
    return dict(marketId=slug, slug=slug, startUs=start, endUs=start+ROUND)


def _profiles(data):
    profiles = {}
    for iid, inst in data['instances'].items():
        anonymous(iid)
        _same(inst.get('id'), iid)
        key = _hash(inst['contentHash'])
        bundle = _entity('bundles', data['bundles'][key])
        _same(bundle.get('contentHash'), key)
        strategy = _text(bundle['strategy']['id'], r'[A-Za-z0-9_\-]{1,80}')
        bundle['strategy']['name'] = strategy  # Never persist arbitrary names or notes.
        sizing = _text(bundle['sizing']['mode'], r'[A-Za-z0-9_\-]{1,32}')
        _same(inst.get('strategyId'), strategy)
        _same(inst.get('sizing'), sizing)
        origin = bundle['provenance']
        _text(origin['source'], r'[A-Za-z0-9_\-]{1,80}')
        _text(origin['accountId'], r'[A-Za-z0-9:_\-]{1,192}')
        if not origin['accountId'].endswith(f':{strategy}:{sizing}'):
            if origin['accountId'] != 'unknown' and origin['source'] == 'inventory':
                raise ValueError(IDENTITY)
            origin['accountId'] = 'unknown'
        for val in (origin.get('registryFingerprint'), bundle.get('definitionHash'),
                    bundle['runtime'].get('sourceHash')):
            if val and val != 'unknown':
                _hash(val)
        if inst.get('configHash') is not None:
            _hash(inst['configHash'])
        amount = inst.get('amountMode')
        if amount not in (None, 'principal', 'total', 'fee_inclusive', 'budget'):
            raise ValueError('不支持的金额口径')
        profiles[iid] = dict(bundle=bundle, instance=dict(id=iid, contentHash=key,
            createdUs=_us(inst['createdUs']), configHash=inst.get('configHash'),
            baseAmount=_money(inst.get('baseAmount')), amountMode=amount))
    return profiles


def _identity(raw, profiles, iid):
    profile = profiles.get(anonymous(iid))
    if not profile:
        raise ValueError(IDENTITY)
    bundle = profile['bundle']
    if raw.get('configHash') is not None:
        _hash(raw['configHash'])
    for k, expected in dict(instanceId=iid, strategyId=bundle['strategy']['id'], sizing=bundle['sizing']['mode'],
            contentHash=profile['instance']['contentHash'], source=bundle['provenance']['source'],
            registryFingerprint=bundle['provenance'].get('registryFingerprint'),
            definitionHash=bundle.get('definitionHash'), sourceHash=bundle['runtime'].get('sourceHash')).items():
        _same(raw.get(k), expected)


def _orders(data, profiles, start, end):
    result = {}
    for key, raw in data['orders'].items():
        anonymous(key)
        _same(raw.get('id'), key)
        iid = raw['instanceId']
        _identity(raw, profiles, iid)
        evidence = raw.get('comparisonEvidence') or {}
        _identity(evidence, profiles, iid)
        ctx = raw.get('comparisonContext') or evidence.get('comparisonContext')
        if isinstance(ctx,dict):
            if isinstance(ctx.get('strategyBundle'),dict):
                _identity(ctx['strategyBundle'],profiles,iid)
            if isinstance(ctx.get('runtime'),dict):
                runtime = ctx['runtime']
                _same(runtime.get('mode'),'live')
                _same(runtime.get('sizing'),profiles[iid]['bundle']['sizing']['mode'])
                if evidence.get('step') is not None:
                    _same(runtime.get('step'),evidence['step'])
        side = raw['side']
        if side not in SIDES or evidence.get('mode', 'live') != 'live':
            raise ValueError('订单方向或模式无效')
        _same(evidence.get('side'), side)
        if raw.get('mode', 'live') != 'live':
            raise ValueError('不可将观察模式归为实盘订单')
        market = _market(raw.get('market') or evidence.get('market'))
        if evidence.get('market'):
            _same(_market(evidence['market']), market)
        # Validate before _entity's bounded projection can drop an invalid long value.
        _money(raw.get('budget'))
        _money(evidence.get('budget'))
        _money(evidence.get('initialCapital'))
        obj = _entity('orders', raw)
        obj.pop('remoteId', None)
        obj.pop('tokenId', None)
        obj.update(market=market, id=key)
        _text(obj['status'], r'[A-Z_]{1,40}')
        ev = obj['comparisonEvidence']
        at = ev.get('decisionUs') or raw.get('decisionUs')
        if at is not None:
            ev['decisionUs'] = _us(at)
            _same(raw.get('decisionUs'), at)
        # A legacy row can be placed in its market without inventing a decision instant.
        if at is not None and at < profiles[iid]['instance']['createdUs']:
            raise ValueError(IDENTITY)
        if (at is None and not start <= market['startUs'] < end) or (at is not None and not (
                start <= at < end and market['startUs'] <= at < market['endUs'])):
            raise ValueError('订单不在本包或本场决策区间')
        for part in (obj, ev):
            for k, v in part.items():
                if v is not None and k.endswith('Us'):
                    _us(v)  # receipts and settlement may occur after the export window
            if part.get('decisionId') is not None:
                anonymous(part['decisionId'])
        if obj.get('decisionId'):
            _same(ev.get('decisionId'), obj['decisionId'])
        if ev.get('step') is not None and (type(ev['step']) is not int or not 0 <= ev['step'] <= 999):
            raise ValueError('档位无效')
        for part in (obj,ev):
            if 'comparisonContext' in part:
                part['comparisonContext'] = context(part['comparisonContext'], market['startUs'], at, start)
        result[key] = dict(order=obj, fills={}, positions={})
    for kind in ('fills', 'positions'):
        for key, raw in data[kind].items():
            anonymous(key)
            _same(raw.get('id'), key)
            ref = anonymous(raw.get('orderId') or (key if kind == 'positions' else None))
            item = result[ref]
            _same(raw.get('instanceId'), item['order']['instanceId'])
            child = _entity(kind, raw)
            child.update(id=key, orderId=ref)
            _text(child['status'], r'[A-Z_]{1,40}')
            for field in ('quantity', 'price', 'principal', 'fee', 'cost', 'pnl'):
                _money(raw.get(field))
            item[kind][key] = child
    return result


def _event(kind, details, lower=None):
    clean = {}
    for key in ('instanceId', 'decisionId', 'orderId'):
        if details.get(key):
            clean[key] = anonymous(details[key])
    if details.get('side') in SIDES:
        clean['side'] = details['side']
    if details.get('mode') in ('live', 'observe'):
        clean['mode'] = details['mode']
    if kind == 'ATTEMPT':
        account = details.get('account') or {}
        original = account.get('pending') or {}
        pending = _fields({k: original.get(k) for k in ('side', 'decisionUs', 'budget')})
        if original.get('market'):
            pending['market'] = _market(original['market'])
            if ctx := context(original.get('comparisonContext'),pending['market']['startUs'],pending.get('decisionUs'),lower):
                pending['comparisonContext'] = ctx
        decision_id = original.get('decisionId') or (original.get('comparisonEvidence') or {}).get('decisionId')
        if decision_id:
            pending['decisionId'] = anonymous(decision_id)
        clean['account'] = dict(pending=pending, **_fields({'step':account.get('step')}))
    if kind in LOCAL:
        clean['audit'] = project(dict(details, rejectStage=kind))
    if kind in LOCAL or kind == 'RISK_REJECTED':
        if details.get('market'):
            clean['market'] = _market(details['market'])
        for k in ('stage','blockingStage','phase','rejectionStage','rejectStage'):
            if details.get(k) in (*LOCAL, 'pre_sign','pre_send','prepare','preflight'):
                clean[k] = details[k]
        clean['reasons'] = event_reasons(details)
        if isinstance(details.get('reasonEvidence'), dict):
            clean['reasonEvidence'] = _reason_evidence(details['reasonEvidence'])
        if details.get('riskStatus') in ('blocked', 'allowed', 'unknown'):
            clean['riskStatus'] = details['riskStatus']
    return clean


def _comparison_policy(raw):
    value = raw.get('comparisonPolicy')
    if value is None:
        return dict(version=1, allowDifferentRuntimeConfig=False)
    if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] not in (1, 2):
        raise ValueError('对照策略版本无效')
    allowed = value.get('allowDifferentRuntimeConfig', False)
    if type(allowed) is not bool:
        raise ValueError('对照策略运行配置标记无效')
    return dict(version=value['version'], allowDifferentRuntimeConfig=allowed)


def normalize(data):
    if (not isinstance(data, dict) or data.get('application') != 'arbitrage-live-v2' or
            data.get('reportType') != 'clientComparison' or type(data.get('schemaVersion')) is not int or
            data['schemaVersion'] != 1):
        raise ValueError('需要 V2 客户脱敏对照包 clientComparison v1；旧 entryHistory 请使用临时回放')
    version = _text(data['version'], r'\d{1,4}\.\d{1,4}\.\d{1,5}', '导出程序版本格式无效')
    comparison_policy = _comparison_policy(data)
    device = anonymous(data['deviceId'])
    start, end, exported = (_us(data[k]) for k in ('startUs','endUs','exportedAtUs'))
    if not 0 < end-start <= 86400*SECOND or exported < start:
        raise ValueError('单包覆盖区间必须大于零且不超过24小时')
    end = min(end, exported+1)
    if (not all(isinstance(data[k], dict) for k in KINDS) or not 1 <= len(data['instances']) <= 256 or
            sum(len(data[k]) for k in KINDS) > 20000 or
            any(not isinstance(data[k], list) or len(data[k]) > 50000 for k in ('events','observations'))):
        raise ValueError('对照包无实例或记录数量超限')
    profiles = _profiles(data)
    orders = _orders(data, profiles, start, end)
    switches, events, traces, seen = [], [], {}, set()
    omitted = 0

    def add(parent, at, observation):
        nonlocal omitted
        raw = parent.get('decisionTrace') or {}
        if not raw or raw.get('schemaVersion') != 1 or not start <= at < end:
            omitted += 1
            return
        iid = parent.get('instanceId') or raw.get('instanceId')
        _identity(parent, profiles, iid)
        _identity(raw, profiles, iid)
        for field in ('side', 'mode'):
            if raw.get(field) is not None:
                _same(parent.get(field), raw[field])
        if raw.get('atUs') != at:
            raise ValueError('决策轨迹时刻冲突')
        if at < profiles[iid]['instance']['createdUs']:
            raise ValueError(IDENTITY)
        checked = decision(raw, at//ROUND*ROUND)
        levels = (raw.get('book') or {}).get('levels')
        if isinstance(levels,list):
            checked['book']['levels'] = levels[:32]
        trace = _fields(checked)
        if 'follow' in trace:
            trace['follow'] = follow(trace['follow'], at//ROUND*ROUND, at, start)
            if not trace['follow']:
                del trace['follow']
        # The diagnostic exporter normally accepts live/paper only. Keep the
        # validated observe mode for replay, never as live order evidence.
        trace['mode'] = checked['mode']
        if raw.get('configHash'):
            trace['configHash'] = raw['configHash']
        key = (iid, at, trace['mode'], trace['stage'], trace.get('side',''))
        if key in traces:
            entry = traces[key]
            entry['trace'] = merge_trace(entry['trace'], trace)
            entry['observation'] |= observation
        else:
            traces[key] = dict(iid=iid, trace=trace, observation=observation)

    for item in data['events']:
        at, seq, kind, details = _us(item['atUs']), item['seq'], item['type'], item['details']
        if type(seq) is not int or not 0 <= seq < 2**53 or seq in seen or not isinstance(details, dict):
            raise ValueError('事件序号重复或结构无效')
        seen.add(seq)
        iid = details.get('instanceId')
        if kind == 'ENTRY_CHECK':
            add(details, at, False)
        elif kind in EVENT_KINDS and (at >= start or kind in BOUNDS) and at < end:
            if iid and (iid in profiles or kind not in BOUNDS):
                _identity(details, profiles, iid)
            event = dict(atUs=at, seq=seq, type=kind, details=_event(kind, details, start))
            if kind in BOUNDS:
                switches.append(event)
            elif iid:
                events.append(event)
        else:
            omitted += 1
    for item in data['observations']:
        add(item, _us(item['atUs']), True)
    snapshot = dict(bundles={v['instance']['contentHash']:v['bundle'] for v in profiles.values()},
                    instances={k:v['instance'] for k,v in profiles.items()}, orders={}, fills={}, positions={},
                    events=sorted(switches,key=lambda e:e['seq']))
    intervals = defaultdict(list)
    for inst in live_records(snapshot)[1]:
        for window in inst['activeIntervals']:
            a = max(start, window['fromUs'], inst['createdUs'])
            b = min(end, window['toUs'] or end)
            if a < b:
                intervals[inst['instanceId']].append([a,b])
    return dict(device=device, version=version, start=start, end=end, exported=exported,
                comparisonPolicy=comparison_policy, profiles=profiles, orders=orders, events=events,
                traces=list(traces.values()), intervals=dict(intervals), omitted=omitted)
