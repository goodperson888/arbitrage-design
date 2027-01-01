"""Join observations by UTC second, not by nearest quote or by order outcome."""
from decimal import Decimal

from ...portable_strategy.liquidity import book_allowed, buy_budget, fresh, price_cap
from ...portable_strategy.signals import direction, trend_row
from ..entry_stages import book_block
from .replay import ROUND, SECOND, SIDES
from .trace_evidence import describe

DIRECTION_REASONS = ('等待ATR距离阈值', '等待真实趋势翻转', '等待已确认趋势', '等待大周期方向与1分钟翻转一致',
                     '市场已结束')
ACCOUNT_REASONS = ('已有持仓或待执行订单', '等待官方结果和结束后60秒资金释放', '首个机会被EMA拒绝，本场该方向不补找',
                   '首个可成交机会已过去，不在本场补找', '余额不足下一档，账户停止', '盘口陈旧或卖一不在入场范围',
                   '11档失败，账户已归档', '余额不足，账户已停止', '等待首个1U完整深度机会', '当前倍投金额深度不足，本场该方向不补单', '等待首个1U可成交机会')


def inventory_spec(inst):
    from ..candidates.inventory import FINGERPRINT, REGISTRY
    if (inst.get('source') != 'inventory' or inst.get('fingerprint') != FINGERPRINT
            or inst.get('sizing') not in ('fixed', 'martin11') or inst.get('paperAccountId') !=
            f'{REGISTRY["version"]}:{inst.get("strategyId")}:{inst.get("sizing")}'):
        return None
    return next((s for s in REGISTRY['strategies'] if s['id'] == inst['strategyId']), None)


def plan(row):
    # Keep the older paper-centred traceTimeline separately. This window is
    # centred on the live *decision*, never an ACK, fill or first direction.
    basis = 'live' if row.get('live') else 'paper'
    at, start = (row.get(basis) or {}).get('decisionUs'), row.get('startUs')
    if (type(at) is not int or type(start) is not int or not start <= at < start+ROUND
            or row.get('side') not in SIDES):
        return None
    seconds = range(max(start//SECOND, at//SECOND-3), min((start+ROUND)//SECOND, at//SECOND+4))
    return basis, at, seconds


def _bit_stage(mask, sec, reasons):
    result = dict(state='not_saved')
    if not mask:
        return result
    offset = sec - mask['startUs']//SECOND
    if not 0 <= offset < 300 or sec > mask['stopUs']//SECOND:
        return dict(state='outside_window')
    bit = 1 << offset
    if not mask.get('seen', 0) & bit:
        return dict(state='gap' if sec <= mask.get('lastUs', 0)//SECOND else 'not_saved')
    result['state'] = 'observed'
    side = next((s for s in SIDES if mask.get(s, 0) & bit), None)
    if side:
        result['side'] = side
        probe = mask.get('firstProbe', {}).get(side)
        if (isinstance(probe, list) and len(probe) == 2 and type(probe[0]) is int
                and mask['startUs'] <= probe[0] and probe[0]//SECOND <= sec):
            result.update(probeAtUs=probe[0], probe='first' if probe[0]//SECOND == sec else 'earlier')
            if type(probe[1]) is bool:
                result['probeAllowed'] = probe[1]
    for key in ('directionBlocks', 'probeBlocks'):
        for reason, bits in mask.get(key, {}).items():
            if bits & bit:
                result.update(block=key, reason=reason if reason in reasons else '未收录的拦截类别')
    return result


def _stage(raw, sec, reasons):
    result = _bit_stage(raw.get('_mask') or {}, sec, reasons)
    # Account checks retain only the first example per category. Never carry
    # one into a different second, even when it is the only saved check.
    for check in raw.get('checks', {}).values():
        if (isinstance(check, list) and len(check) >= 2 and type(check[0]) is int and check[0]//SECOND == sec
                and check[1] in ACCOUNT_REASONS):
            result.update(checkUs=check[0], accountReason=check[1])
            break
    return result


def _prices(raw, at, spec):
    """The primary paper snapshot covers all asks <= .50 or one outside ask."""
    if not isinstance(raw, dict):
        return dict(state='missing')
    out = dict(freshnessSource='market_stream', cap=str(price_cap(spec)), strictCap=bool(spec['strictCap']))
    for key in ('sourceUs', 'receivedUs', 'clockUncertaintyUs'):
        if type(raw.get(key)) is int and 0 <= raw[key] < 2**53:
            out[key] = raw[key]
    if not out.get('sourceUs') or not out.get('receivedUs'):
        return dict(out, state='missing_time')
    if max(out['sourceUs'], out['receivedUs']) > at:
        return dict(out, state='future')
    out.update(sourceAgeUs=at-out['sourceUs'], receivedAgeUs=at-out['receivedUs'])
    levels = raw.get('asks')
    if not isinstance(levels, list) or len(levels) > 1024:
        return dict(out, state='invalid')
    asks = []
    for pair in levels:
        if not isinstance(pair, list) or len(pair) != 2 or any(len(str(x)) > 40 for x in pair):
            return dict(out, state='invalid')
        p, q = (Decimal(str(x)) for x in pair)
        if not (p.is_finite() and q.is_finite() and 0 < p <= 1 and 0 < q < 10**14
                and p.as_tuple().exponent >= -32 and q.as_tuple().exponent >= -32):
            return dict(out, state='invalid')
        asks.append((p, q))
    cap = price_cap(spec)
    out['availableShares'] = str(sum((q for p, q in asks if p <= cap), Decimal(0)))
    if asks:
        best, shares = min(asks)
        out.update(bestAsk=str(best), bestAskShares=str(shares))
    if not fresh(out, at):
        out['state'] = 'stale'
    elif not asks:
        out['state'] = 'empty'
    else:
        out['state'] = 'above_cap' if best > cap else 'below_min' if best < Decimal(str(spec['askMin'])) else 'in_range'
    return out


def _inputs(row, spec, side, source, fields, reasons):
    at, market = row['atUs'], row['market']
    result = dict(atUs=at, source=source, bookSide=side)
    book = (row.get('books') or {}).get(side)
    result['book'] = (_prices(book, at, spec) if isinstance(row.get('books'), dict)
                      else dict(state='not_saved'))
    if source == 'research_grid':
        for probe in row.get('probes') or []:
            if (isinstance(probe, list) and len(probe) == 3 and probe[:2] == [spec['id'], side]
                    and type(probe[2]) is bool):
                result.update(probeAtUs=at, probeAllowed=probe[2])
        result['issue'] = '研究帧仅提供当秒盘口及已保存的探测，未保留 BTC 和指标'
        return result
    feed, data = dict(opens={}), row.get('features') or {}
    for key in ('spot', 'anchor'):
        raw = row.get(key) or {}
        if not isinstance(raw, dict):
            continue
        received = raw.get('receivedUs')
        if type(received) is not int or not 0 < received <= at:
            continue
        if key == 'spot' and (type(raw.get('sourceUs')) is not int or not 0 < raw['sourceUs'] <= at):
            continue
        price = raw.get('price')
        if type(price) not in (int, float) or not 0 < price < 10**12:
            continue
        result[key] = price
        result[key+'ReceivedUs'] = received
        if key == 'spot':
            result['spotSourceUs'] = raw['sourceUs']
            feed['spot'] = raw
        else:
            feed['opens'][str(market['startUs'])] = raw
    sync = row.get('timeSync') or {}
    result.update(fields(dict(localAheadMs=sync.get('localAheadMs'))))
    if spec['mode'] in ('window', 'engulfing'):
        return dict(result, issue='窗口策略依赖此前状态，未推算方向')
    indicator = trend_row(spec, data, at)
    if not indicator or not (0 < indicator['receivedUs'] <= at and 0 < indicator['barEndUs'] <= at):
        return dict(result, issue='未取得当时可用的指标，未推算方向')
    result.update(fields(dict(atr=indicator.get('atr'), barEndUs=indicator['barEndUs'], barReceivedUs=indicator['receivedUs'])))
    if sync.get('status') != 'synced':
        return dict(result, issue='未确认当秒校时就绪，未推算方向')
    if spec['mode'] == 'A7':
        return dict(result, issue='依赖此前60秒历史，未推算方向')
    if not spec['minRemaining'] <= (market['endUs']-at)/SECOND <= spec['maxRemaining']:
        return dict(result, issue='不在策略决策窗口，未推算方向')
    if spec['mode'] not in ('S1', 'F', 'P', 'C') and not ('spot' in result and 'anchor' in result):
        return dict(result, issue='BTC 或开盘锚缺测或时间超前，未推算方向')
    actual, reason, feature = direction(spec, market, feed, data, at, ())
    inferred = fields(dict(side=actual, score=feature.get('score')))
    if not actual and reason in reasons:
        inferred['reason'] = reason
    if actual == side and result['book']['state'] not in ('future', 'missing_time', 'invalid', 'not_saved'):
        if book_allowed(spec, book, at) and buy_budget(book['asks'], Decimal(1), price_cap(spec)):
            inferred['quote1U'] = True
        else:
            inferred.update(quote1U=False, reason=book_block(spec, book, at))
    if inferred:
        result['inferred'] = inferred
    return result


def _paper(raw, spec, sec, side, samples, reasons, fields):
    stage = _stage(raw, sec, reasons)
    sample = samples.rows.get(sec)
    result = dict(source='missing')
    if sample:
        try:
            result = _inputs(sample[0], spec, side, sample[1], fields, reasons)
        except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError):
            result['issue'] = '纸上样本格式不完整'
    elif sec in samples.issues:
        result['issue'] = samples.issues[sec]
    # Older summaries supply a single instant. Use it only at its own time.
    first = (raw.get('stages') or {}).get('firstEvidence', {}).get(side) or {}
    first_us = first.get('atUs')
    if type(first_us) is int and first_us//SECOND == sec and sec not in samples.issues:
        if result.get('atUs', first_us) != first_us or stage.get('side', side) != side:
            result['conflict'] = '同秒首次方向与快照或阶段不一致，未拼接'
        elif not first.get('barEndUs') or 0 < first['barEndUs'] <= first_us:
            result.update(fields({k: first.get(k) for k in ('atUs', 'score', 'atr', 'barEndUs')}))
            if result['source'] == 'missing':
                result.update(source='first_direction', bookSide=side)
                b = fields(dict(book=first.get('book'))).get('book', {})
                if all(type(b.get(k)) is int and 0 < b[k] <= first_us for k in ('sourceUs', 'receivedUs')):
                    result['book'] = b
    # An attempt may have outlived its hourly fragment. Only decisionBook
    # belongs here. referenceAsk/atUs on a final row can refer to execution.
    if result['source'] == 'missing' and sec not in samples.issues:
        attempts = [a for a in raw.get('attempts', ()) if a.get('side') == side and
                    type(a.get('decisionUs')) is int and a['decisionUs']//SECOND == sec]
        if len(attempts) == 1:
            attempt = attempts[0]
            at = attempt['decisionUs']
            result.update(source='paper_decision', atUs=at, bookSide=side)
            b = fields(dict(book=attempt.get('decisionBook'))).get('book', {})
            if all(type(b.get(k)) is int and 0 < b[k] <= at for k in ('sourceUs', 'receivedUs')):
                result['book'] = b
            if all(type(attempt.get(k)) is int and 0 < attempt[k] <= at for k in ('barReceivedUs', 'barEndUs')):
                result.update(fields({k: attempt.get(k) for k in ('score', 'barReceivedUs', 'barEndUs')}))
    # A direct observation of the first probe takes precedence, but cannot
    # describe an earlier sample within the same second (e.g. after restart).
    if result.get('atUs'):
        at = result['atUs']
        if ((stage.get('probe') == 'first' and stage['probeAtUs'] != at) or stage.get('checkUs', at) != at):
            result['conflict'] = '同秒有不同的纸上时刻，阶段与快照不可视为同时'
        inferred = result.get('inferred')
        if (inferred and stage['state'] == 'observed' and
                (inferred.get('side') != stage.get('side') or
                 (stage.get('block') == 'probeBlocks' and inferred.get('quote1U') is True))):
            result['conflict'] = '阶段与推算不符，不能用回放改写直接记录'
    result['stage'] = stage
    return result


def _trace(t, anchor, side, fields):
    projected = fields(t)
    book = projected.get('book', {})
    book.pop('levels', None)
    if any(type(book.get(k)) is int and book[k] > t['atUs'] for k in ('receivedUs', 'sourceUs', 'verifiedUs')):
        # Preserve time evidence, not a seemingly usable quote from the future.
        book['state'] = 'future'
        for k in ('bestAsk', 'bestAskShares', 'availableShares'):
            book.pop(k, None)
    if t.get('side') not in SIDES:
        relation = 'unknown_side'
    elif t['side'] != side:
        relation = 'opposite'
    elif t['atUs'] == anchor and not t.get('secondsOnly'):
        relation = 'same_instant'
    else:
        relation = 'same_side'
    return dict(describe(projected), relation=relation)


def _candle_second(row, sec, samples=None):
    p = row.get('paper') or {}
    result = dict(source='missing', issue='T121 未保存该秒的纸上盘口和阶段')
    at = p.get('decisionUs')
    if at and at//SECOND == sec:
        result.update(source='candle_ledger',atUs=at,side=row['side'],decisionDerived=bool(p.get('decisionDerived')))
    if p.get('executionUs') and p['executionUs']//SECOND == sec:
        result.update(source='candle_ledger',executionUs=p['executionUs'],side=row['side'])
    sample = samples.rows.get(sec) if getattr(samples,'candle',False) else None
    if sample:
        frame = sample[0]
        if frame['market']['marketId'] == row.get('slug'):
            from ...portable_strategy import t121, t121_bundle
            spec = t121_bundle.definition(row['strategyId'])
            hits = frame.get('hits')
            sign = hits.get(spec['group']) if isinstance(hits,dict) else None
            if type(sign) is int and sign in (-1,1):
                result['gridSignalSide'] = t121.signal_side(sign,spec['action'])
            book = (frame.get('books') or {}).get(row['side'])
            result.update(source='candle_ledger',side=row['side'],gridUs=frame['atUs'],
                          gridSynced=frame['synced'],gridGap=frame['gap'],
                          gridBook=_prices(book,frame['atUs'],spec),
                          issue='共享研究帧不证明账户已开窗、下单或成交')
    elif getattr(samples,'candle',False) and sec in samples.issues:
        result['issue'] = samples.issues[sec]
    return result


def window(row, raw, spec, samples, traces, fields, reasons, *, blocks=()):
    center = plan(row)
    if not center:
        return None
    basis, anchor, seconds = center
    side, live = row['side'], row.get('live') or {}
    grouped = {s: [] for s in seconds}
    for t in traces.values():
        sec = t['atUs']//SECOND
        if sec in grouped:
            grouped[sec].append(_trace(t, anchor if basis == 'live' else None, side, fields))
    output = []
    for sec in seconds:
        # Never evict the trace at the decision instant in a busy second.
        values = sorted(grouped[sec], key=lambda t: (t['relation'] != 'same_instant', t['atUs']))
        offset = sec - anchor//SECOND
        try:
            if row.get('source') == 't121-v1':
                paper = _candle_second(row,sec,samples)
            else:
                paper = (_paper(raw, spec, sec, side, samples, reasons, fields) if spec else
                         dict(source='missing', issue='非原81或规则身份无法核对'))
        except (ValueError, KeyError, TypeError, ArithmeticError, IndexError, AttributeError):
            paper = dict(source='missing', issue='当秒阶段记录不完整，无法核对')
        item = dict(offset=offset, secondUs=sec*SECOND, paper=paper, live=values[:12])
        # A local rejection is a separate event, sometimes seconds after the
        # decision. Never attach it to the nearest trace or infer a submission.
        events = [b for b in blocks if type(b.get('atUs')) is int and b['atUs']//SECOND == sec]
        if events:
            item['liveBlocks'] = events
        if len(values) > 12:
            item['truncated'] = True
        if offset == 0 and basis == 'live':
            item['liveDecisionUs'] = anchor
            snapshot = live.get('decisionBook') or {}
            if isinstance(snapshot, dict) and snapshot.get('atUs') == anchor:
                item['liveDecisionBook'] = _trace(dict(atUs=anchor, book=snapshot), anchor, side, fields)['book']
        for trace in item['live']:
            if paper.get('atUs') and not trace.get('secondsOnly'):
                trace['paperMinusLiveUs'] = paper['atUs'] - trace['atUs']
        if paper.get('atUs') and 'liveDecisionUs' in item:
            item['paperMinusLiveUs'] = paper['atUs'] - anchor
        elif len(values) == 1 and values[0]['relation'] == 'same_side' and 'paperMinusLiveUs' in values[0]:
            item['paperMinusLiveUs'] = values[0]['paperMinusLiveUs']
        output.append(item)
    return dict(version=1, basis=basis, anchorUs=anchor, side=side, seconds=output,
                boundary='UTC 微秒，差值为纸上减实盘。同秒不等于同时，后续样本仅供对照，不回填。'
                         'stage 是当秒直接记录，inferred 是信号及理论报价推算，不证明可下单。缺测不等于未触发。')
