"""On-demand original-inventory evidence. Never run on the background observer."""
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import json
import re
from itertools import islice
import sqlite3
import time
import zlib

from .replay import SECOND, ROUND

MAX_LINE = 2 * 1024**2
MAX_BYTES = 64 * 1024**2
MAX_PARTS = 64
# Current writer always starts with this field. Unknown layouts take the full parser.
_AT = re.compile(rb'^\{"atUs":(\d{16}),')


def _market_ok(market, at):
    start = at // ROUND * ROUND
    return (isinstance(market, dict) and market.get('startUs') == start and market.get('endUs') == start + ROUND
            and market.get('marketId') == f'btc-updown-5m-{start // SECOND}')


def _plain(path):
    return not path.is_symlink() and not getattr(path, 'is_junction', lambda: False)()


class Samples:
    """Share one bounded scan per UTC hour across all selected accounts/markets."""

    def __init__(self, directory, seconds, *, candle=False):
        self.candle = candle
        self.rows, self.issues = {}, {}
        self.left, self.deadline = MAX_BYTES, time.monotonic() + 5
        if not directory or not seconds:
            return
        hours = defaultdict(set)
        for sec in (() if candle else seconds):
            hours[sec // 3600].add(sec)
        for hour, wanted in sorted(hours.items(), reverse=True):
            try:
                self._hour(directory, hour, wanted)
            except (OSError, EOFError, zlib.error, ValueError, TypeError, RecursionError, OverflowError):
                for sec in wanted:
                    # A second part might contain a duplicate. Don't declare a
                    # unique sample if the scan did not cover the whole hour.
                    self.rows[sec] = None
                    self.issues[sec] = '分片不完整或达到读取限额，可单场重试'
        missing = seconds - self.rows.keys()
        if missing and self.left > 0 and time.monotonic() < self.deadline:
            try:
                self._archive(directory, missing)
            except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError, OverflowError, zlib.error):
                for sec in missing:
                    self.rows.pop(sec, None)
                    self.issues.setdefault(sec, '研究帧不可读或达到限额')

    def _charge(self, n):
        self.left -= n
        if self.left < 0 or time.monotonic() > self.deadline:
            raise ValueError('limit')

    def _keep(self, sec, row):
        if sec in self.rows:
            self.rows[sec] = None
            self.issues[sec] = '同秒有多条纸上样本，未自动选取'
        else:
            self.rows[sec] = row

    def _hour(self, directory, hour, wanted):
        self._charge(0)
        utc = datetime.fromtimestamp(hour * 3600, timezone.utc)
        folder = directory
        for name in ('candidates', 'inventory-v1', 'observations', utc.strftime('%Y-%m-%d')):
            folder = folder / name
            if not _plain(folder) or not folder.is_dir():
                return
        parts = list(islice(folder.glob(utc.strftime('%H') + '.part-*.ndjson.gz'), MAX_PARTS + 1))
        if len(parts) > MAX_PARTS:
            raise ValueError('too many parts')
        for path in parts:
            if not _plain(path) or not path.is_file():
                continue
            features, feature_at, previous = {}, 0, 0
            # The writer flushes each line. An active gzip member may have no footer yet.
            with gzip.open(path, 'rb') as stream:
                while True:
                    try:
                        line = stream.readline(MAX_LINE + 1)
                    except EOFError:
                        break
                    if not line:
                        break
                    self._charge(len(line))
                    if len(line) > MAX_LINE or not line.endswith(b'\n'):
                        raise ValueError('bad line')
                    head = _AT.match(line)
                    if head and b'"features"' not in line:
                        at = int(head[1])
                        if at // SECOND not in wanted:
                            if at < previous or at // (3600 * SECOND) != hour:
                                features, feature_at = {}, 0
                            previous = at
                            continue
                    row = json.loads(line)
                    at = row.get('atUs') if isinstance(row, dict) else None
                    if type(at) is not int or at // (3600 * SECOND) != hour:
                        features, feature_at = {}, 0
                        continue
                    if at < previous:
                        features, feature_at = {}, 0
                    previous = at
                    if 'features' in row:
                        data = row['features'] if _market_ok(row.get('market'), at) else None
                        features = {'rows': data.get('rows', {})} if isinstance(data, dict) else {}
                        feature_at = at
                    sec = at // SECOND
                    if sec in wanted and _market_ok(row.get('market'), at):
                        projected = {k: row[k] for k in ('atUs', 'market', 'spot', 'anchor', 'timeSync', 'books') if k in row}
                        projected['features'] = features if feature_at <= at else {}
                        self._keep(sec, (projected, 'inventory_snapshot'))

    def _archive(self, directory, missing):
        # The ladder archive also contains delayed execution frames. Only a grid
        # capture can stand in for a missing decision sample, never a later quote.
        if self.candle:
            from ...portable_strategy.t121_bundle import FINGERPRINT
        else:
            from ..candidates.inventory import FINGERPRINT
        from ..ladder_lab.archive import FOLDER, DB
        path = directory / FOLDER / DB
        if not _plain(path.parent) or not _plain(path) or not path.is_file():
            return
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)
        try:
            db.execute('PRAGMA query_only=ON')
            db.set_progress_handler(lambda: int(time.monotonic() > self.deadline), 5000)
            sql = ('SELECT first_us,last_us,id FROM blocks WHERE last_us>=? AND first_us<? '
                   'ORDER BY id DESC LIMIT 20001')
            index = db.execute(sql, (min(missing)*SECOND, (max(missing)+1)*SECOND))
            for i, (first, last, key) in enumerate(index):
                self._charge(0)
                if i == 20000:
                    raise ValueError('block limit')
                if not 0 <= last-first <= 600*SECOND or missing.isdisjoint(range(first//SECOND, last//SECOND+1)):
                    continue
                blob = db.execute('SELECT CASE WHEN length(payload)<=? THEN payload END FROM blocks WHERE id=?',
                                  (MAX_LINE, key)).fetchone()
                if not blob or not isinstance(blob[0], bytes):
                    continue
                decoder = zlib.decompressobj()
                raw = decoder.decompress(blob[0], MAX_LINE * 4)
                self._charge(len(raw))
                if not decoder.eof:
                    continue
                for frame in json.loads(raw):
                    at = frame.get('t') if isinstance(frame, dict) else None
                    if (type(at) is int and at//SECOND in missing and frame.get('grid') is True
                            and frame.get('candle' if self.candle else 'inventory') == FINGERPRINT and _market_ok(frame.get('m'), at)):
                        row = dict(atUs=at, market=frame['m'], books=frame.get('books'), probes=frame.get('probes'))
                        if self.candle:
                            row.update(hits=frame.get('hits'), synced=frame.get('synced') is True,gap=frame.get('gap') is True)
                        self._keep(at//SECOND, (row, 'research_grid'))
        finally:
            db.close()
