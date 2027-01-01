"""Pure, bounded projection of optional V2 audit fields. No SDK or live imports."""
from decimal import Decimal
import math
import re

from ..entry_motion import motion

LOCAL = {'SIGN_GATE_REJECTED': 'pre_sign', 'PREPARE_REJECTED': 'prepare', 'SEND_GATE_REJECTED': 'pre_send'}
VENUE = {'fok_not_filled': '平台明确拒绝：FOK 未整单成交',
         'market_buy_minimum': '平台拒绝：费前买入本金低于最低金额',
         'post_only_mode': '平台暂时只允许挂单和撤单', 'market_not_ready': '平台市场未就绪',
         'invalid_nonce': '平台拒绝：序号无效', 'invalid_expiration': '平台拒绝：过期时间无效',
         'post_only_would_cross': '平台拒绝：仅挂单将立即成交', 'fak_not_filled': '平台拒绝：FAK 未成交'}
ADDED_RISK = ('存在未决订单，先对账', '账户存在未纳入V2的外部订单', '官方结算查询失败')
RISK_REASONS = (*ADDED_RISK, '可用余额尚未核对或已过期', '自动分档等待重新核对', '超过实例可分配资金', '全局分配资金投影',
                '单笔预算投影', '总风险敞口投影', 'UTC当日净亏损投影', '已实现高点回撤投影')
MAX_REASONS = 32  # v0.3.4 can project 22 distinct labels from up to 16 checks.
REASONS = ('盘口超过2秒', '盘口陈旧', '盘口缺失', '限价内完整预算深度不足', '盘口余量不足', '深度不足',
           '最新卖一为空或超出策略允许价格区间', '卖一超出上限', '卖一低于下限', '信号过期或已换场',
           '签名前后费用、tick或最小订单份额改变', '预热市场参数冲突', '公开参数重查失败',
           '实盘授权已撤销或策略已切换', '应用时间基准已重新校准', '盘口订阅已更换', '公共连接已重建',
           '执行规则或盘口占比配置已改变', '本金/含费口径已改变', '校时挂起', '风控拒绝', '等待新鲜盘口',
           'UP缺少有效的新推送或完整盘口核验', 'DOWN缺少有效的新推送或完整盘口核验', '缺少新鲜真实费率',
           '校时未就绪、已过期或不确定度过大', '应用时间基准已更新', '两路公开校时请求同时超时',
           '等待CLOB实时最小订单份额', '原策略限价低于最小tick', 'FOK取整后金额/份额无法保持价格保护',
           'SDK实际签名金额/份额与本地FOK精度预检不一致', '手续费预留不足以保留签名本金',
           '已核对可用资金或授权额度不足', 'FOK编码份额低于CLOB最小份额', *RISK_REASONS)
GROUPS = ('强顺势', '弱顺势', '横盘', '弱逆势', '强逆势', '短期反转', '缺测')
MOVES = ('缺测', '区间外', '低位上穿', '高位回落', '横盘', '小幅上涨', '小幅回落', '中幅上涨', '中幅回落', '大幅上涨', '大幅回落')
ORDER_TYPES = ('FOK', 'FAK', 'GTC', 'GTD', 'IOC')
DEPTH = '''cap bestAsk bestAskShares availableShares requiredShares quantity beforeShares availableBudget
requiredBudget eligibleLevels effectiveUsagePct sendAgeUs responseAgeUs rawAgeUs receiptAgeUs'''.split()
DURATIONS = '''recognitionToQueueUs queueUs signReviewUs signLoadUs finalLoadUs metadataRefreshUs
recognitionToBlockUs prepareUs finalReviewUs recognitionToSendUs httpResponseUs recognitionToResponseUs'''.split()
SOURCES = ('market_stream', 'clob_rest_snapshot')


def obj(value):
    return value if isinstance(value, dict) else {}


def reasons(values):
    # Never echo exception strings, raw venue messages, paths or account data.
    matches = []
    for value in values:
        if isinstance(value, str):
            value = value[:1024]
            if 'FOK编码份额' in value and '小于CLOB最小' in value:
                matches.append('FOK编码份额低于CLOB最小份额')
            elif label := next((label for label in REASONS if label in value), None):
                matches.append(label)
    return list(dict.fromkeys(matches))[:MAX_REASONS]


def event_reasons(details):
    items = details.get('reasons')
    return reasons([details.get('reason'), details.get('message'),
                    *(items[:MAX_REASONS] if isinstance(items, list) else [])])


def _numeric(v):
    return type(v) in (float, int) and abs(v) < 2**53 and math.isfinite(v)


def _numbers(data, keys):
    return {k: v for k in keys if (v := data.get(k)) is not None and
            (_numeric(v) or (not k.endswith('Us') and isinstance(v, str) and
                             re.fullmatch(r'-?(?:[0-9]{1,14}(?:\.[0-9]{1,32})?|\.[0-9]{1,32})', v)))}


def _depth(raw):
    out = _numbers(raw, DEPTH)
    for key, allowed in [('source', SOURCES), ('depthReview', ('entry', 'final', 'both')),
                         ('status', ('updated', 'unavailable', 'no_update')),
                         ('reason', ('market_changed', 'subscription_changed', 'missing', 'stale', 'older', 'unchanged'))]:
        if raw.get(key) in allowed:
            out[key] = raw[key]
    for key in ('advisoryOnly', 'allowed', 'depthHeadroomEnabled'):
        if type(raw.get(key)) is bool:
            out[key] = raw[key]
    return out


def _snapshot(raw, side):
    book = obj(obj(raw.get('books')).get(side))
    if not book:
        return {}
    result = _numbers(raw, ('atUs',))
    result.update(_numbers(book, ('sourceUs', 'receivedUs', 'rawSourceUs', 'rawReceivedUs',
                                  'clockUncertaintyUs', 'capturedAskLevels', 'totalAskLevels')))
    if book.get('freshnessSource') in SOURCES:
        result['freshnessSource'] = book['freshnessSource']
    asks = book.get('asks')
    if isinstance(asks, list) and asks and isinstance(asks[0], list) and len(asks[0]) >= 2:
        result.update(_numbers(dict(bestAsk=asks[0][0], bestAskShares=asks[0][1]), ('bestAsk', 'bestAskShares')))
    result.update(_numbers(obj(raw.get('timeSync')), ('localAheadMs',)))
    return result


def entry_motion(raw, side, decision_us):
    if (type(raw.get('version')) is not int or raw['version'] != 1 or side not in ('UP', 'DOWN') or
            raw.get('side') != side or type(raw.get('atUs')) is not int or raw['atUs'] != decision_us or
            not 0 < raw['atUs'] < 2**53 or not isinstance(raw.get('windows'), dict)):
        return {}
    out = dict(version=1, side=side, atUs=decision_us, windows={})
    group = raw.get('group')
    if group not in GROUPS:
        return {}
    out['group'] = group
    for k in ('bestAsk', 'depth', 'spot', 'cap'):
        out[k] = raw[k] if _numeric(raw.get(k)) else None
    for seconds in ('1', '3', '5', '10'):
        window = obj(raw['windows'].get(seconds))
        if not window:
            continue
        values = {k: window[k] if _numeric(window.get(k)) else None for k in ('btcDelta', 'askDelta', 'depthDelta', 'signedBps', 'elapsedMs')}
        # Same contract ask buckets as paper; no BTC-direction inference or missing-as-zero.
        if out['bestAsk'] is not None and values['askDelta'] is not None:
            p, d = Decimal(str(out['bestAsk'])), Decimal(str(values['askDelta']))
            if 0 < p < 1 and 0 < p-d < 1:
                values['askGroup'] = motion(round(p*10000), round((p-d)*10000))
        out['windows'][seconds] = values
    return out


def safe_details(data, side, decision_us):
    """Also re-project at the file boundary, including every nested object."""
    result = _numbers(data, ('transportCallStartedUs', 'transportReturnedUs', 'dueUs', 'cap'))
    for key, accepted in [('rejectStage', tuple(LOCAL)), ('rejectionCode', tuple(VENUE)),
                          ('orderType', ORDER_TYPES), ('metadataReview', ('failed', 'blocked', 'unverified',
                           'rechecking', 'conflict', 'verified')), ('amountMode', ('principal', 'total'))]:
        if data.get(key) in accepted:
            result[key] = data[key]
    if data.get('typeConflict') is True:
        result['typeConflict'] = True
    if data.get('rejectionReason') in (*REASONS, *VENUE.values()):
        result['rejectionReason'] = data['rejectionReason']
    for key in ('localDepth', 'sendLiquidity', 'rejectionDepth'):
        raw = obj(data.get(key))
        if raw:
            depth = _depth(raw)
            for k in ('send', 'response'):
                if obj(raw.get(k)):
                    depth[k] = _depth(raw[k])
            if depth:
                result[key] = depth
    for key in ('decisionBook', 'submissionBook'):
        book = obj(data.get(key))
        if book:
            bounded = _numbers(book, ('atUs', 'bestAsk', 'bestAskShares', 'sourceUs', 'receivedUs', 'rawSourceUs',
                                      'rawReceivedUs', 'clockUncertaintyUs', 'capturedAskLevels', 'totalAskLevels', 'localAheadMs'))
            if book.get('freshnessSource') in SOURCES:
                bounded['freshnessSource'] = book['freshnessSource']
            result[key] = bounded
    timings = _numbers(obj(data.get('executionTiming')), DURATIONS)
    if timings:
        result['executionTiming'] = {k: v for k, v in timings.items() if type(v) is int and 0 <= v < 86400000000}
    motion_data = entry_motion(obj(data.get('entryMotion')), side, decision_us)
    if motion_data:
        result['entryMotion'] = motion_data
    return result


def project(order):
    evidence = obj(order.get('comparisonEvidence'))
    side = order.get('side')
    rules = obj(obj(order.get('execution')).get('rules'))
    types = {v.strip().upper() for v in (rules.get('orderType'), obj(order.get('prepared')).get('orderType'),
             order.get('orderType'), evidence.get('orderType'), obj(order.get('sendLiquidity')).get('orderType'))
             if isinstance(v, str) and v.strip().upper() in ORDER_TYPES}
    if not types:
        types.update(v.upper() for v in (order.get('executionProfile'), evidence.get('executionProfile'))
                     if isinstance(v, str) and v.upper() in ORDER_TYPES)
    code = order.get('rejectionCode')
    result = dict(rejectStage=order.get('rejectStage'), rejectionCode=code, typeConflict=len(types) > 1,
                  orderType=next(iter(types)) if len(types) == 1 else None,
                  rejectionReason=VENUE[code] if code in tuple(VENUE) else next(iter(reasons([order.get('reason')])), None),
                  executionTiming=obj(order.get('executionTiming')).get('durations'),
                  metadataReview=obj(order.get('metadataReview')).get('result'),
                  localDepth=order.get('localDepth'), sendLiquidity=order.get('sendLiquidity'),
                  rejectionDepth=order.get('rejectionDepth'))
    market, recorded = obj(order.get('market')), obj(evidence.get('market'))
    if (side in ('UP', 'DOWN') and evidence.get('side', side) == side
            and all(not market.get(k) or not recorded.get(k) or market[k] == recorded[k]
                    for k in ('slug', 'conditionId', 'startUs', 'endUs'))
            and (not order.get('decisionUs') or evidence.get('decisionUs') == order['decisionUs']) and evidence.get('mode', 'live') == 'live'
            and evidence.get('instanceId', order.get('instanceId')) == order.get('instanceId')
            and (not order.get('decisionId') or evidence.get('decisionId', order['decisionId']) == order['decisionId'])):
        for k in ('transportCallStartedUs', 'transportReturnedUs', 'dueUs', 'cap', 'amountMode', 'entryMotion'):
            result[k] = evidence.get(k)
        for key in ('decision', 'submission'):
            raw = obj(evidence.get(key+'Snapshot'))
            instant = evidence.get('decisionUs' if key == 'decision' else 'submittedUs')
            if not instant or raw.get('atUs', instant) == instant:
                result[key+'Book'] = _snapshot(raw, side)
    return safe_details(result, side, evidence.get('decisionUs'))
