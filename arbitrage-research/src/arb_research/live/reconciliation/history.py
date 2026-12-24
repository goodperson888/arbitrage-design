"""Bounded in-memory index of persisted V2 checks, independent of financial matching."""

from collections import defaultdict
import sqlite3
import time
import zlib

from .replay import ROUND, SECOND, _legacy, add_trace, decision, explain, new_slot, paper_slot, report_slots
from .sources import MAX_BODY, ScanLimit, _decode


def diagnostics_path(directory):
    return directory / 'execution_diagnostics' / 'diagnostics.sqlite3' if directory else None


def exported(directory, payload):
    """Explicit selection only. An anonymous report is never bound to an instance."""
    from ..candidates.inventory import REGISTRY

    if not isinstance(payload, dict) or set(payload) != {'report', 'strategyId', 'sizing'}:
        raise ValueError('需要报告、原81策略ID及金额模式')
    strategy, sizing = payload['strategyId'], payload['sizing']
    if sizing not in ('fixed', 'martin11') or not any(s['id'] == strategy for s in REGISTRY['strategies']):
        raise ValueError('请选择原81策略ID和有效金额模式')
    try:
        slots = report_slots(payload['report'])
        if len(slots) > 48:
            raise ValueError('请分次回放，每次不超过48组场次与模式')
        rows = []
        account = f'{REGISTRY["version"]}:{strategy}:{sizing}'
        for slot in slots:
            paper = paper_slot(diagnostics_path(directory), 'inventory', account, slot['startUs'])
            rows.append(explain(slot, paper, strategy=strategy, sizing=sizing))
        return dict(rounds=rows)
    except (
        KeyError,
        AttributeError,
        TypeError,
        OverflowError,
        OSError,
        sqlite3.Error,
        zlib.error,
        IndexError,
    ) as exc:
        raise ValueError('报告或纸上阶段记录不完整，无法核对') from exc


class DecisionHistory:
    """Read new rows plus a bounded older page. Never join on side alone.

    This is only used by the existing linked-database background observer.
    Queries/UI polling never read a journal or invoke the live application.
    """

    def __init__(self):
        self.edges, self.groups, self.paper = {}, {}, {}
        self.invalid = self.decoded = 0
        self.identity = None

    def _ingest(self, at, body, kind, instances):
        raw = body.get('decisionTrace')
        if raw is None and kind == 'observation':
            return
        if raw is not None and not isinstance(raw, dict):
            raise ValueError('bad trace')
        iid = (raw or {}).get('instanceId') or body.get('instanceId')
        inst = instances.get(iid)
        if not inst:
            raise ValueError('unknown instance')
        start = at // ROUND * ROUND
        if raw is not None:
            trace = decision(raw, start)
            if (
                trace['atUs'] != at
                or body.get('instanceId', iid) != iid
                or any(
                    raw.get(k) and raw[k] != inst.get(k)
                    for k in ('strategyId', 'definitionHash', 'sourceHash', 'sizing')
                )
            ):
                raise ValueError('conflicting decision evidence')
        else:
            trace = _legacy(body, at)
        mode = trace.get('mode')
        if mode not in ('live', 'observe'):
            raise ValueError('unknown mode')
        slot = self.groups.setdefault((iid, start, mode), new_slot(start, mode))
        config = (raw or {}).get('configHash')
        if config and (config != slot.setdefault('config', config) or body.get('configHash', config) != config):
            slot['conflict'] = True
        add_trace(slot, trace, observation=kind == 'observation')
        return trace

    def _page(self, db, table, instances, budget, cutoff):
        obs = table == 'observations'
        key = 'at_us' if obs else 'seq'
        edges = self.edges.setdefault(table, [None, None])
        decoded = 0
        for back in (False, True):
            low, high = edges
            if (not back and high is None) or (back and low == 0):
                continue
            op, order, bound = ('<', 'DESC', low or 2**63 - 1) if back else ('>', 'ASC', high)
            # Scan a bounded primary-key range even in an events table with no kind index.
            expr = 'length(body)<=?' if obs else "kind='ENTRY_CHECK' AND length(body)<=?"
            sql = (
                f'SELECT {key},at_us,CASE WHEN {expr} THEN body END FROM {table} '
                f'WHERE {key}{op}? AND at_us<? ORDER BY {key} {order} LIMIT 360'
            )
            count = 0
            for index, at, body in db.execute(sql, (MAX_BODY, bound, cutoff)):
                count += 1
                if body is not None:
                    try:
                        if obs and isinstance(body, bytes) and not body.startswith((b'Z', b'{')):
                            body = b'Z' + body
                        value = _decode(body, budget)
                        self._ingest(at, value, 'observation' if obs else 'event', instances)
                        decoded += 1
                    except ScanLimit:
                        return decoded
                    except (ValueError, KeyError, TypeError, AttributeError, zlib.error, RecursionError):
                        self.invalid += 1
                if high is None:
                    edges[1] = max(edges[1] or 0, index)
                edges[0 if back else 1] = index
            if back and count < 360:
                edges[0] = 0
                if edges[1] is None:
                    edges[1] = 0
        return decoded

    def read(self, path, directory, instances, orders, risks=()):
        stat = path.stat()
        identity = (path, stat.st_dev, stat.st_ino)
        if self.identity != identity:
            self.__init__()
            self.identity = identity
        by_id = {i['instanceId']: i for i in instances}
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.15)
        self.decoded = 0
        now = time.time_ns() // 1000
        cutoff = now // ROUND * ROUND
        try:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ('events', 'observations'):
                if table in tables:
                    self.decoded += self._page(db, table, by_id, [5 * 1024 * 1024], cutoff)
        finally:
            db.close()
        indexed = defaultdict(list)
        for order in orders:
            if order.get('live') and order.get('instanceId') and order.get('startUs'):
                indexed[order['instanceId'], order['startUs']].append(order)
        for risk in risks:
            group = self.groups.get((risk['instanceId'], risk['market'].get('startUs'), 'live'))
            if group and group.get('trace', {}).get('side') == risk['side']:
                group['events']['RISK_REJECTED'] = risk.get('atUs')
        # Never retain old database bodies, entire ticks or mutable paper state.
        keys = sorted(self.groups, key=lambda k: k[1], reverse=True)[:288]
        self.groups = {k: self.groups[k] for k in keys}
        self.paper = {k: v for k, v in self.paper.items() if k in self.groups}
        result, reads = [], 0
        for key in keys:
            iid, start, mode = key
            inst = by_id.get(iid)
            if not inst or start + ROUND > now:
                continue
            slot = self.groups[key]
            source, account = inst['source'], inst['paperAccountId']
            if not source or not account:
                continue
            if source == 'inventory':
                from ..candidates.inventory import FINGERPRINT, REGISTRY

                expected = f'{REGISTRY["version"]}:{inst["strategyId"]}:{inst["sizing"]}'
                if account != expected or inst['fingerprint'] != FINGERPRINT:
                    slot['conflict'] = True
            cached, expires = self.paper.get(key, ({}, 0))
            if slot.get('conflict'):
                cached = {}
            elif now > expires and reads < 8:
                cached = paper_slot(diagnostics_path(directory), source, account, start)
                self.paper[key] = cached, now + (60 if not cached or now < start + 2 * ROUND else 3600) * SECOND
                reads += 1
            candidates = indexed[iid, start]
            if cached and any(o.get('slug') and o['slug'] != cached['marketId'] for o in candidates):
                slot['conflict'] = True
                cached = {}
            result.append(
                explain(
                    slot,
                    cached,
                    strategy=inst['strategyId'],
                    sizing=inst['sizing'],
                    instance=iid,
                    orders=candidates,
                )
            )
        return result
