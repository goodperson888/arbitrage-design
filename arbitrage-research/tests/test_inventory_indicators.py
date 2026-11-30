"""Live incremental features must agree with the frozen historical kernels."""
import asyncio
from copy import deepcopy
import math

import httpx
import pytest

from arb_research.features import candles, ema, supertrend
from arb_research.live.candidates.inventory_indicators import InventoryIndicators, Trend
from arb_research.live.candidates.inventory_signals import direction, row_at
from arb_research.live.candidates.inventory import REGISTRY
from arb_research.live.candidates.indicators import MINUTE


def bars(count=1800):
    rows, close = [], 10000.
    for i in range(count):
        opening = close
        close += 8 * math.sin(i / 9) + 4 * math.cos(i / 17)
        if 960 <= i < 975:
            continue
        rows.append(dict(open_us=i * MINUTE, end_us=(i + 1) * MINUTE,
                         open=opening, high=max(opening, close) + 3,
                         low=min(opening, close) - 2, close=close))
    return rows


def live(b):
    return {('openUs' if k == 'open_us' else 'endUs' if k == 'end_us' else k): v for k, v in b.items()}


@pytest.mark.parametrize('timeframe', [1, 5, 15])
@pytest.mark.parametrize('factor', [1.5, 2., 3.])
def test_incremental_supertrend_matches_frozen_kernel_with_gap(timeframe, factor):
    data, _ = candles.aggregate_bars(bars(), timeframe)
    expected = supertrend.build_supertrend(data, timeframe, 14, factor)[1]
    incremental = Trend(14, factor)
    for b, old in zip(data, expected):
        row = incremental.push(live(b))
        assert row == {key: old[key] for key in row}


def test_complete_utc_aggregation_ema_restart_and_availability(tmp_path):
    rows = bars(2700)
    path = tmp_path / 'features.json'
    hub = InventoryIndicators(path)
    for b in rows[:1300]:
        hub.accept_bar(live(b), b['end_us'] + 2_000_000)
    hub.checkpoint()
    resumed = InventoryIndicators(path)
    for b in rows[1300:]:
        hub.accept_bar(live(b), b['end_us'] + 2_000_000)
        resumed.accept_bar(live(b), b['end_us'] + 2_000_000)
    assert hub.snapshot()['rows'] == resumed.snapshot()['rows']
    for tf in (1, 5, 15):
        full, _ = candles.aggregate_bars(rows, tf)
        old = supertrend.build_supertrend(full, tf)[1][-3:]
        actual = hub.rows[f'{tf}:14:3']
        assert len(actual) == len(old)
        for a, b in zip(actual, old):
            assert {k: a[k] for k in ('barEndUs', 'atr', 'direction', 'flip')} == {k: b[k] for k in ('barEndUs', 'atr', 'direction', 'flip')}
    for tf in (15, 60):
        full, _ = ema.aggregate_bars(rows, tf)
        old = ema.build_ema(full, tf)[1][-3:]
        for a, b in zip(hub.ema[str(tf)], old):
            assert a['value'] == pytest.approx(b['ema'])
            assert a['direction'] == b['E'] and a['barEndUs'] == b['barEndUs']
            assert row_at([a], a['barEndUs'] + 1_000_000) is None  # Received two seconds late.
            assert row_at([a], a['barEndUs'] + 2_000_000) == a
            assert row_at([a], a['barEndUs'] + tf * MINUTE) is None


def test_old_frame_cannot_be_used_before_receipt_or_after_expiry():
    row = dict(barEndUs=MINUTE, receivedUs=MINUTE + 3_000_000, timeframe=1)
    assert row_at([row], MINUTE + 2_000_000) is None
    assert row_at([row], MINUTE + 3_000_000) == row
    assert row_at([row], 2 * MINUTE) is None


def test_rest_prefix_warms_cold_frame_even_if_ws_already_provided_new_bar(tmp_path, monkeypatch):
    import arb_research.live.candidates.inventory_indicators as module
    hub = InventoryIndicators(tmp_path / 'indicators.json')
    # An early WS aggregation is not a valid substitute for an ATR/EMA prefix.
    latest_end = 480 * 60 * MINUTE
    hub._push(5, dict(openUs=latest_end - 5 * MINUTE, endUs=latest_end,
                     open=100., high=102., low=98., close=101.), latest_end)
    calls = []
    def handler(request):
        tf = {'5m': 5, '15m': 15, '1h': 60}[request.url.params['interval']]
        calls.append(tf)
        result = []
        for i in range(480):
            start = i * tf * MINUTE
            close = 100 + math.sin(i / 5) * 20
            result.append([start // 1000, close, close + 3, close - 3, close + 1])
        return httpx.Response(200, json=result)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: real_client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(module, 'clock_us', lambda: latest_end)
    asyncio.run(hub.warmup(None))
    assert calls == [5, 15, 60] and hub.warm_frames == {5, 15, 60}
    assert hub.status == 'live' and hub.rows['5:14:3'][-1]['atr'] is not None
    assert hub.ema['60'][-1]['value'] is not None
    assert InventoryIndicators(hub.path).warm_frames == hub.warm_frames


def test_direction_modes_share_causal_features_with_distinct_parameters():
    at = 601 * MINUTE + 2_000_000
    m = dict(startUs=600 * MINUTE, endUs=605 * MINUTE)
    f = dict(spot=dict(price=101., sourceUs=at, receivedUs=at), opens={str(m['startUs']): dict(price=100., receivedUs=m['startUs'])})
    data = dict(rows={})
    for tf in (1, 5, 15):
        for period in (10, 14):
            for factor in (1.5, 2., 3.):
                end = at // (tf * MINUTE) * tf * MINUTE
                data['rows'][f'{tf}:{period}:{factor:g}'] = [dict(barEndUs=end, receivedUs=end, timeframe=tf, atr=.1, direction='UP', flip='UP')]
    for s in REGISTRY['strategies']:
        if s['mode'] not in ('window', 'engulfing', 'A7'):
            assert direction(s, m, f, data, at, [])[0] == 'UP', s['id']
    # A5/A6 must be distance thresholds, not direction-flip filters.
    for rows in data['rows'].values():
        rows[0]['direction'] = rows[0]['flip'] = 'DOWN'
    s = next(r for r in REGISTRY['strategies'] if r['id'] == 'T073_A6_NONE')
    assert direction(s, m, f, data, at, [])[0] == 'UP'
