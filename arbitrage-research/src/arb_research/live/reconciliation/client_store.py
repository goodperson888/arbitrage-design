"""A separate local library, never the V2 database, comparison link or paper journal."""
from collections import defaultdict
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

from .client_contract import IDENTITY, anonymous, decode, encoded
from .decision_window import inventory_spec
from .order_evidence import ADDED_RISK, LOCAL, RISK_REASONS
from .replay import ROUND, add_trace, new_slot
from .follow import TIMES, context
from .trace_evidence import merge_trace, enrich

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS clients(device TEXT PRIMARY KEY, alias TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS imports(device TEXT, digest TEXT, PRIMARY KEY(device,digest));
CREATE TABLE IF NOT EXISTS profiles(device TEXT,iid TEXT,info TEXT,exported INTEGER,PRIMARY KEY(device,iid));
CREATE TABLE IF NOT EXISTS spans(device TEXT,iid TEXT,a INTEGER,b INTEGER,exported INTEGER,active TEXT,
 version TEXT,omitted INTEGER,config TEXT,PRIMARY KEY(device,iid,a,b));
CREATE TABLE IF NOT EXISTS orders(device TEXT,iid TEXT,oid TEXT,stamp INTEGER,exported INTEGER,body TEXT,
 PRIMARY KEY(device,oid));
CREATE INDEX IF NOT EXISTS order_range ON orders(device,iid,stamp);
CREATE TABLE IF NOT EXISTS ownership(device TEXT,kind TEXT,entity TEXT,oid TEXT,
 PRIMARY KEY(device,kind,entity));
CREATE TABLE IF NOT EXISTS events(device TEXT,iid TEXT,seq INTEGER,stamp INTEGER,body TEXT,PRIMARY KEY(device,seq));
CREATE INDEX IF NOT EXISTS event_range ON events(device,iid,stamp);
CREATE TABLE IF NOT EXISTS configs(device TEXT, iid TEXT, config TEXT, PRIMARY KEY(device,iid,config));
CREATE TABLE IF NOT EXISTS traces(device TEXT,iid TEXT,stamp INTEGER,mode TEXT,stage TEXT,side TEXT,
 observation INTEGER,body TEXT,PRIMARY KEY(device,iid,stamp,mode,stage,side));
'''


def alias_text(text):
    if not isinstance(text, str) or len(text.strip()) > 40 or not text.isprintable() and text:
        raise ValueError('客户别名限40个可见字符')
    return text.strip()


@lru_cache(maxsize=162)
def _local_hashes(strategy_id, sizing):
    # contentHash includes the time of export: stable only within the original
    # package, not between independently generated copies of the same strategy.
    from ..strategy_export import export_strategy
    local = export_strategy({}, 'inventory', strategy_id, sizing)[0]
    return local['definitionHash'], local['runtime']['sourceHash']


def supported(info):
    bundle = info['bundle']
    origin = bundle['provenance']
    if origin['source'] == 't121-v1':
        from .client_candle import check_bundle
        return check_bundle(bundle)
    inst = dict(strategyId=bundle['strategy']['id'], sizing=bundle['sizing']['mode'],
                source=origin['source'], fingerprint=origin.get('registryFingerprint'), paperAccountId=origin['accountId'])
    if not inventory_spec(inst):
        return '账户、策略来源或批次指纹无法核对，仅展示客户记录（支持原81及 T121）'
    if (bundle.get('definitionHash'), bundle['runtime'].get('sourceHash')) != _local_hashes(
            inst['strategyId'], inst['sizing']):
        return '策略定义或核心指纹不符或缺失，不与纸上账户配对'
    return ''


def _combine_context(left, right):
    if 'comparisonContext' in left or 'comparisonContext' in right:
        info = enrich(context(left.get('comparisonContext')),context(right.get('comparisonContext')))
        left['comparisonContext'] = right['comparisonContext'] = info


def _save_order(db, device, key, item, exported):
    order = item['order']
    iid, at = order['instanceId'], order['comparisonEvidence'].get('decisionUs')
    stamp = at or order['market']['startUs']
    old = db.execute('SELECT iid,stamp,exported,body FROM orders WHERE device=? AND oid=?', (device,key)).fetchone()
    body = encoded(item)
    if old:
        previous = json.loads(old[3])
        prev = previous['order']
        if old[2] < exported:
            # Later settlement packages may start after the previous market.
            # Keep the immutable decision context from the broader export.
            before = prev.get('comparisonContext',{}).get('follow')
            if before:
                ctx = order.setdefault('comparisonContext',{})
                ctx['follow'] = enrich(before,ctx.get('follow',{}))
                body = encoded(item)
        if old[2] == exported and old[3] != body:
            _combine_context(prev,order)
            _combine_context(prev['comparisonEvidence'], order['comparisonEvidence'])
            for pid in previous['positions'].keys() & item['positions'].keys():
                left, right = previous['positions'][pid], item['positions'][pid]
                for name in TIMES:
                    if name in left or name in right:
                        left.setdefault(name,right.get(name))
                        right.setdefault(name,left[name])
            body = encoded(item)
        old_id = prev.get('decisionId') or prev['comparisonEvidence'].get('decisionId')
        new_id = order.get('decisionId') or order['comparisonEvidence'].get('decisionId')
        if (old_id and new_id and old_id != new_id) or (old[:2] != (iid,stamp) or prev['side'] != order['side'] or prev['market'] != order['market'] or
                old[2] == exported and encoded(previous) != body):
            raise ValueError(IDENTITY)
        if old[2] > exported or (old[2] == exported and old[3] == body):
            return 'unchanged'
    # A masked fill/position may recur in later snapshots, never under a different
    # order, even when the conflicting order is outside the current query date.
    for kind in ('fills', 'positions'):
        for entity in item[kind]:
            owner = (device, kind, entity)
            if not db.execute('INSERT OR IGNORE INTO ownership VALUES(?,?,?,?)', (*owner, key)).rowcount:
                if db.execute('SELECT oid FROM ownership WHERE device=? AND kind=? AND entity=?', owner).fetchone()[0] != key:
                    raise ValueError('成交或持仓归属冲突，未保存此包')
    # The complete aggregate (including fills and positions) replaces its previous version.
    db.execute('INSERT OR REPLACE INTO orders VALUES(?,?,?,?,?,?)', (device,iid,key,stamp,exported,body))
    return 'updated' if old and old[3] != body else 'unchanged' if old else 'added'


def _merge_event(old, new):
    if old['type'] == new['type'] == 'ATTEMPT':
        _combine_context(old['details']['account']['pending'],new['details']['account']['pending'])
        if encoded(old) == encoded(new):
            return encoded(old)
    # A previous importer may have discarded v0.3.4 risk labels. Never
    # replace a different event, change an existing reason, or undo enrichment.
    if old['type'] in (*LOCAL, 'RISK_REJECTED'):
        for key in ('reasonEvidence','riskStatus'):
            for original, other in ((old,new),(new,old)):
                if key in original['details']:
                    other['details'].setdefault(key,original['details'][key])
        left, right = old['details'].pop('reasons', []), new['details'].pop('reasons', [])
        if encoded(old) == encoded(new):
            if left == right:
                old['details']['reasons'] = left
                return encoded(old)
            for short, full in ((left, right), (right, left)):
                previous = [s for s in full if s not in RISK_REASONS]
                if short == previous or short == previous[:5] or short == [r for r in full if r not in ADDED_RISK]:
                    old['details']['reasons'] = full
                    return encoded(old)
    raise ValueError('同一设备事件序号冲突，未保存此包')


def _store(db, packet, alias):
    dev, exported = packet['device'], packet['exported']
    digest = hashlib.sha256(encoded(packet).encode()).hexdigest()
    preferred = next((v['order']['instanceId'] for v in packet['orders'].values()),next(iter(packet['profiles'])))
    result = dict(clientId=dev, instanceId=preferred, instances=len(packet['profiles']),
                  added=0, updated=0, unchanged=0, duplicate=False, omitted=packet['omitted'])
    db.execute('INSERT OR IGNORE INTO clients VALUES(?,?,0)', (dev, alias))
    if alias:
        db.execute('UPDATE clients SET alias=? WHERE device=?', (alias,dev))
    if not db.execute('INSERT OR IGNORE INTO imports VALUES(?,?)', (dev,digest)).rowcount:
        return dict(result, duplicate=True, unchanged=len(packet['orders']))
    for iid, info in packet['profiles'].items():
        # Keep the optional package policy with the local profile so reports
        # can explain runtime differences after the import file is gone.
        info = dict(info, comparisonPolicy=packet.get('comparisonPolicy',
                         dict(version=1, allowDifferentRuntimeConfig=False)))
        key = dev, iid
        before = db.execute('SELECT info FROM profiles WHERE device=? AND iid=?', key).fetchone()
        if before:
            old = json.loads(before[0])
            if (old['bundle'] != info['bundle'] or any(old['instance'][k] != info['instance'][k]
                    for k in ('id','contentHash','createdUs'))):
                raise ValueError(IDENTITY)
        db.execute('''INSERT INTO profiles VALUES(?,?,?,?) ON CONFLICT(device,iid) DO UPDATE SET
            info=excluded.info,exported=excluded.exported WHERE excluded.exported>profiles.exported''',
            (*key,encoded(info),exported))
        db.execute('''INSERT INTO spans VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(device,iid,a,b) DO UPDATE SET
            exported=excluded.exported,active=excluded.active,version=excluded.version,omitted=excluded.omitted,config=excluded.config
            WHERE excluded.exported>spans.exported''', (*key,packet['start'],packet['end'],exported,
                encoded(packet['intervals'].get(iid, [])),packet['version'],packet['omitted'],info['instance'].get('configHash')))
    configs = {(iid,v['instance'].get('configHash')) for iid,v in packet['profiles'].items()}
    configs.update((v['order']['instanceId'], v['order']['comparisonEvidence'].get('configHash'))
                   for v in packet['orders'].values())
    configs.update((v['iid'],v['trace'].get('configHash')) for v in packet['traces'])
    db.executemany('INSERT OR IGNORE INTO configs VALUES(?,?,?)',((dev,i,c) for i,c in configs if c))
    for key, order in packet['orders'].items():
        result[_save_order(db, dev, key, order, exported)] += 1
    for event in packet['events']:
        iid, seq, body = event['details']['instanceId'], event['seq'], encoded(event)
        if not db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)',(dev,iid,seq,event['atUs'],body)).rowcount:
            old = db.execute('SELECT body FROM events WHERE device=? AND seq=?',(dev,seq)).fetchone()[0]
            if old != body:
                merged = _merge_event(json.loads(old), json.loads(body))
                if merged != old:
                    db.execute('UPDATE events SET body=? WHERE device=? AND seq=?', (merged,dev,seq))
    for entry in packet['traces']:
        t = entry['trace']
        key = dev,entry['iid'],t['atUs'],t['mode'],t['stage'],t.get('side','')
        if not db.execute('''INSERT INTO traces VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET
                observation=max(traces.observation,excluded.observation) WHERE traces.body=excluded.body''',
                (*key,entry['observation'],encoded(t))).rowcount:
            where = 'device=? AND iid=? AND stamp=? AND mode=? AND stage=? AND side=?'
            old = json.loads(db.execute('SELECT body FROM traces WHERE '+where, key).fetchone()[0])
            merged = merge_trace(old, t)
            db.execute('UPDATE traces SET body=?,observation=max(observation,?) WHERE '+where,
                       (encoded(merged),entry['observation'],*key))
    db.execute('UPDATE clients SET revision=revision+1 WHERE device=?', (dev,))
    return result


class Library:
    def __init__(self, directory):
        self.path = Path(directory).resolve() / 'comparison' / 'client-comparison-v1.sqlite3' if directory else None
        self.writer = threading.Lock()

    @contextmanager
    def connect(self, write=False):
        p = self.path
        if not p or any(x.is_symlink() or getattr(x,'is_junction',lambda:False)() for x in (p,p.parent)):
            raise ValueError('客户对照库需要独立的本机数据目录')
        if write:
            p.parent.mkdir(parents=True, exist_ok=True)
        elif not p.is_file():
            raise ValueError('尚无已保存的客户对照包')
        db = sqlite3.connect(p.as_uri()+('?mode=rwc' if write else '?mode=ro'), uri=True, timeout=1)
        try:
            db.execute('PRAGMA trusted_schema=OFF')
            if write:
                db.executescript(_SCHEMA)
            else:
                db.execute('PRAGMA query_only=ON')
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
        finally:
            db.close()

    def ingest(self, raw, alias=''):
        if not self.writer.acquire(blocking=False):
            raise ValueError('正在保存对照包，请稍后重试')
        try:
            packet = decode(raw)
            with self.connect(True) as db:
                return _store(db, packet, alias_text(alias))
        finally:
            self.writer.release()

    def rename(self, client, alias):
        with self.writer, self.connect(True) as db:
            if not db.execute('UPDATE clients SET alias=? WHERE device=?',(alias_text(alias),anonymous(client))).rowcount:
                raise ValueError('客户不存在')
        return dict(saved=True)

    def catalog(self):
        clients = {}
        if not self.path or not self.path.exists():
            return dict(clients=[])
        with self.connect() as db:
            sql = '''SELECT device,alias,revision,iid,info,min(a),max(b),max(spans.exported) FROM clients
                     JOIN profiles USING(device) JOIN spans USING(device,iid) GROUP BY device,iid ORDER BY max(spans.exported) DESC,iid'''
            for dev, alias, rev, iid, body, a, b, last in db.execute(sql):
                client = clients.setdefault(dev, dict(clientId=dev,alias=alias,revision=rev,instances=[]))
                info = json.loads(body)
                bundle = info['bundle']
                origin = bundle['provenance']
                client['instances'].append(dict(instanceId=iid,strategyId=bundle['strategy']['id'],
                    sizing=bundle['sizing']['mode'],source=origin['source'],fingerprint=origin.get('registryFingerprint'),
                    firstUs=a,endUs=b,exportedAtUs=last,warning=supported(info)))
        return dict(clients=list(clients.values()))


def read_traces(db, device, iid, starts):
    groups, traces = {}, defaultdict(dict)
    if not starts:
        return groups,traces
    budget = 32*1024**2
    sql = f'''SELECT stamp,observation,body FROM traces WHERE device=? AND iid=? AND stamp>=? AND stamp<?
              AND (stamp/{ROUND}) IN ({','.join('?' for _ in starts)}) ORDER BY stamp'''
    for at, obs, body in db.execute(sql,(device,iid,min(starts),max(starts)+ROUND,*(s//ROUND for s in starts))):
        budget -= len(body)
        if budget < 0:
            raise ValueError('决策记录过多，请缩小日期范围')
        t = json.loads(body)
        config = t.pop('configHash',None)
        start = at//ROUND*ROUND
        slot = groups.setdefault((iid,start,t['mode']),new_slot(start,t['mode']))
        if config:
            slot.setdefault('configs',set()).add(config)
        add_trace(slot,t,observation=bool(obs))
        if t['mode'] == 'live':
            values = traces[iid,start]
            if len(values) >= 900:
                raise ValueError('单场轨迹过多，无法导出')
            values[at,t['stage'],t.get('side')] = t
    return groups,traces


def market_checks(db, device, iid, starts):
    """Older markets outside the replay cards: bounded indexed reads, no books retained."""
    remaining = 8*1024**2
    checks = {}
    for start in sorted(starts,reverse=True):
        samples = []
        for (body,) in db.execute("""SELECT body FROM traces WHERE device=? AND iid=? AND stamp>=? AND stamp<?
                                    AND mode='live' ORDER BY stamp LIMIT 901""",(device,iid,start,start+ROUND)):
            remaining -= len(body)
            if remaining < 0 or len(samples) >= 900:
                return checks, True
            t = json.loads(body)
            samples.append({k:t[k] for k in ('mode','side','atUs','reasonCode','follow') if k in t})
        checks[start] = samples
    return checks, False
