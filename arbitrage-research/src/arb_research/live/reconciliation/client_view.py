"""One customer and one instance per read. No access to the local V2 observer."""
from collections import defaultdict
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
import zlib

from .client_contract import anonymous
from .market_analysis import analyze, LIMIT
from .client_store import market_checks, Library, read_traces, supported
from .decision_window import _stage
from .diagnostic_export import build, _BLOCKS
from .history import diagnostics_path
from .matcher import _id, compare, number
from .replay import ROUND, SECOND, explain, paper_slot
from .service import _limits, _summary, _page_evidence, select_rows, select_export, report_file
from .sources import PaperJournalReader


def _ranges(spans):
    merged = []
    for a,b in sorted(spans):
        if merged and a <= merged[-1]['toUs']:
            merged[-1]['toUs'] = max(b,merged[-1]['toUs'])
        else:
            merged.append(dict(fromUs=a,toUs=b))
    return merged


def _load(db, device, iid, revision, lower, upper):
    key = anonymous(device), anonymous(iid)
    row = db.execute('SELECT alias,revision,info FROM clients JOIN profiles USING(device) WHERE device=? AND iid=?', key).fetchone()
    if not row:
        raise ValueError('客户与实例不对应，请重新选择')
    if revision is not None and revision != row[1]:
        raise ValueError('客户证据已更新，请先刷新再导出')
    info = json.loads(row[2])
    warning = supported(info)
    instance = info['instance']
    spans = db.execute('''SELECT a,b,exported,active,version,omitted,config FROM spans
                           WHERE device=? AND iid=? ORDER BY exported DESC LIMIT 2001''',key).fetchall()
    if not spans or len(spans)>2000:
        raise ValueError('客户覆盖记录缺失或超出读取限额')
    coverage = _ranges((s[0],s[1]) for s in spans)
    enabled = _ranges(pair for span in spans for pair in json.loads(span[3]))
    configs = {r[0] for r in db.execute('SELECT config FROM configs WHERE device=? AND iid=? LIMIT 2',key)}
    snapshot = dict(instances={iid:instance},bundles={instance['contentHash']:info['bundle']},
                    orders={},fills={},positions={},events=[])
    remaining = 32*1024**2
    for table in ('orders','events'):
        sql = f'SELECT body FROM {table} WHERE device=? AND iid=? AND stamp>=? AND stamp<? ORDER BY stamp'
        for n,(body,) in enumerate(db.execute(sql,(*key,lower or 0,upper or 2**53))):
            remaining -= len(body)
            if n >= 50000 or remaining < 0:
                raise ValueError('客户订单或事件超出读取上限，请缩小日期范围')
            value = json.loads(body)
            if table == 'events':
                snapshot['events'].append(value)
                continue
            order = value['order']
            config = order['comparisonEvidence'].get('configHash')
            if config:
                configs.add(config)
            snapshot['orders'][order['id']] = order
            for kind in ('fills','positions'):
                if snapshot[kind].keys() & value[kind].keys():
                    raise ValueError('成交或持仓关联冲突，无法配对')
                snapshot[kind].update(value[kind])
    context = dict(alias=row[0], revision=row[1], version=spans[0][4], exportedAtUs=spans[0][2],
                   spans=coverage, warning=warning, partial=any(s[5] for s in spans),
                   amountMode=instance.get('amountMode'), baseAmount=instance.get('baseAmount'),
                   comparisonPolicy=info.get('comparisonPolicy',
                       dict(version=1, allowDifferentRuntimeConfig=False)))
    return snapshot, enabled, context, configs


def _stats(selected, lookup):
    # Count actual decision seconds; never extrapolate from sparse trace counts.
    result = dict(same=0, opposite=0, blocked=0, missing=0, checked=0, execution=0, funds=0, liveDecisions=0,
                  paired=0, liveAlone=0, paperAlone=0, bothFilled=0, liveOrders=0, differentPrice=0,
                  liveFilled=0, liveUnfilled=0, liveUnclear=0, localUnsent=0, principalOrders=0,
                  oppositeMarkets=len({r['startUs'] for r in selected if r.get('oppositeOrder')}))
    filled = {'filled', 'settled', 'partial_filled'}
    unfilled = {'no_fill', 'rejected', 'canceled'}
    for row in selected:
        codes = row['match']['classifications']
        result['funds'] += int(any(c in ('step_mismatch','budget_mismatch','initial_capital_mismatch') for c in codes))
        paper, live = row.get('paper') or {}, row.get('live') or {}
        if live.get('rejectOrigin') == 'local':
            result['localUnsent'] += 1
        elif live:
            result['liveOrders'] += 1
            result['principalOrders'] += int(live.get('amountMode') == 'principal')
            if row['status'] == 'ambiguous' or live.get('rejectOrigin') == 'conflict':
                result['liveUnclear'] += 1
            elif live.get('status') in filled:
                result['liveFilled'] += 1
            elif live.get('status') in unfilled:
                result['liveUnfilled'] += 1
            else:
                result['liveUnclear'] += 1
        if row['status'] != 'ambiguous':
            result['liveAlone'] += int(bool(live) and not paper)
            result['paperAlone'] += int(bool(paper) and not live)
            if paper and live:
                result['paired'] += 1
                if paper.get('status') in filled and live.get('status') in filled:
                    result['bothFilled'] += 1
                    if number(row['delta'].get('vwap')):
                        result['differentPrice'] += 1
        # A budget mismatch can mask UNKNOWN in the overall row status. Only
        # count a one-sided fill when the other side has a terminal outcome.
        if row['status'] != 'ambiguous' and live.get('rejectOrigin') != 'conflict':
            result['execution'] += int(
                (paper.get('status') in filled and live.get('status') in unfilled) or
                (live.get('status') in filled and paper.get('status') in unfilled))
        at = live.get('decisionUs')
        if not at:
            continue
        result['liveDecisions'] += 1
        if result['checked'] >= 288:
            continue
        result['checked'] += 1
        if row['source'] != 'inventory' or row['status'] == 'ambiguous' or 'strategy_hash_mismatch' in codes:
            result['missing'] += 1
            continue
        stage = _stage(lookup(row['startUs']), at//SECOND, _BLOCKS)
        if stage['state'] != 'observed':
            result['missing'] += 1
        elif stage.get('side'):
            result['same' if stage['side'] == row['side'] else 'opposite'] += 1
        elif stage.get('block') or stage.get('accountReason'):
            result['blocked'] += 1
        else:
            result['missing'] += 1
    return result


class ClientComparison:
    def __init__(self, directory, journals=None, *, candle_manager=None):
        self.directory = Path(directory).resolve() if directory else None
        self.library = Library(self.directory)
        self.journals = dict(journals or {})
        self.candle_manager = candle_manager
        self.reader = None
        self.lock = threading.Lock()

    def _paper(self, snapshot, context, warnings):
        if context['warning']:
            warnings.append(context['warning'])
            return {}, {}
        path = self.journals.get('inventory')
        if not path:
            warnings.append('未配置纸上原81交易日志；仅可核对已有阶段与快照，不能证明纸上未下单')
            return {}, {}
        if self.reader is None:
            self.reader = PaperJournalReader(Path(path))
        events, coverage = self.reader.read()
        warnings.extend(coverage['warnings'])
        if '纸上日志仍有读取积压' in coverage['warnings']:
            warnings.append('当前仅核对已读入的日志。点击“应用筛选”继续读取，不要把单侧记录当成漏单。')
        provenance = next(iter(snapshot['bundles'].values()))['provenance']
        matches = [e for e in events if e.get('accountId') == provenance['accountId']]
        if any(e.get('fingerprint') != provenance['registryFingerprint'] for e in matches):
            warnings.append('纸上日志中存在不同批次指纹，已排除不一致记录')
        return {'inventory':[e for e in matches if e.get('fingerprint') == provenance['registryFingerprint']]}, {'inventory':coverage}

    def read(self, client_id, instance_id, *, date_from='', date_to='', status='', page=1, page_size=30,
             ids=(), export=False, revision=None):
        if not self.lock.acquire(blocking=False):
            raise ValueError('正在读取客户对照，请稍后重试')
        try:
            with self.library.connect() as db:
                return self._read(db, client_id, instance_id, date_from, date_to, status, page, page_size, ids, export, revision)
        finally:
            self.lock.release()

    def _read(self, db, device, iid, date_from, date_to, status, page, page_size, ids, export, revision):
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError('页码须大于零，每页1至100条')
        filters = dict(instance_id=iid,date_from=date_from,date_to=date_to,status=status)
        _, lower, upper = select_rows([], [{'instanceId':iid}], **filters)
        snapshot, active, context, configs = _load(db, device, iid, revision, lower, upper)
        warnings = ['离线客户记录；逐秒观察仅覆盖部分决策附近，缺测不等于未触发。独立运行的差异不能归为纯滑点。']
        if context['partial']:
            warnings.append('部分事件无可用轨迹或超出覆盖期，未用于判断')
        if any(c['comparisonEvidence'].get('decisionUs') is None for c in snapshot['orders'].values()):
            warnings.append('部分订单没有决策时间，只展示独立记录，不自动配对')
        if not active:
            warnings.append('没有可核实的实盘启用区间，不推断仅纸上订单')
        if len(context['spans']) > 1:
            warnings.append('导入时段之间有空档；仅按各包有效范围核对，不跨空档补齐')
        bundle = next(iter(snapshot['bundles'].values()))
        candle = None
        if bundle['provenance']['source'] == 't121-v1':
            from .client_candle import CandleRead
            candle = CandleRead(context['spans'],lower,upper)
            if context['warning']:
                warnings.append(context['warning'])
            else:
                candle.read(self.candle_manager,bundle['strategy']['id'],warnings)
            sources, paper_coverage = {'t121-v1':candle.events}, {'t121-v1':candle.coverage}
            context['candle'] = candle.coverage
            warnings.append('T121 结算记录按模拟成交时间减实际延迟还原决策时间，份额按扣费后本金与均价校验还原。'
                            '未保存完整逐秒盘口；场内异常不代表同方向、同秒拦截。')
        else:
            sources, paper_coverage = self._paper(snapshot,context,warnings)
        rows, instances = compare(snapshot,sources,intervals={iid:active},coverage=context['spans'])
        if candle:
            candle.annotate(rows)
        inst, = instances
        for row in rows:
            row['id'] = _id(device,iid,row['id'])  # A selection from another customer is never reusable.
        selected, lower, upper = select_rows(rows,instances,**filters)
        if export:
            selected = select_export(selected,ids)
            starts = {r['startUs'] for r in selected if r.get('startUs')}
        else:
            starts = {r[0]*ROUND for r in db.execute(f'''SELECT DISTINCT stamp/{ROUND} AS slot FROM traces
                WHERE device=? AND iid=? AND stamp>=? AND stamp<? ORDER BY slot DESC LIMIT 24''',
                (device,iid,lower or 0, upper or 2**53))}
        groups, traces = read_traces(db, device, iid, starts)
        for slot in groups.values():
            configs.update(slot.pop('configs',()))
        context['configChanged'] = len(configs)>1
        if context['configChanged']:
            warnings.append('同一实例存在不同配置版本；按各笔历史证据核对，不用当前配置反推旧金额')
        if any((row.get('live') or {}).get('amountMode') == 'principal' for row in selected):
            warnings.append('部分实盘订单按本金、纸上按含费预算；数值相同不代表实际占用相同')
        cache = {}
        deadline = time.monotonic() + 4
        timeout_note = '纸上阶段读取已达本次时间上限，未核实部分计为证据不足。请缩小日期范围。'
        conflict = {r['startUs'] for r in rows if 'strategy_hash_mismatch' in r['match']['classifications']}
        def lookup(start):
            if candle or context['warning'] or not start or start in conflict:
                return {}
            if start not in cache:
                if time.monotonic() > deadline:
                    if timeout_note not in warnings:
                        warnings.append(timeout_note)
                    return {}
                try:
                    cache[start] = paper_slot(diagnostics_path(self.directory), inst['source'], inst['paperAccountId'], start)
                except (sqlite3.Error, OSError, KeyError, TypeError, ValueError, zlib.error, AttributeError, IndexError):
                    cache[start] = {}
            return cache[start]
        stats = _stats(selected,lookup)
        wanted = {r['startUs'] for r in selected if r.get('startUs')}
        checks = {s:values.values() for (_,s),values in traces.items() if s in wanted}
        if len(wanted) <= LIMIT and wanted-starts:
            more, limited = market_checks(db, device, iid, wanted-starts)
            checks.update(more)
            if limited:
                warnings.append('历史判断达到分析限额；未读等待证据按缺测处理，可缩小日期范围。')
        analysis = analyze(rows,context['spans'],active,starts=wanted,traces=checks,trusted=not context['warning'])
        if export:
            records = build(None,self.directory,selected,[] if context['warning'] else instances,
                            evidence=(groups,traces),paper_lookup=lookup)
            payload, name = report_file(selected,records,time.time_ns()//1000,**filters)
            payload.update(summary=_summary(selected),differences=stats,marketAnalysis=analysis)
            payload['offline'] = dict(comparisonPolicy=context['comparisonPolicy'],version=context['version'], spans=context['spans'], warnings=warnings,
                                      exportedAtUs=context['exportedAtUs'],activeIntervals=active,
                                      configChanged=context['configChanged'], source='clientComparison')
            if candle:
                payload['offline']['candle'] = candle.coverage
            return payload, name.replace('paper-live-','paper-client-')
        indexed = defaultdict(list)
        for r in rows:
            if r.get('live'):
                indexed[r['startUs']].append(r)
        rounds = [explain(slot,lookup(start),strategy=inst['strategyId'],sizing=inst['sizing'],instance=iid,
                          orders=indexed[start]) for (_,start,_),slot in sorted(groups.items(),reverse=True)[:24]]
        if candle:
            for item in rounds:
                item['source'] = 't121-v1'
        total = len(selected)
        pages = max(1,math.ceil(total/page_size))
        page = min(page,pages)
        since = context['exportedAtUs']
        meta = dict(status='incomplete',readOnly=True,complete=False,refreshedAtUs=time.time_ns()//1000,
            warnings=warnings,coverage=dict(paper=paper_coverage,live=_limits(selected,'live'),cutoffUs=since,
            matchedPaper=_limits(selected,'paper'),
            overlap=_limits([r for r in selected if r.get('paper') and r.get('live')],'paper')))
        return dict(link=dict(linked=True, readOnly=True, offline=True),offline=context, instances=instances,
            meta=meta, filters=dict(instanceId=iid,status=status,**{'from':date_from,'to':date_to}),
            page=page,pageSize=page_size,total=total,totalPages=pages,rounds=rounds,roundCount=len(rounds),
            rows=_page_evidence(selected[(page-1)*page_size:page*page_size],rounds),summary=_summary(selected),
            differences=stats,marketAnalysis=analysis)
