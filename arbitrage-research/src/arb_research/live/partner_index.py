"""Disposable cross-batch projection. No hooks on the order or feed paths."""
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .candidates.candle_signals import BATCH


def open_index(path):
    db = sqlite3.connect(path, timeout=2)
    db.executescript('''
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS cursors(source TEXT PRIMARY KEY, identity TEXT, pos INTEGER, tail TEXT);
        CREATE TABLE IF NOT EXISTS owners(id INTEGER PRIMARY KEY, name TEXT UNIQUE, start INTEGER, stop INTEGER, gaps INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS markets(id INTEGER PRIMARY KEY, name TEXT UNIQUE, winner TEXT);
        CREATE TABLE IF NOT EXISTS fills(owner INTEGER, market INTEGER, entered INTEGER, side TEXT,
          level INTEGER, cost TEXT, released INTEGER, pnl TEXT, PRIMARY KEY(owner,market)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS entries ON fills(owner,entered);
        CREATE TABLE IF NOT EXISTS dirty(uid INTEGER PRIMARY KEY);
        CREATE TRIGGER IF NOT EXISTS added AFTER INSERT ON fills BEGIN INSERT OR IGNORE INTO dirty VALUES(new.owner); END;
        CREATE TRIGGER IF NOT EXISTS settled AFTER UPDATE ON fills BEGIN INSERT OR IGNORE INTO dirty VALUES(new.owner); END;
        CREATE TRIGGER IF NOT EXISTS changed AFTER UPDATE ON owners BEGIN INSERT OR IGNORE INTO dirty VALUES(new.id); END;
        CREATE TRIGGER IF NOT EXISTS created AFTER INSERT ON owners BEGIN INSERT OR IGNORE INTO dirty VALUES(new.id); END;
    ''')
    return db


def owner(db, key, start):
    row = db.execute('SELECT id FROM owners WHERE name=?',(key,)).fetchone()
    if row:
        return row[0]
    return db.execute('INSERT INTO owners(name,start) VALUES(?,?)',(key,start)).lastrowid


def record(db, uid, market, side, at, level, cost, release=None, pnl=None, winner=None):
    if not market or side not in ('UP','DOWN') or not 1<=level<=11:
        raise ValueError('成交方向、市场或档位无效')
    row = db.execute('SELECT id,winner FROM markets WHERE name=?',(market,)).fetchone()
    if row is None:
        mid = db.execute('INSERT INTO markets(name,winner) VALUES(?,?)',(market,winner)).lastrowid
    else:
        mid, prior = row
        if winner and prior and winner!=prior:
            raise ValueError('同场结算结果冲突')
        if winner and not prior:
            db.execute('UPDATE markets SET winner=? WHERE id=?',(winner,mid))
    if at is not None:
        db.execute('INSERT INTO fills VALUES(?,?,?,?,?,?,?,?)',(uid,mid,at,side,level,cost,release,pnl))
    elif db.execute('UPDATE fills SET released=?, pnl=? WHERE owner=? AND market=? AND side=? AND released IS NULL',
                    (release,pnl,uid,mid,side)).rowcount!=1:
        raise ValueError('缺少原始成交或重复结算')


def ingest(db, source, row):
    a = row.get('account')
    if not a or a.get('sizing')!='martin11':
        return
    kind, at = row['type'],row['atUs']
    if kind not in ('ACCOUNT_STARTED','SETTLED','FILLED','DATA_GAP','FAILURE_STOP','BANKROLL_STOP'):
        return
    uid = owner(db,source+'/'+a['rule'],a.get('startedUs',at))
    if kind=='FILLED':
        record(db,uid,row['marketId'],row['side'],a['position']['executionUs'],a.get('step',0)+1,row['cost'])
    elif kind=='SETTLED':
        record(db,uid,row['marketId'],row['side'],None,1,None,at,row['pnl'],row['winner'])
    elif kind=='DATA_GAP':
        db.execute('UPDATE owners SET gaps=gaps+1 WHERE id=?',(uid,))
    if a.get('stopped'):
        db.execute('UPDATE owners SET stop=coalesce(stop,?) WHERE id=?',(at,uid))


def sync_journal(db, config, progress):
    path, source = Path(config['journal']), config['source']
    previous = db.execute('SELECT identity,pos,tail FROM cursors WHERE source=?',(source,)).fetchone()
    if not path.exists() and not previous:
        return
    stat = path.stat()
    ident = f"{stat.st_dev}/{stat.st_ino}/{config['fingerprint']}"
    def tail(file, pos):
        file.seek(max(0,pos-1024))
        return hashlib.sha256(file.read(min(pos,1024))).hexdigest()
    with path.open('rb') as file:
        pos = previous[1] if previous else 0
        if previous and (previous[0]!=ident or stat.st_size<pos or previous[2]!=tail(file,pos)):
            raise ValueError(f'{source} 账本被替换或截断，需核对后重建搭档索引')
        while pos<stat.st_size:
            progress(source,pos,stat.st_size)
            end = min(pos+1024*1024,stat.st_size)
            with db:
                while pos<end:
                    raw = file.readline(16*1024*1024)
                    if not raw.endswith(b'\n') or pos+len(raw)>stat.st_size:
                        if len(raw)>=16*1024*1024:
                            raise ValueError('账本单行过大')
                        end = -1
                        break
                    pos += len(raw)
                    if b'"account"' not in raw or b'"martin11"' not in raw:
                        continue
                    row = json.loads(raw)
                    if row.get('fingerprint')!=config['fingerprint']:
                        raise ValueError(f'{source} 规则指纹冲突')
                    ingest(db,source,row)
                db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?,?,?)',(source,ident,pos,tail(file,pos)))
            if end<0:
                break


def sync_candles(db, engine, progress):
    with closing(sqlite3.connect(engine.path.resolve().as_uri()+'?mode=ro',uri=True)) as src:
        state = json.loads(src.execute('SELECT body FROM checkpoint WHERE id=1').fetchone()[0])
        ident = str(state['start'])+'/'+state['digest']
        previous = db.execute('SELECT identity,pos FROM cursors WHERE source=?',(BATCH,)).fetchone()
        last = src.execute('SELECT coalesce(max(seq),0) FROM events').fetchone()[0]
        pos = previous[1] if previous else 0
        if state['digest']!=engine.fingerprint or (previous and previous[0]!=ident) or last<pos:
            raise ValueError('爆量与锥形账本发生变化，需核对搭档索引')
        while pos<last:
            progress(BATCH,pos,last)
            rows = src.execute('SELECT seq,rule,kind,at_us,body FROM events WHERE seq>? AND seq<=? ORDER BY seq LIMIT 1000',
                               (pos,last)).fetchall()
            if not rows:
                raise ValueError('缺少爆量与锥形记录')
            with db:
                for pos,rule,kind,at,body in rows:
                    if kind=='LOSS':
                        continue
                    event = json.loads(body)
                    uid = owner(db,BATCH+'/'+rule,state['start'])
                    if kind=='SETTLED':
                        record(db,uid,event['marketId'],event['side'],event['at'],event['level'],event['cost'],at,event['pnl'],event['winner'])
                    elif event.get('kind')=='DATA_GAP':
                        db.execute('UPDATE owners SET gaps=gaps+1 WHERE id=?',(uid,))
                    elif event.get('kind') in ('BANKROLL_STOP','FAILURE_STOP'):
                        db.execute('UPDATE owners SET stop=coalesce(stop,?) WHERE id=?',(at,uid))
                db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?,?,?)',(BATCH,ident,pos,''))
