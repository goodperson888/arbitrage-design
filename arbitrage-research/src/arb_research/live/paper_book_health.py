"""Bounded stream recovery and full-book validation. Never re-date WS levels."""
from decimal import Decimal as D
from email.utils import parsedate_to_datetime
import re

from ..execution.venue_fok import SHARE_DECIMALS, number


class StreamDelay:
    """Reconnect only on a sustained stream of *advancing* late deltas."""
    def __init__(self):
        self.windows = {}
        self.cooldown = 0
        self.last = None
        self.count = 0
        self.initial_retry = 0

    def missing_initial(self, started, mono, received_us):
        # Only for a subscribed connection still waiting for a full book.
        # A quiet, initialized market does not qualify.
        if mono-started < 10 or mono < self.initial_retry:
            return False
        self.initial_retry = mono+60
        self.count += 1
        self.last = dict(atUs=received_us, reason='未收到完整初始盘口',
                         durationMs=round((mono-started)*1000), count=self.count)
        return True

    def observe(self, token, source_us, received_us, mono, synced):
        lag = received_us - source_us
        if not synced or not source_us or lag < 3_000_000 or mono < self.cooldown:
            self.windows.pop(token, None)
            return False
        start, prev, source, received, count, severe, streak = self.windows.get(
            token, (mono, mono, 0, received_us, 0, mono, 0))
        if source_us == source:
            return False
        if (source_us < source or not 0 <= mono-prev <= 2 or
                abs((mono-prev)*1_000_000 - (received_us-received)) > 100_000):
            start, count, streak = mono, 0, 0
        # A burst of distinct, severely delayed versions is stronger evidence
        # than a quiet book. Keep the existing cooldown across reconnects.
        if not streak or lag < 5_000_000:
            severe, streak = mono, 0
        streak += int(lag >= 5_000_000)
        self.windows[token] = start, mono, source_us, received_us, count+1, severe, streak
        fast = streak >= 16 and mono-severe >= 2
        if not fast and (mono-start < 6 or count+1 < 8):
            return False
        self.windows.clear()
        self.cooldown = mono+90
        self.count += 1
        self.last = dict(atUs=received_us, reason='盘口来源持续落后', lagMs=round(lag/1000, 2), durationMs=round((mono-start)*1000),
                         updates=count+1, count=self.count, fast=fast)
        return True


def verify_book(raw, headers, *, market, side, before, after):
    """The original diagnostic requires both date and version to be fresh."""
    return validate_snapshot(raw, headers, market=market, side=side, before=before, after=after,
                             require_recent_version=True)[0]


def validate_snapshot(raw, headers, *, market, side, before, after, require_recent_version):
    if not before['synced'] or not after['synced']:
        raise ValueError('校时未就绪')
    if before['connection'] != after['connection'] or before['market'] != after['market'] or after['market'] != market['marketId']:
        raise ValueError('请求期间切场或切换连接')
    elapsed = after['monoUs'] - before['monoUs']
    at = after['atUs']
    if not 0 <= elapsed <= 1_000_000 or abs(at-before['atUs']-elapsed) > 50_000:
        raise ValueError('往返超时或时钟跳变')
    headers = {k.lower(): v for k, v in headers.items()}
    if (headers.get('age', '0') != '0' or headers.get('cf-cache-status', 'DYNAMIC').upper() not in
            {'MISS', 'DYNAMIC', 'BYPASS', 'EXPIRED', 'REVALIDATED'} or
            re.search('HIT|STALE|UPDATING', headers.get('x-cache', ''), re.I)):
        raise ValueError('缓存证据不可信')
    try:
        date = parsedate_to_datetime(headers['date'])
        if date.tzinfo is None:
            raise ValueError
        date_us = int(date.timestamp())*1_000_000
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ValueError('缺少有效服务端时间') from None
    tolerance = min(500_000, max(0, after['uncertaintyUs']))
    if date_us > at+tolerance or date_us+1_000_000 < before['atUs']-tolerance:
        raise ValueError('服务端时间不在请求区间')
    if not isinstance(raw, dict) or raw.get('asset_id') != market['tokenByOutcome'][side] or raw.get('market') != market['conditionId']:
        raise ValueError('市场或Token不符')
    stamp = raw.get('timestamp')
    if not isinstance(stamp, str) or not re.fullmatch('[0-9]{13}', stamp):
        raise ValueError('缺少有效快照版本时间')
    source = int(stamp)*1000
    if source > at+tolerance or (require_recent_version and at-source > 2_000_000):
        raise ValueError('快照版本超前或超过2秒')
    if source < after['watermark'] or (source == after['watermark'] and before['sequence'] != after['sequence']):
        raise ValueError('推送较新或同毫秒竞态')
    if not isinstance(raw.get('hash'), str) or not re.fullmatch(r'(?:0x)?[0-9a-fA-F]{16,128}', raw['hash']):
        raise ValueError('缺少快照版本哈希')
    tick = number(raw.get('tick_size'))
    if tick not in SHARE_DECIMALS:
        raise ValueError('未知价格步长')
    minimum = number(raw.get('min_order_size'), minimum='.000001')
    levels = {}
    for key in ('asks', 'bids'):
        if not isinstance(raw.get(key), list) or len(raw[key]) > 10000:
            raise ValueError('缺少完整买卖盘')
        levels[key] = {}
        for row in raw[key]:
            if not isinstance(row, dict):
                raise ValueError('档位格式错误')
            price = number(row.get('price'), minimum=tick, maximum=1-tick)
            if price % tick or price in levels[key]:
                raise ValueError('档位重复或不符合步长')
            levels[key][price] = number(row.get('size'), minimum='.00000001')
    ask = min(levels['asks'], default=None)
    if ask is not None and max(levels['bids'], default=D(0)) >= ask:
        raise ValueError('交叉盘口')
    return dict(policy='paper-rest-shadow-v1', marketId=market['marketId'], side=side, atUs=at,
                sourceUs=source, dateUs=date_us, rttMs=round(elapsed/1000, 2), hash=raw['hash'],
                tick=str(tick), minShares=str(minimum), ask=None if ask is None else str(ask),
                wsSourceUs=after['sourceUs'], wsAsk=after['ask'],
                status='核验通过' if after['sourceUs'] else '核验通过，推送缺失'), levels
