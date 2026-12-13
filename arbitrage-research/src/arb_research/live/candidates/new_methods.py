"""Causal, standard-library signal runtime for the frozen 63 new candidates.

This module chooses a side and supplies evidence. The host owns account state,
budget-sized depth checks, execution delay, settlement and durable journals.
"""
import math

from .new_methods_features import (MINUTE, ROUND, SECOND, SIDES, NewMethodFeatures,
                                   books_at, market_id, spot_at)
from .new_methods_registry import MODELS, REGISTRY

STRICT_CAP = '.499999999999999999'
REASONS = {
    'signal': '信号条件满足',
    'outside_decision_window': '未到决策时间或剩余不超过60秒',
    'checkpoint_requires_exact_timestamp': '仅在本场固定检查点判断，不补找更晚机会',
    'incomplete_causal_sequence': '所需连续五分钟K线未齐、平盘或未及时收到',
    'sequence_not_alternating': '近几局未形成规定的逐局交替方向',
    'missing_current_spot_anchor_sigma': '现货、本场开盘价或60分钟波动率尚未齐备',
    'market_closed': '市场已结束',
    'model_not_available_at_checkpoint': '该概率模型在检查点时尚未可用',
    'missing_current_both_books': '检查点的双侧盘口缺失、陈旧或时间超前',
    'probability_edge_or_price': '低于0.50的报价未满足含费用后至少0.05的概率优势',
    'missing_or_nonadvancing_prior_spot': '回看现货样本缺失，或来源及接收时间未真实推进',
    'missing_prior_or_current_both_books': '回看或当前的双侧盘口缺失、陈旧或时间超前',
    'signal_or_rule_rejected': '现货变动幅度、盘口响应或市场状态未满足本规则',
    'missing_prior_or_current_books': '回看或当前盘口缺失、陈旧或时间超前',
    'incomplete_three_cent_band': '可见卖盘未完整覆盖卖一上方0.03的区间',
    'book_source_time_regression': '当前盘口的来源或接收时间早于回看盘口',
    'common': '数据齐备，报价或成交流强度未满足本规则',
    'unsupported_new_method_family': '未知的新方法策略类别',
}


def reason_text(code):
    return REASONS.get(code, code or '等待检查点数据')


def entry_rows(spec):
    """Plain label/text pairs, compatible with the existing rule detail UI."""
    family, rule = spec['family'], spec['rule']
    rows = [('标的与结算', 'Polymarket BTC五分钟市场；按Polymarket官方涨跌结果结算。')]
    if family == 'T092':
        k = spec['lookback']
        descriptions = {
            'last_reverse': '买最近一局已收盘K线的反方向。',
            'alternating_follow': '要求这些K线逐局交替涨跌，买最近一局的同方向。',
            'alternating_reverse': '要求这些K线逐局交替涨跌，买最近一局的反方向。',
            'majority_follow': '买这些K线中出现次数较多的方向。',
        }
        rows.extend([
            ('触发与方向', f'紧邻本场之前连续{k}根Binance Spot五分钟K线须齐全且非平盘；'+descriptions[rule]),
            ('信号冻结', '开场1秒时冻结方向；所需K线须在此时已实际收到。账户占用时不排队保存信号。'),
            ('机会选择', '冻结方向后，逐整秒等待本账户当前完整注额可成交的首个机会；剩余不超过60秒停止。延迟执行失败后本场不补单。'),
        ])
    else:
        remaining = spec['checkpoint']-1
        rows.append(('固定决策时间', f'实际剩余{remaining}秒时只判断一次；缺数据、账户占用或深度不足均不改到更晚时间入场。'))
        if family in ('T093', 'T094'):
            rows.append(('共同现货输入', 'P为新鲜Binance Spot价，O为本场精确分钟起点的Binance开盘价，T为剩余秒数。'
                         'σ为60个连续一分钟收盘对数收益的均方根；至少61根已收盘分钟K线，且已实际收到。'))
        if family == 'T093':
            model = spec['model']
            feature = '10000×ln(P/O)÷√(T/60)' if rule == 'P0' else 'ln(P/O)÷[σ×√(T/60)]，限于−8至8'
            rows.extend([
                ('概率公式', f'X={feature}；p(UP)=1÷[1+exp(−({model["intercept"]:.10g}+'
                 f'{model["slope"]:.10g}×X÷{model["scale"]:.10g}))]，p(DOWN)=1−p(UP)。'),
                ('方向与价格优势', '从双侧有效盘口中选择概率优势最大的一侧；卖一须低于0.50，'
                 '概率−价格−0.07×价格×(1−价格)≥0.05。每一档成交价还须满足该概率优势上限。'),
                ('模型版本', '使用冻结的T093训练模型，训练截止2026-09-02 00:00 UTC；运行时不重新拟合。P0同样要求σ等共同输入齐备。'),
            ])
        elif family == 'T094':
            w = spec['window']
            descriptions = {
                'follow': '买现货最近变动的同方向。',
                'reverse': '买现货最近变动的反方向。',
                'lag_follow': '预测盘口同方向归一化卖一变动≤0.005时，买现货变动同方向。',
                'state_switch': '标准化开盘距离绝对值<1时反向买；距离与现货变动同向时跟随；两者冲突时不买。',
            }
            rows.extend([
                ('现货变动', f'比较当前与{w}秒前的现货价，|10000×ln(P当前/P过去)|≥0.5基点；两样本来源时间与接收时间都须真实推进。'),
                ('方向规则', descriptions[rule]),
                ('盘口响应与状态', '盘口上涨代理=UP卖一÷(UP卖一+DOWN卖一)；状态距离=ln(P/O)÷[σ×√(T/60)]，限于−8至8。过去及当前双侧盘口都须有效。'),
            ])
        elif family == 'T095':
            w = spec['window']
            descriptions = {
                'quote_all': '按归一化卖一变动方向买；不要求成交事件覆盖。',
                'quote_common': '按归一化卖一变动方向买，同时要求窗口内存在有效成交事件。',
                'flow_follow': '买有效成交流的优势方向。',
                'flow_reverse': '买有效成交流优势方向的反方向。',
                'quote_flow': '报价方向与成交流优势方向一致时买该方向。',
                'flow_thin': '成交流优势方向与卖盘较薄方向一致时买该方向。',
                'quote_flow_thin': '报价、成交流与较薄卖盘三者同向时买该方向。',
                'flow_depletion': '买成交流优势方向，同时该方向同一价格区间的可见卖盘净减少至少25%。',
            }
            rows.extend([
                ('回看窗口与方向', f'比较当前与{w}秒前双侧盘口；'+descriptions[rule]),
                ('报价阈值', 'UP卖一÷(UP卖一+DOWN卖一)的变动绝对值≥0.005才构成报价方向。'),
                ('成交流阈值', 'U=UP的BUY量+DOWN的SELL量，D=DOWN的BUY量+UP的SELL量；'
                 '总量≥10份且|(U−D)/(U+D)|≥0.60才构成成交流方向。以平台报告BUY/SELL为代理，不另推定maker/taker。'),
                ('卖盘阈值', '双侧卖一上方0.03区间须有完整可见覆盖；UP区间量Au、DOWN区间量Ad，'
                 '(Ad−Au)/(Au+Ad)绝对值≥0.25才构成较薄方向。净变薄比较同一旧区间，不推断撤单原因。'),
                ('成交覆盖', '除“报价方向”规则外均须有有效成交事件；事件按ID去重。来源、接收时间均须落在回看窗口内，且接收延迟不超过2秒。'),
            ])
    rows.extend([
        ('盘口与成交', '决策和延迟执行均按本账户完整注额吃卖盘计算，所有成交档位严格低于0.50；'
         '盘口来源与接收时间都不得超前，且均不超过2秒。深度不足不虚构成交。'),
        ('执行观察', '分别记录300毫秒及1秒延迟两个独立观察账户；逐档计入0.07×价格×(1−价格)每份费用，份额步长0.01。'),
        ('下注与停止', '固定1U与11档倍投分别记账；倍投依次1、2、4…1024U，赢一次归1U，11亏后归档。'
         '数据断档会中止未完成轮并记录其损益，随后归1U。'),
    ])
    return rows


def checkpoint_us(spec, market):
    if spec['family'] == 'T092':
        return int(market['startUs'])+SECOND
    return int(market['endUs'])-int(spec['checkpoint'])*SECOND+SECOND


def _opposite(side):
    return 'DOWN' if side == 'UP' else 'UP'


def _sequence(spec, market, data):
    ready = checkpoint_us(spec, market)
    five = {r['openUs']: r for r in data.get('five', ())}
    sides, evidence = [], []
    for offset in range(spec['lookback'], 0, -1):
        start = int(market['startUs'])-offset*ROUND
        row = five.get(start)
        if (row is None or row['endUs'] != start+ROUND or row['availableUs'] > ready or
                row['open'] == row['close']):
            return None, 'incomplete_causal_sequence', None
        sides.append('UP' if row['close'] > row['open'] else 'DOWN')
        evidence.append(dict(row))
    flips = sum(a != b for a, b in zip(sides, sides[1:]))
    rule = spec['rule']
    point = dict(pattern=''.join('U' if s == 'UP' else 'D' for s in sides),
                 flipCount=flips, upCount=sides.count('UP'), bars=evidence)
    if rule.startswith('alternating') and flips != spec['lookback']-1:
        return None, 'sequence_not_alternating', point
    side = ('UP' if sides.count('UP') > spec['lookback']/2 else 'DOWN') if rule.startswith('majority') else sides[-1]
    return (_opposite(side) if rule.endswith('_reverse') else side), 'signal', point


def _distance_point(market, data, at):
    cross = spot_at(data, at)
    anchor = next((r for r in data.get('minutes', ())
                   if r['openUs'] == int(market['startUs']) and r['availableUs'] <= at), None)
    indicators = [r for r in data.get('sigma', ()) if r['barEndUs'] <= at-SECOND and r['availableUs'] <= at]
    indicator = max(indicators, key=lambda x: x['barEndUs'], default=None)
    if indicator is not None and not 0 <= at-indicator['barEndUs'] < MINUTE:
        indicator = None
    if cross is None or anchor is None or indicator is None or not indicator['sigma60']:
        return None, 'missing_current_spot_anchor_sigma'
    remaining = (int(market['endUs'])-at)/SECOND
    if remaining <= 0:
        return None, 'market_closed'
    distance = math.log(cross['price']/anchor['open'])
    root_time = math.sqrt(remaining/60)
    sigma = indicator['sigma60']
    return dict(atUs=at, remaining=remaining, spot=cross['price'], anchor=anchor['open'],
                spotReceivedUs=cross['receivedUs'], spotSourceUs=cross['sourceUs'],
                anchorEndUs=anchor['endUs'], anchorReceivedUs=anchor['receivedUs'],
                anchorAvailableUs=anchor['availableUs'], distanceBps=10000*distance,
                xDistance=10000*distance/root_time,
                xSigma=max(-8., min(8., distance/(sigma*root_time))), sigma60=sigma,
                indicatorEndUs=indicator['barEndUs'], indicatorAvailableUs=indicator['availableUs']), 'common'


def probability_price_cap(probability):
    lo, hi = 0., .5
    for _ in range(45):
        mid = (lo+hi)/2
        if mid+.07*mid*(1-mid) <= probability-.05:
            lo = mid
        else:
            hi = mid
    return lo


def _probability(spec, market, data, at):
    point, reason = _distance_point(market, data, at)
    if point is None:
        return None, reason, point, STRICT_CAP
    model = spec['model']
    if at < model['fitCutoffUs']:
        return None, 'model_not_available_at_checkpoint', point, STRICT_CAP
    value = point['xDistance'] if spec['rule'] == 'P0' else point['xSigma']
    score = max(-30., min(30., model['intercept']+model['slope']*value/model['scale']))
    probability = 1/(1+math.exp(-score))
    pair, candidates = books_at(data, market, at), []
    if len(pair) != 2:
        return None, 'missing_current_both_books', point, STRICT_CAP
    for side in SIDES:
        ask = float(pair[side]['asks'][0][0])
        p = probability if side == 'UP' else 1-probability
        edge = p-ask-.07*ask*(1-ask)
        if 0 < ask < .5 and edge >= .05-1e-12:
            candidates.append((edge, side == 'UP', side, p))
    point.update(pUp=probability, model=spec['rule'], modelParameters=dict(model),
                 quoteEvidence=[dict(side=side, sourceUs=row['sourceUs'], receivedUs=row['receivedUs'],
                                     ask=float(row['asks'][0][0])) for side, row in pair.items()])
    if not candidates:
        return None, 'probability_edge_or_price', point, STRICT_CAP
    edge, _, side, p = max(candidates)
    point.update(chosenProbability=p, edge=edge)
    return side, 'signal', point, repr(probability_price_cap(p))


def _quotes(data, market, at):
    pair = books_at(data, market, at)
    if len(pair) != 2:
        return None
    up, down = (float(pair[side]['asks'][0][0]) for side in SIDES)
    return up/(up+down), pair


def _lag(spec, market, data, at):
    point, reason = _distance_point(market, data, at)
    if point is None:
        return None, reason, None
    prior = spot_at(data, at-spec['window']*SECOND)
    if (prior is None or prior['receivedUs'] >= point['spotReceivedUs'] or
            prior['sourceUs'] >= point['spotSourceUs']):
        return None, 'missing_or_nonadvancing_prior_spot', point
    previous, current = _quotes(data, market, at-spec['window']*SECOND), _quotes(data, market, at)
    if previous is None or current is None:
        return None, 'missing_prior_or_current_both_books', point
    move = 10000*math.log(point['spot']/prior['price'])
    sign = 1 if move > 0 else -1 if move < 0 else 0
    quote_move = sign*(current[0]-previous[0])
    mode = ('range' if abs(point['xSigma']) < 1 else 'trend' if sign*point['xSigma'] > 0 else 'conflict')
    point.update(window=spec['window'], moveBps=move,
        moveSide='UP' if sign > 0 else 'DOWN' if sign < 0 else None,
        quoteUp=current[0], priorQuoteUp=previous[0], signedQuoteMove=quote_move,
        lagging=quote_move <= .005, mode=mode,
        priorSpot=prior['price'], priorSpotReceivedUs=prior['receivedUs'], priorSpotSourceUs=prior['sourceUs'],
        actualReceivedLookbackSeconds=(point['spotReceivedUs']-prior['receivedUs'])/SECOND,
        actualSourceLookbackSeconds=(point['spotSourceUs']-prior['sourceUs'])/SECOND,
        quoteEvidence=[dict(when=when, side=side, sourceUs=row['sourceUs'],
                           receivedUs=row['receivedUs'], ask=float(row['asks'][0][0]))
                       for when, result in (('prior', previous), ('current', current))
                       for side, row in result[1].items()])
    return select_lag_signal(spec['rule'], point), 'signal_or_rule_rejected', point


def select_lag_signal(rule, point):
    if point is None or abs(point['moveBps']) < .5 or point['moveSide'] is None:
        return None
    if rule == 'lag_follow' and not point['lagging']:
        return None
    if rule == 'state_switch' and point['mode'] == 'conflict':
        return None
    recent = point['moveSide']
    return _opposite(recent) if rule == 'reverse' or (rule == 'state_switch' and point['mode'] == 'range') else recent


def _depth(levels, cap):
    if levels[-1][0] < cap-1e-8:
        return None
    return sum(q for p, q in levels if p <= cap+1e-8)


def _trade_window(data, market, at, window):
    lo = max(int(market['startUs']), at-window*SECOND)
    rows = [r for r in data.get('trades', ()) if r['marketId'] == market_id(market)
            and lo < r['receivedUs'] <= at and lo < r['sourceUs'] <= at]
    up = sum(r['size'] for r in rows if (r['outcome'] == 'UP') == (r['side'] == 'BUY'))
    down = sum(r['size'] for r in rows if (r['outcome'] == 'DOWN') == (r['side'] == 'BUY'))
    return dict(flowCount=len(rows), flowUp=up, flowDown=down, flowTotal=up+down,
                flowImbalance=(up-down)/(up+down) if up+down else None,
                flowEventIds=[r['eventId'] for r in rows],
                flowMinSourceUs=min((r['sourceUs'] for r in rows), default=None),
                flowMaxSourceUs=max((r['sourceUs'] for r in rows), default=None),
                flowMinReceivedUs=min((r['receivedUs'] for r in rows), default=None),
                flowMaxReceivedUs=max((r['receivedUs'] for r in rows), default=None))


def _flow_point(spec, market, data, at):
    evidence, levels, quotes, quantities = [], {}, {}, {}
    for when, time in (('prior', at-spec['window']*SECOND), ('current', at)):
        pair = books_at(data, market, time)
        if len(pair) != 2:
            return None, 'missing_prior_or_current_books'
        asks = []
        for side in SIDES:
            row = pair[side]
            ls = [(float(p), float(q)) for p, q in row['asks']]
            ask = ls[0][0]
            cap = min(.99, ask+.03)
            quantity = _depth(ls, cap)
            if quantity is None or quantity <= 0:
                return None, 'incomplete_three_cent_band'
            levels[(when, side)], quantities[(when, side)] = ls, quantity
            asks.append(ask)
            evidence.append(dict(when=when, side=side, sourceUs=row['sourceUs'],
                receivedUs=row['receivedUs'], ask=ask, bandCap=cap, depthShares=quantity))
        quotes[when] = asks[0]/sum(asks)
    if any(c['sourceUs'] < p['sourceUs'] or c['receivedUs'] < p['receivedUs']
           for p, c in zip(evidence[:2], evidence[2:])):
        return None, 'book_source_time_regression'
    depletions = {}
    for side, prior in zip(SIDES, evidence[:2]):
        old, current = quantities[('prior', side)], levels[('current', side)]
        now = _depth(current, prior['bandCap']) if current[0][0] <= prior['bandCap']+1e-8 else None
        depletions['depletion'+side] = (old-now)/old if now is not None else None
    up, down = (quantities[('current', side)] for side in SIDES)
    return dict(atUs=at, remaining=(int(market['endUs'])-at)/SECOND, window=spec['window'],
        quoteUp=quotes['current'], priorQuoteUp=quotes['prior'],
        quoteMove=quotes['current']-quotes['prior'], thinImbalance=(down-up)/(up+down),
        bookEvidence=evidence, **depletions, **_trade_window(data, market, at, spec['window'])), 'common'


def _signed_side(value, threshold):
    return None if value is None or abs(value) < threshold else 'UP' if value > 0 else 'DOWN'


def select_flow_signal(rule, point):
    if point is None or (rule != 'quote_all' and not point['flowCount']):
        return None
    q = _signed_side(point['quoteMove'], .005)
    f = _signed_side(point['flowImbalance'], .6) if point['flowTotal'] >= 10 else None
    h = _signed_side(point['thinImbalance'], .25)
    if rule in ('quote_all', 'quote_common'):
        return q
    if rule == 'flow_follow':
        return f
    if rule == 'flow_reverse':
        return _opposite(f) if f else None
    if rule == 'quote_flow':
        return f if q == f else None
    if rule == 'flow_thin':
        return f if f == h else None
    if rule == 'quote_flow_thin':
        return f if q == f == h else None
    if rule == 'flow_depletion' and f:
        value = point['depletion'+f]
        return f if value is not None and value >= .25 else None
    return None


def evaluate_signal(spec, market, books, feed, data, at_us, *, continuous=False, cache=None):
    """Use snapshot history only; current host books never backfill a checkpoint."""
    checkpoint = checkpoint_us(spec, market)
    evidence = dict(signalUs=at_us if continuous else checkpoint, checkpointUs=checkpoint, priceCap=STRICT_CAP,
                    definitionVersion=REGISTRY['version'], family=spec['family'], point=None)
    if continuous:
        evidence['observationMode'] = 'continuous-from-checkpoint-v1'
    if at_us < checkpoint or at_us >= int(market['endUs'])-60*SECOND:
        return None, 'outside_decision_window', evidence
    if not continuous and spec['family'] != 'T092' and at_us != checkpoint:
        return None, 'checkpoint_requires_exact_timestamp', evidence
    # This cache belongs to one shared, causal snapshot only. Frozen callers
    # do not provide it; retry cohorts reuse expensive rolling calculations.
    def memo(key, calculate):
        if cache is None:
            return calculate()
        if key not in cache:
            cache[key] = calculate()
        return cache[key]
    if spec['family'] == 'T092':
        side, reason, point = _sequence(spec, market, data)
    elif spec['family'] == 'T093':
        side, reason, point, cap = memo(('probability', spec['rule']),
            lambda: _probability(spec, market, data, at_us))
        evidence['priceCap'] = cap
        if point and 'chosenProbability' in point:
            evidence['probability'] = point['chosenProbability']
    elif spec['family'] == 'T094':
        side, reason, point = memo(('lag', spec['window']), lambda: _lag(spec, market, data, at_us))
        if point and 'moveBps' in point:
            side = select_lag_signal(spec['rule'], point)
    elif spec['family'] == 'T095':
        point, reason = memo(('flow', spec['window']), lambda: _flow_point(spec, market, data, at_us))
        side = select_flow_signal(spec['rule'], point)
    else:
        return None, 'unsupported_new_method_family', evidence
    evidence['point'] = point
    return side, 'signal' if side else reason, evidence
