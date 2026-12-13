"""Exchange constraints and public metadata, without signing or real HTTP."""
import asyncio
from decimal import Decimal as D

import httpx
import pytest

from arb_research.execution.venue_fok import (
    OrderRejected, constraints, fill_fok, legal_cap, metadata_fee, prepare, quote_budget,
)
from arb_research.live.candidates.execution_metadata import ExecutionMetadata, parse_metadata

NOW = 1_800_000_000_000_000
MARKET = dict(marketId='m', conditionId='c', tokenByOutcome=dict(UP='u', DOWN='d'))


def metadata(*, rate='.05', minimum='1', tick='.01', at=NOW):
    return parse_metadata(MARKET, dict(fd=dict(r=rate, e='1'), mts=tick),
        {side: dict(asset_id=token, market='c', min_order_size=minimum, tick_size=tick)
         for side, token in MARKET['tokenByOutcome'].items()}, at)


def rules(**kwargs):
    return constraints(metadata(**kwargs), MARKET, 'UP', NOW)


def test_real_fee_parameters_change_quote_and_are_not_flat_percent():
    a = quote_budget([['.5', '1000']], '100', '.5', rate='.07', exponent='1')
    b = quote_budget([['.5', '1000']], '100', '.5', rate='.05', exponent='1')
    assert D(b['quantity']) > D(a['quantity']) and D(b['fee']) < D(a['fee'])
    assert D(a['fee']) == D(a['quantity']) * D('.0175')
    zero = quote_budget([['.5', '1000']], '100', '.5', rate='0', exponent='1')
    assert D(zero['fee']) == 0 and D(zero['quantity']) == 200


def test_signed_quantity_is_filled_instead_of_spending_entire_budget():
    plan = prepare([['.4', '100']], '1', '.5', rules(rate='0'))
    assert plan['makerAmount'] == '1000000' and plan['takerAmount'] == '2000000'
    fill = fill_fok([['.4', '100']], plan)
    assert D(fill['quantity']) == 2 and D(fill['cost']) == D('.8')
    assert D(fill['unspentBudget']) == D('.2')


def test_v2_reviewed_one_dollar_sdk_encoding_fixture():
    plan = prepare([['.4', '1000']], '1', '.5', rules(rate='.07'))
    assert plan['quote']['quantity'] == '2.39'
    assert D(plan['quote']['principal']) == D('.956')
    assert D(plan['quote']['cost']) == D('.996152')
    assert plan['makerAmount'] == '950000' and plan['takerAmount'] == '1900000'
    fill = fill_fok([['.4', '1000']], plan)
    assert D(fill['principal']) == D('.76') and D(fill['fee']) == D('.03192')
    assert D(fill['cost']) == D('.79192')


def test_multilevel_exact_fill_price_protection_and_no_partial_result():
    plan = prepare([['.4', '1000']], '5', '.5', rules(rate='0'))
    fill = fill_fok([['.4', '4'], ['.5', '6'], ['.51', '10000']], plan)
    assert D(fill['quantity']) == 10 and D(fill['vwap']) == D('.46')
    assert D(fill['worstPrice']) == D('.5')
    with pytest.raises(OrderRejected, match='零成交') as exc:
        fill_fok([['.4', '4'], ['.5', '5'], ['.51', '10000']], plan)
    assert exc.value.code == 'fok_not_filled'
    assert plan['shares'] == '10.0000'  # Rejection never changes the signed order.


def test_full_budget_depth_without_extra_eighty_percent_headroom():
    plan = prepare([['.5', '10']], '5', '.5', rules(rate='0'))
    assert D(fill_fok([['.5', '10']], plan)['cost']) == 5
    with pytest.raises(OrderRejected) as exc:
        prepare([['.5', '9'], ['.51', '100000']], '5', '.5', rules(rate='0'))
    assert exc.value.code == 'insufficient_depth'


@pytest.mark.parametrize('tick,expected', [('.1', '.4'), ('.01', '.49'), ('.005', '.495'),
                                        ('.0025', '.4975'), ('.001', '.499'), ('.0001', '.4999')])
def test_exclusive_cap_rounds_down_for_every_supported_tick(tick, expected):
    assert legal_cap('.499999999999999999', rules(tick=tick)) == D(expected)


def test_minimum_shares_refuses_one_dollar_without_silently_increasing_stake():
    with pytest.raises(OrderRejected) as exc:
        prepare([['.4', '1000']], '1', '.5', rules(minimum='5'))
    assert exc.value.code == 'minimum_shares'
    plan = prepare([['.4', '1000']], '4', '.5', rules(minimum='5'))
    assert D(plan['budget']) == 4 and D(plan['shares']) >= 5


@pytest.mark.parametrize('mutation', ['missing_rate', 'missing_min', 'wrong_token', 'wrong_market',
                                     'tick_conflict', 'nan', 'negative_fee'])
def test_missing_or_conflicting_metadata_never_falls_back_to_paper_defaults(mutation):
    raw = dict(fd=dict(r='.05', e='1'), mts='.01')
    books = {s: dict(asset_id=t, market='c', min_order_size='5', tick_size='.01')
             for s, t in MARKET['tokenByOutcome'].items()}
    if mutation == 'missing_rate': raw['fd'].pop('r')
    if mutation == 'missing_min': books['UP'].pop('min_order_size')
    if mutation == 'wrong_token': books['UP']['asset_id'] = 'another'
    if mutation == 'wrong_market': books['UP']['market'] = 'another'
    if mutation == 'tick_conflict': books['UP']['tick_size'] = '.001'
    if mutation == 'nan': raw['fd']['r'] = 'NaN'
    if mutation == 'negative_fee': raw['fd']['r'] = '-.1'
    with pytest.raises(OrderRejected):
        parse_metadata(MARKET, raw, books, NOW)


@pytest.mark.parametrize('age', [-1, 30_000_001])
def test_metadata_must_exist_at_decision_and_be_fresh(age):
    with pytest.raises(OrderRejected):
        metadata_fee(metadata(at=NOW-age), MARKET, NOW)


def test_public_metadata_has_one_reader_and_rejects_stale_inflight_tick_rules():
    async def scenario():
        calls, recorded = [], []
        provider = ExecutionMetadata(recorded.append)
        def handle(request):
            calls.append((request.method, request.url.path, dict(request.url.params)))
            if request.url.path.startswith('/clob-markets/'):
                return httpx.Response(200, json=dict(fd=dict(r='.05', e='1'), mts='.01'))
            return httpx.Response(200, json=dict(asset_id=request.url.params['token_id'], market='c',
                                               min_order_size='5', tick_size='.01'))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            assert await provider.refresh(client, MARKET, lambda: NOW)
            assert len(calls) == 3 and all(c[0] == 'GET' for c in calls)
            assert len(recorded) == 1 and D(provider.snapshot(MARKET, NOW)['rate']) == D('.05')
            assert provider.snapshot(MARKET, NOW+30_000_001)['status'] == 'expired'
            assert provider.snapshot(dict(MARKET, marketId='other'), NOW)['status'] == 'waiting'
        def changed(request):
            response = handle(request)
            if request.url.path.startswith('/clob-markets/'):
                provider.invalidate('tick changed')
            return response
        async with httpx.AsyncClient(transport=httpx.MockTransport(changed)) as client:
            assert not await provider.refresh(client, MARKET, lambda: NOW)
            assert provider.snapshot(MARKET, NOW)['status'] == 'waiting'
            assert len(recorded) == 1
    asyncio.run(scenario())


def test_metadata_snapshot_is_detached_from_provider_state():
    provider = ExecutionMetadata()
    provider.value = metadata()
    view = provider.snapshot(MARKET, NOW)
    view['books']['UP']['minShares'] = '999'
    assert provider.value['books']['UP']['minShares'] == '1'
