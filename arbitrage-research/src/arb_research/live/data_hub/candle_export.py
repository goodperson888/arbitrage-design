"""Transfer compact events and changed account snapshots, never a live SQLite file."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .common import canonical, digest, redact, within, CHUNK_BYTES
from .registry import ACCOUNT_FIELDS
from .sources import ordinary_directory


def export_candles(root,selected,cursors,profile,changes,put,check):
    folder = Path(root)
    for part in ('candidates','batches','t121-v1'):
        folder = folder/part
        if not ordinary_directory(folder): return 0
    path = folder/'paper.sqlite3'
    if not path.is_file() or path.is_symlink() or getattr(path.lstat(),'st_file_attributes',0)&0x400:
        return 0
    prefix = 'live_monitor/candidates/batches/t121-v1/'
    events = prefix+'ledger/accounts.ndjson'
    snapshots = prefix+'balances/accounts.ndjson'
    count = 0
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        state = json.loads(db.execute('SELECT body FROM checkpoint WHERE id=1').fetchone()[0])
        signature = digest([state['digest'],state['start']])
        metadata = dict(batchId='t121-v1',definitionVersion='t121-v1')
        previous = dict((k,(s,n,h)) for k,s,n,h in cursors.execute(
            'SELECT stream,signature,last_line,chain FROM cursors WHERE profile=? AND stream LIKE ?',
            (profile,prefix+'%'))) if selected['incremental'] else {}
        sig,pos,tail = previous.get(events,(signature,0,''))
        if sig!=signature or pos and digest(db.execute('SELECT * FROM events WHERE seq=?',(pos,)).fetchone())!=tail:
            raise ValueError('T121 来源变更，请核对后重新全量导出')
        raw,rows = bytearray(),0
        for row in db.execute('SELECT seq,rule,kind,at_us,body FROM events WHERE seq>? ORDER BY seq',(pos,)):
            check()
            pos,rule,kind,at,body = row
            tail = digest(row)
            if kind=='LOSS' or not within({'atUs':at},selected): continue
            event = dict(rule=rule,type=kind,atUs=at,metadata=metadata,fingerprint=state['digest'],payload=json.loads(body))
            raw.extend(canonical(dict(line=pos,value=redact(event)))+b'\n')
            rows+=1
            if len(raw)>=CHUNK_BYTES//2:
                put(events,5,'account',bytes(raw),rows)
                count+=rows
                raw,rows = bytearray(),0
        if rows:
            put(events,5,'account',bytes(raw),rows)
            count+=rows
        changes.append((profile,events,signature,pos,tail))
        if not within({'atUs':state['tick']},selected): return count
        raw,rows = bytearray(),0
        for i,(rule,body) in enumerate(db.execute('SELECT rule,body FROM balances ORDER BY rule')):
            check()
            account = json.loads(body)
            summary = {k:account[k] for k in ACCOUNT_FIELDS if k in account}
            if account.get('entry'): summary['openEntry']=account['entry']
            checksum = digest(summary)
            key = snapshots+'/'+rule
            if previous.get(key)==(signature,0,checksum): continue
            event = dict(type='SNAPSHOT',atUs=state['tick'],metadata=metadata,fingerprint=state['digest'],account=summary)
            raw.extend(canonical(dict(line=state['tick']*1000+i,value=redact(event)))+b'\n')
            rows+=1
            changes.append((profile,key,signature,0,checksum))
            if len(raw)>=CHUNK_BYTES//2:
                put(snapshots,5,'account',bytes(raw),rows)
                count+=rows
                raw,rows = bytearray(),0
        if rows: put(snapshots,5,'account',bytes(raw),rows)
        return count+rows
