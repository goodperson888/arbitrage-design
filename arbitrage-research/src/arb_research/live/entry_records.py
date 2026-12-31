"""Paper-only decision summaries. Existing attempts and official labels stay authoritative."""
import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
import json
import sqlite3
import time
import zlib

from ..execution_telemetry.storage import encoded
from .entry_stages import merge_stage, summarize

SECOND = 1_000_000
MARKET_ROUND = 300 * SECOND
BEIJING = timezone(timedelta(hours=8))
GROUPS = {
    'clock': ('校时', '时钟'), 'system': ('断档', '错过', '调度', '模块异常', '断开'),
    'account': ('余额', '账户', '持仓', '资金释放', '官方结果', '上一笔'),
    'market': ('规则', '元数据', '费率', '最小', '步长', '编码', '精度', '份额'),
    'depth': ('深度', '足额', '完整预算', '承接', '完整含费', '足够'),
    'book': ('盘口', '时间戳', '卖盘缺失'), 'price': ('价格', '卖一', '限价', '报价'),
    'feed': ('预热', '缺少', '缺失', '新鲜', '陈旧', 'Spot历史', '超过2秒', '未就绪'),
    'retry': ('重试', '已过去', '截止', '已切换'),
}
ANOMALIES = {'clock', 'system', 'feed', 'book'}


@lru_cache(maxsize=512)
def category(reason):
    if 'EMA' in reason:
        return 'strategy'
    return next((key for key, words in GROUPS.items() if any(w in reason for w in words)), 'strategy')


def prefix(source):
    return f'entry1:{len(source)}:{source}:'


def pack(value):
    return base64.b64encode(zlib.compress(encoded(value).encode(), 1)).decode('ascii')


def unpack(body):
    stream = zlib.decompressobj()
    data = stream.decompress(base64.b64decode(json.loads(body), validate=True), 8 * 1024 * 1024)
    if not stream.eof:
        raise ValueError('场次摘要不完整')
    return json.loads(data)


class EntryTrace:
    """One active market per engine. No extra thread, ledger reads or per-tick writes."""
    def __init__(self, observer, source):
        self.observer, self.source = observer, source
        self.market = None
        self.rows = {}
        self.last_checks = {}
        self.dirty = False
        self.last = 0
        self.session = time.time_ns()

    def advance(self, market, now):
        if self.market and market and market['marketId'] == self.market['marketId']:
            if self.dirty and now - self.last >= 60 * SECOND:
                self.save(now)
            return
        if not market:
            return
        self.save(now)
        self.market, self.rows, self.last_checks, self.last = market, {}, {}, now
        self.dirty = False

    def save(self, now=0):
        if self.market and self.dirty:
            key = prefix(self.source) + f'{self.market["startUs"]:020d}:{self.session}'
            # Only immutable compressed data crosses the worker queue.
            body = pack([self.market['marketId'], self.market['startUs'], self.market['endUs'], self.rows])
            if self.observer.checkpoint(key, body):
                self.dirty = False
            self.last = now

    def row(self, a):
        key = a['id']
        if key not in self.rows:
            self.rows[key] = dict(step=a['step'], budget=str(2**a['step'] if a['sizing'] == 'martin11' else 1))
            if self.source == 'inventory' and a.get('rule'):
                self.rows[key]['stageKey'] = a['rule']
        return self.rows[key]

    def check(self, a, now, reason, side=None):
        if not self.market or not reason:
            return
        old = self.rows.get(a['id'])
        if old and old.get('filled'):
            return
        if self.last_checks.get(a['id']) == reason and not (old and old.get('checks')):
            return
        self.last_checks[a['id']] = reason
        if reason.startswith(('等待剩余', '等待入场时间', '等待本场固定', '等待本场连续', '本场已',
                              '本场该方向', '已过入场', '已提交', '已编码', '已生成订单', '等待至少',
                              '剩余不超过', '模拟订单等待', '条件满足，已提交')):
            return
        if a.get('pending') or (a.get('position') or {}).get('market', {}).get('marketId') == self.market['marketId']:
            return
        r = old or self.row(a)
        group = category(reason)
        # Retain one representative observation per category, even if a rule
        # toggles every second. Never infer a trade from these observations.
        checks = r.setdefault('checks', {})
        if group not in checks:
            checks[group] = [now, reason[:180], side]
        # Bounded by category, regardless of how often conditions change. A
        # first observation alone says nothing about the next several minutes.
        stats = r.setdefault('checkStats', {}).setdefault(group, [0, None])
        if stats[1] != now:
            stats[:] = [stats[0]+1, now]
            self.dirty = True

    def event(self, account, row, pending, evidence, context):
        if not self.market or self.market['marketId'] != row['marketId']:
            return
        r = self.row(account)
        side, kind = row['side'], row['kind']
        r.update(side=side, budget=row['budget'], step=row['step'])
        r.setdefault('firstUs', row['firstUs'])
        if kind == 'checked_rejected':
            r['rejection'] = row.get('reason') or '限价内深度不足，无法按当前金额提交'
        if kind == 'filled':
            r['filled'] = True
        # A tiny supplement to the indexed attempt, no raw book or account copy.
        if kind in ('attempt', 'no_fill', 'filled', 'checked_rejected', 'opportunity'):
            key = str(row['decisionUs']) if kind in ('attempt', 'no_fill', 'filled') else 'signal'
            detail = r.setdefault('details', {}).setdefault(key, {})
            features = pending.get('features') or {}
            indicator = features.get('indicator') or {}
            if indicator.get('barEndUs'):
                detail.update(barEndUs=indicator['barEndUs'], barReceivedUs=indicator.get('receivedUs'))
            observed = key == 'signal' or (kind == 'attempt' and row['decisionUs'] == row['atUs'])
            proof = (context.get('bookProofs') or {}).get(side)
            if proof and observed:
                detail.setdefault('decisionBook', proof)
            if proof and kind in ('no_fill', 'filled'):
                detail['executionBook'] = proof
            for name, value in dict(ask=row.get('referenceAsk') if observed else None,
                    cap=pending.get('cap'), score=features.get('score'), synced=row.get('clockSynced')).items():
                if value is not None:
                    detail.setdefault(name, str(value) if isinstance(value, Decimal) else value)
            if key == 'signal':
                stamp = (context.get('books', {}).get(side) or {}).get('sourceUs')
                if stamp:
                    detail.setdefault('sourceAgeMs', (row['atUs']-stamp)/1000)
                if context.get('localAheadMs') is not None:
                    detail.setdefault('localAheadMs', context['localAheadMs'])
            if evidence:
                for name in ('depthAtCapShares', 'sourceAgeMs', 'receivedAgeMs', 'actualDelayMs', 'priceCap',
                             'schedulerLatenessMs', 'plannedDelayMs', 'loopSample', 'comparisonContext',
                             'reasonEvidence', 'decisionTrace', 'bookSummary', 'riskReasons', 'wouldSend',
                             'blockReason', 'contentHash', 'sourceHash', 'configHash', 'amountMode',
                             'initialCapital'):
                    if evidence.get(name) is not None:
                        detail[name] = evidence[name]
                offset = (evidence.get('timeSync') or {}).get('localAheadMs')
                if offset is not None:
                    detail['localAheadMs'] = offset
            candidate_keys = ('comparisonContext', 'decisionTrace', 'bookSummary', 'reasonEvidence',
                              'riskReasons', 'wouldSend', 'blockReason')
            candidate = {key: detail[key] for key in candidate_keys if key in detail}
            if candidate:
                detail['candidateEvidence'] = candidate
        self.dirty = True


def _read_day(db, source, account, start, end):
    rows = {}
    bounds = [prefix(source) + f'{t:020d}:' for t in (start, end)]
    for body, in db.execute('SELECT body FROM meta WHERE key>=? AND key<? ORDER BY key', bounds):
        market, opened, closed, records = unpack(body)
        r = records.get(account)
        if not isinstance(r, dict) or not r or account in ('_stages', '_bookChecks', '_gapSamples', '_recovery'):
            continue
        item = rows.setdefault(market, dict(marketId=market, startUs=opened, endUs=closed, attempts=[]))
        stage = records.get('_stages', {}).get(r.pop('stageKey', None))
        if stage:
            merge_stage(item.setdefault('_stage', {}), stage)
            if records.get('_recovery'):
                item['recovery'] = records['_recovery']
            for side, check in records.get('_bookChecks', {}).items():
                checks = item.setdefault('bookChecks', {})
                if check.get('delayed') or not checks.get(side, {}).get('delayed'):
                    checks[side] = check
            if records.get('_gapSamples'):
                item.setdefault('gapSamples', []).extend(records['_gapSamples'])
        else:
            item['partialTrace'] = True
        for key, detail in r.pop('details', {}).items():
            item.setdefault('details', {}).setdefault(key, {}).update(detail)
        item.setdefault('details', {})
        for key, check in r.pop('checks', {}).items():
            item.setdefault('checks', {}).setdefault(key, check)
        item.setdefault('checks', {})
        for key, (count, last) in r.pop('checkStats', {}).items():
            stats = item.setdefault('checkStats', {}).setdefault(key, [0, 0])
            stats[:] = [stats[0]+count, max(stats[1], last)]
        if item.get('firstUs'):
            r.pop('firstUs', None)
        item.update(r)
    # attempts_account already covers (source, account, at_us). No historical
    # ledger scan, even when a user switches from a new to a long-running batch.
    sql = '''SELECT body FROM attempts WHERE source=? AND account=? AND at_us>=? AND at_us<?
             AND mode='paper' ORDER BY at_us'''
    fields = ('decisionUs', 'atUs', 'side', 'budget', 'step', 'cap', 'referenceAsk',
              'status', 'reason', 'vwap', 'actualDelayMs', 'cost', 'clockSynced', 'move1', 'move3', 'move5',
              'comparisonContext', 'reasonEvidence', 'decisionTrace', 'bookSummary', 'riskReasons',
              'wouldSend', 'blockReason', 'contentHash', 'sourceHash', 'configHash', 'amountMode',
              'initialCapital')
    for body, in db.execute(sql, (source, account, start, end)):
        a = json.loads(body)
        market = a['marketId']
        item = rows.setdefault(market, dict(marketId=market, startUs=a['endUs']-300*SECOND,
            endUs=a['endUs'], attempts=[], details={}, checks={}))
        attempt = {k: a[k] for k in fields if k in a}
        attempt.update(item['details'].get(str(a['decisionUs']), {}))
        item['attempts'].append(attempt)
        item.setdefault('firstUs', a['firstUs'])
    return rows.values()



def _filled(item):
    return bool(item.get('filled')) or any(a.get('status') == 'filled' for a in item.get('attempts', ()))


def _text_bucket(text):
    """Classify an already-recorded reason without inventing a missing cause."""
    text = str(text or '')
    if any(word in text for word in ('盘口', '卖一', '深度', '限价', '报价', '买不到')):
        return 'book'
    if any(word in text for word in ('余额', '资金', '持仓', '官方结果', '结算', '上一笔')):
        return 'account'
    if any(word in text for word in ('K线', '指标', 'Spot', '校时', '时钟', '断档', '缺失', '陈旧', '数据')):
        return 'feed'
    if any(word in text for word in ('ATR', 'EMA', '方向', '信号', '形态', '阈值', '条件')):
        return 'strategy'
    if any(word in text for word in ('调度', '执行')):
        return 'execution'
    return 'unknown'


def _skip_cause(item):
    """Return (bucket, evidence, short_reason) for a known non-fill market.

    This is deliberately conservative: only a saved attempt or a saved stage
    check is considered direct evidence. A market absent from the index is
    handled by _continuity as missing evidence, never as a book rejection.
    """
    attempts = item.get('attempts') or ()
    if attempts:
        reason = next((a.get('reason') for a in reversed(attempts) if a.get('reason')), None)
        bucket = _text_bucket(reason)
        return bucket, 'direct', reason or '已有下单尝试但结果不完整'
    stages = item.get('stages') or {}
    probe_blocks = stages.get('probeBlocks') or {}
    if probe_blocks:
        reason, count = max(probe_blocks.items(), key=lambda pair: pair[1])
        return 'book', 'direct', f'{reason}（{count}秒）'
    direction_blocks = stages.get('directionBlocks') or {}
    if direction_blocks:
        reason, count = max(direction_blocks.items(), key=lambda pair: pair[1])
        return 'strategy', 'direct', f'{reason}（{count}秒）'
    directions = stages.get('directions') or {}
    if sum(int(v or 0) for v in directions.values()):
        return 'unknown', 'incomplete', '方向曾达标，但没有首个1U有效机会证据'
    checks = item.get('checks') or {}
    if checks:
        _, (at, reason, _side) = min(checks.items(), key=lambda pair: pair[1][0])
        return _text_bucket(reason), 'historical', reason or '仅有历史检查代表'
    if item.get('firstUs'):
        return 'unknown', 'incomplete', '已有机会时间，但没有下单或阶段拒绝证据'
    return 'unknown', 'missing', '没有足够证据判定跳过原因'


def _continuity(items):
    """Build a cheap, read-only continuity report from the already loaded rows.

    It intentionally analyzes only the interval between known fills. It does
    not turn absent rows into no-fills and does not alter the paper ledger.
    """
    ordered = sorted(items, key=lambda item: int(item.get('startUs') or 0))
    fills = [item for item in ordered if _filled(item)]
    causes = {key: 0 for key in ('book', 'strategy', 'account', 'feed', 'execution', 'unknown')}
    evidence = {key: 0 for key in ('direct', 'historical', 'incomplete', 'missing')}
    reason_counts = {}
    known_skipped = 0
    missing_slots = 0
    adjacent_pairs = 0
    gapped_pairs = 0
    longest_run = 1 if fills else 0
    current_run = 1 if fills else 0
    carried_after_gap = 0
    gap_pairs = []
    previous_fill = None
    for item in fills:
        if previous_fill is None:
            item['fillGapMarkets'] = None
            item['fillContinuity'] = '首笔成交'
            previous_fill = item
            continue
        delta = int(item['startUs']) - int(previous_fill['startUs'])
        aligned = delta >= 0 and delta % MARKET_ROUND == 0
        slots = delta // MARKET_ROUND if aligned else None
        gap = max(0, slots - 1) if slots is not None else None
        if gap == 0:
            adjacent_pairs += 1
            current_run += 1
            longest_run = max(longest_run, current_run)
            item['fillContinuity'] = '与上一成交相邻'
        else:
            gapped_pairs += 1
            current_run = 1
            if gap is not None:
                known_between = [candidate for candidate in ordered
                                 if int(previous_fill['startUs']) < int(candidate.get('startUs') or 0)
                                 < int(item['startUs'])]
                known_skipped += len(known_between)
                missing = max(0, gap - len(known_between))
                missing_slots += missing
                pair = dict(fromUs=previous_fill['startUs'], toUs=item['startUs'],
                            skippedMarkets=gap, knownSkipped=len(known_between),
                            missingEvidence=missing)
                gap_pairs.append(pair)
                item['fillContinuity'] = (f'跨{gap}场后成交（有记录{len(known_between)}场，'
                                          f'缺少该账户证据{missing}场）')
            else:
                item['fillContinuity'] = '跨场后成交（市场间隔无法按5分钟对齐）'
            if item.get('step', 0) not in (None, 0):
                carried_after_gap += 1
        item['fillGapMarkets'] = gap
        previous_fill = item
    for pair in gap_pairs:
        between = [candidate for candidate in ordered
                   if pair['fromUs'] < int(candidate.get('startUs') or 0) < pair['toUs']]
        for candidate in between:
            bucket, kind, reason = _skip_cause(candidate)
            causes[bucket] += 1
            evidence[kind] += 1
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if pair['missingEvidence']:
            causes['unknown'] += pair['missingEvidence']
            evidence['missing'] += pair['missingEvidence']
            reason_counts['没有该账户的场次记录'] = reason_counts.get('没有该账户的场次记录', 0) + pair['missingEvidence']
    if not fills:
        note = '所选时段没有已成交场次，无法判断连续成交；未记录场次不等于未成交。'
    elif len(fills) < 2:
        note = '只有1场已成交，暂时没有可比较的相邻或跳场关系。'
    else:
        note = '连续成交只按相邻5分钟市场计算；跳过原因仅统计已有证据，缺记录不会归因于盘口。'
    return dict(version=1, scope='known_fills_interval', knownMarkets=len(ordered),
                filledMarkets=len(fills), signalMarkets=sum(bool(item.get('firstUs') or item.get('signal')
                                       or any(int(v or 0) for v in (item.get('stages') or {}).get('directions', {}).values()))
                               for item in ordered),
                adjacentFillPairs=adjacent_pairs, gappedFillPairs=gapped_pairs,
                longestConsecutiveRun=longest_run, skippedMarkets=known_skipped + missing_slots,
                knownSkippedMarkets=known_skipped, missingEvidenceMarkets=missing_slots,
                carriedLevelAfterGap=carried_after_gap, causes=causes, evidence=evidence,
                reasonCounts=dict(sorted(reason_counts.items(), key=lambda pair: (-pair[1], pair[0]))[:8]),
                gapPairs=gap_pairs[:24], partial=bool(missing_slots or any(not item.get('stages') for item in ordered)),
                note=note)


def _finish(item, now, winner):
    attempts = item['attempts']
    final = next((a for a in attempts if a['status'] == 'filled'), attempts[-1] if attempts else None)
    if final:
        for name in ('side', 'budget', 'step'):
            item[name] = final.get(name, item.get(name))
    checks = item['checks']
    details = item.pop('details')
    item['signal'] = details.get('signal')
    candidate = details.get('candidateEvidence')
    if candidate:
        item['candidateEvidence'] = candidate
        # Keep the older flat fields available to callers that already render
        # attempts, while the grouped object is the compatibility contract.
        for key in ('comparisonContext', 'decisionTrace', 'bookSummary', 'reasonEvidence',
                    'riskReasons', 'wouldSend', 'blockReason'):
            if key in candidate:
                item[key] = candidate[key]
    elif details:
        item['candidateEvidenceMissing'] = ['candidateEvidence']
    stage = item.pop('_stage', None)
    if stage:
        # Minute checkpoints can lag the running worker. Don't call unsaved
        # seconds missing until a later sample, or the end of the market.
        through = min(now, stage['lastUs']+SECOND) if now < item['endUs'] else now
        item['stages'] = stage = summarize(stage, through)
    if 'gapSamples' in item:
        # The worker keeps a bounded set for the whole market. Only show a
        # timing if its skipped seconds overlap this rule's actual gaps, after
        # merging sessions. The recovery tick itself may be outside the window.
        def matches_gap(sample):
            resumed = sample['atUs'] // SECOND * SECOND
            skipped = resumed - sample['missedSeconds'] * SECOND
            return any(skipped <= end and start < resumed for start, end in stage['gaps'])

        samples = filter(matches_gap, item['gapSamples'])
        item['gapSamples'] = sorted(samples, key=lambda x: -x['clockIntervalMs'])[:5]
    reason = item.get('rejection') or ''
    if final and final['status'] == 'filled':
        status, reason = 'filled', '重试后成交' if len(attempts) > 1 else '模拟成交'
    elif item.get('filled') or any(a['status'] != 'no_fill' for a in attempts):
        status, reason = 'unknown', '有下单记录，缺少最终执行结果'
    elif attempts:
        status, reason = 'no_fill', final.get('reason') or '明确未成交，未记录原因'
    elif reason:
        status = 'rejected'
    elif stage and not stage['firstProbe'] and not item.get('firstUs'):
        status = 'idle'
        blocks = stage['probeBlocks'] or stage['directionBlocks']
        if blocks:
            main = next(iter(blocks))
            prefix = '方向达标后 · ' if stage['probeBlocks'] else ''
            reason = f'{prefix}{main}（{blocks[main]}次）'
        else:
            status, reason = 'unknown', '缺少阶段检查记录'
    elif checks:
        status = 'blocked' if item.get('firstUs') else 'idle'
        stats = item.get('checkStats', {})
        # Old rows only preserve one example per category. Never infer a
        # continuous failure, or choose a transient feed issue over 200 checks.
        if not all(key in stats for key in checks):
            status, reason = 'unknown', '旧记录只有首次检查，缺少计数，无法判定主因'
        else:
            keys = list(checks)
            if stage and stage['firstProbe']:
                after = min(x[0] for x in stage['firstProbe'].values())
                keys = [k for k in keys if stats[k][1] >= after] or keys
            best = max(keys, key=lambda k: (stats[k][0], k == 'system'))
            reason = checks[best][1]
        if status == 'blocked' and all(stats[k][1] < item['firstUs'] for k in checks):
            status, reason = 'unknown', '有信号，但未保存之后的执行结果'
    else:
        status, reason = 'unknown', '仅记录了信号，缺少提交或拒绝证据'
    group = category(reason) if status not in ('filled', 'unknown') else status
    if status == 'idle' and group in ANOMALIES:
        status = 'anomaly'
    if now < item['endUs'] and status != 'filled':
        status = 'ongoing'
    item.update(status=status, reason=reason, group=group, winner=winner,
                won=(winner == item['side']) if winner and item.get('side') else None)


def query_entries(path, *, source, account, date='', minute='', status='recent', group='', page=1):
    if not source or not account or len(source) > 128 or len(account) > 512 or page < 1:
        raise ValueError('请选择策略账户及有效页码')
    if status not in ('all', 'recent', 'filled', 'unfilled', 'idle', 'anomaly', 'ongoing', 'unknown'):
        raise ValueError('未知入场状态')
    if group and group not in GROUPS and group != 'strategy':
        raise ValueError('未知原因分类')
    try:
        day = datetime.strptime(date, '%Y-%m-%d').replace(tzinfo=BEIJING) if date else datetime.now(BEIJING).replace(
            hour=0, minute=0, second=0, microsecond=0)
        if minute:
            clock = datetime.strptime(minute, '%H:%M')
            day += timedelta(hours=clock.hour, minutes=clock.minute//5*5)
        start = int(day.timestamp()) * SECOND
    except (ValueError, OverflowError, OSError):
        raise ValueError('请输入有效的北京时间') from None
    end = start + (300 if minute else 86400) * SECOND
    result = dict(date=day.date().isoformat(), total=0, page=1, totalPages=1, items=[], counts={}, breakdown={})
    if path is None or not path.is_file():
        return result
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.2)
    try:
        db.execute('BEGIN')
        now = time.time_ns() // 1000
        items = []
        all_items = []
        counts = result['counts']
        for item in _read_day(db, source, account, start, end):
            label = db.execute('SELECT winner FROM labels WHERE market=?', (item['marketId'],)).fetchone()
            _finish(item, now, label[0] if label else None)
            all_items.append(item)
            state = item['status']
            bucket = 'unfilled' if state in ('rejected', 'no_fill', 'blocked') else state
            counts[bucket] = counts.get(bucket, 0) + 1
            if bucket in ('filled', 'unfilled'):
                key = item['group']
                cell = result['breakdown'].setdefault(key, dict(total=0, known=0, wins=0))
                cell['total'] += 1
                cell['known'] += int(item['won'] is not None)
                cell['wins'] += int(item['won'] is True)
            if group and item['group'] != group:
                continue
            if (status == 'recent' and bucket == 'idle' and not minute and not group
                    and not item.get('stages', {}).get('firstDirection')):
                continue
            if status not in ('all', 'recent', bucket):
                continue
            items.append(item)
        result['continuity'] = _continuity(all_items)
        items.sort(key=lambda i: i['startUs'], reverse=True)
        pages = max(1, (len(items)+19)//20)
        page = min(page, pages)
        result.update(total=len(items), totalPages=pages, page=page, items=items[(page-1)*20:page*20])
        return result
    finally:
        db.close()
