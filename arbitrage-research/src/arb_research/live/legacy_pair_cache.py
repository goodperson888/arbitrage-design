"""Explicit, two-step retirement of the old exhaustive pair indexes only."""
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time

from .analysis_index import AnalysisIndex, checked


def _identity(path):
    for folder in reversed(path.parents):
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('目录重定向')
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('文件类型异常')
    for suffix in ('-wal', '-shm', '-journal'):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise ValueError('存在辅助文件')
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


class LegacyPairCache:
    def __init__(self, directory, sources):
        self.root = Path(directory).absolute() if directory else None
        self.sources = sources
        self.lock = threading.Lock()
        self.preview = None

    def _scan(self):
        files, skipped = {}, 0
        if not self.root:
            return files, skipped
        for config in self.sources:
            source = config['source']
            folder = Path('inventory-v1') if source == 'inventory' else Path('batches') / source
            journal = Path(config['journal']).absolute()
            if (Path(source).name != source or source in ('.', '..') or
                    journal != self.root / 'candidates' / folder / 'accounts.ndjson'):
                continue
            path = journal.with_name('analysis-accounts-combinations-v2.sqlite3')
            try:
                identity = _identity(path)
                expected = AnalysisIndex(journal, 'combinations', dict(version='combinations-index-2',
                    definitions=list(config['definitions']), fingerprint=config['fingerprint']))
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True, timeout=0)) as db:
                    row = db.execute('SELECT body,digest FROM metadata WHERE id=1 AND length(body)<1048576').fetchone()
                    header = checked(*row) if row else {}
                if (header.get('model') != expected.model or header.get('layout', {}).get('pairs') != 'mapping'
                        or identity != _identity(path)):
                    raise ValueError('非匹配的旧版组合缓存')
                files[path] = identity
            except FileNotFoundError:
                continue
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                skipped += 1
        return files, skipped

    def request(self, body):
        with self.lock:
            if body == {'action': 'preview'}:
                files, skipped = self._scan()
                token = secrets.token_hex(24) if files else None
                self.preview = (token, time.monotonic() + 120, files) if files else None
                return dict(token=token, skipped=skipped, files=[
                    dict(name=p.relative_to(self.root).as_posix(), bytes=v[-1]) for p, v in files.items()])
            if not isinstance(body, dict) or set(body) != {'confirm'} or not isinstance(body['confirm'], str):
                raise ValueError('仅允许预览或确认清理旧组合缓存')
            if not self.preview or self.preview[0] != body['confirm']:
                raise RuntimeError('请重新预览旧组合缓存')
            (_, deadline, files), self.preview = self.preview, None
            if time.monotonic() >= deadline or self._scan()[0] != files:
                raise RuntimeError('预览过期或缓存已变化，请重新预览')
            removed = 0
            for path, identity in files.items():
                try:
                    if _identity(path) != identity:
                        raise ValueError('缓存变化')
                    path.unlink()
                    removed += 1
                except (OSError, ValueError) as exc:
                    raise RuntimeError(f'已清理 {removed} 个旧缓存，后续文件变化或被占用，已停止') from exc
            return dict(removed=removed, bytes=sum(v[-1] for v in files.values()))
