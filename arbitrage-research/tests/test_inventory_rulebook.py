"""Display explanations must preserve parameter variants and execution semantics."""
from copy import deepcopy
import json

import pytest

from arb_research.live.candidates.inventory import FINGERPRINT, MODEL, REGISTRY, InventoryEngine
from arb_research.live.candidates.rulebook import build_rulebook, entry_rows


def spec(mode):
    return deepcopy(next(s for s in REGISTRY['strategies'] if s['mode'] == mode))


def rows(s):
    return {r['label']: r['text'] for r in entry_rows(s)}


def test_batch_rulebook_covers_every_strategy_without_accounts_or_registry_changes(tmp_path, monkeypatch):
    original = json.dumps(REGISTRY, sort_keys=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(InventoryEngine, '__init__', lambda *a, **k: pytest.fail('must not create a trading engine'))
    book = build_rulebook()
    assert book['fingerprint'] == FINGERPRINT
    assert len(book['rules']) == len(REGISTRY['strategies']) == 81
    assert len({s['mode'] for s in REGISTRY['strategies']}) == 12
    for s in REGISTRY['strategies']:
        entry = book['rules'][s['id']]
        assert entry['name'] == s['name']
        labels = {r['label'] for r in entry['rows']}
        assert {'标的与信号来源', '价格条件', '剩余时间', '机会选择', 'EMA额外过滤', '数据断档'} <= labels
        assert all(r['text'] and 'undefined' not in r['text'] and 'None' not in r['text'] for r in entry['rows'])
    assert json.dumps(REGISTRY, sort_keys=True) == original
    assert list(tmp_path.iterdir()) == []


def test_period_factor_timeframe_are_explicit_and_follow_the_given_definition():
    s = spec('C') | dict(timeframe=15, period=10, factor=1.5, lagMs=1500)
    r = rows(s)
    signal = r['触发条件与买入方向']
    assert '15分钟Supertrend（ATR10×1.5）' in signal
    assert '1分钟Supertrend（ATR10×1.5）' in signal
    assert '真实翻转方向一致' in signal
    assert '1500毫秒' in r['指标可用时间']
    assert '15分钟ATR10' in r['ATR计算口径']


def test_distance_formula_and_extra_trend_conditions_are_not_interchanged():
    r = {m: rows(spec(m))['触发条件与买入方向'] for m in ('D1', 'S3', 'S13')}
    for text in r.values():
        assert '|P − O|' in text and '√(T ÷ 60)' in text and 'D ≥ 1' in text
        assert '本场起点的Binance开盘价' in text
    assert 'Supertrend' not in r['D1']
    assert '已确认方向' in r['S3'] and '真实翻转' not in r['S3']
    assert '已确认方向' in r['S13'] and '真实翻转' in r['S13']


def test_atr_distance_and_one_minute_breakout_have_distinct_anchors_and_thresholds():
    r = {m: rows(spec(m))['触发条件与买入方向'] for m in ('A5', 'A6', 'A7')}
    assert 'Z ≥ 1买UP' in r['A5'] and 'Z ≤ −1买DOWN' in r['A5']
    assert 'Z ≥ 1.5买UP' in r['A6'] and 'Z ≤ −1.5买DOWN' in r['A6']
    assert '本场起点的Binance开盘价' in r['A5']
    assert '同一场内约60秒前' in r['A7'] and '本场60秒历史' in r['A7'] and '不得超过2秒' in r['A7']


def test_direction_windows_describe_trigger_expiry_and_retained_martingale_step():
    s = spec('window') | dict(threshold=6, horizon=3, reverse=False)
    r = rows(s)
    assert '连续6根五分钟K线同向' in r['触发条件'] and '之前一根方向相反' in r['触发条件']
    assert 'UP则买UP' in r['买入方向'] and '固定' in r['买入方向']
    assert '最多覆盖3个' in r['参与窗口与停止'] and '未成交也消耗局数' in r['参与窗口与停止']
    assert '保留下注档位' in r['参与窗口与停止']
    reverse = rows(s | dict(horizon=None, reverse=True))
    assert 'UP则买DOWN' in reverse['买入方向']
    assert '持续参与' in reverse['参与窗口与停止']
    first = rows(s | dict(threshold=1))
    assert '首次换向' in first['触发条件']
    assert '不排队保存' in r['信号可用时间']


def test_engulfing_is_body_coverage_and_not_wick_coverage():
    r = rows(spec('engulfing'))
    assert '方向相反' in r['触发条件'] and '允许边界相等' in r['触发条件']
    assert '影线不计入' in r['触发条件']
    assert '最多覆盖1个' in r['参与窗口与停止']


def test_price_endpoints_and_remaining_time_are_unambiguous():
    s = spec('window') | dict(askMin=0., askMax=.5, strictCap=True, minRemaining=0, maxRemaining=300)
    r = rows(s)
    assert '0 ≤ 对应方向卖一 < 0.5' in r['价格条件']
    assert '价格下限用于决策卖一检查' in r['价格条件']
    assert '0 < T ≤ 300' in r['剩余时间']
    r = rows(s | dict(askMin=.3, strictCap=False, minRemaining=60, maxRemaining=270))
    assert '0.3 ≤ 对应方向卖一 ≤ 0.5' in r['价格条件']
    assert '60 ≤ T ≤ 270' in r['剩余时间'] and '执行时' in r['剩余时间']


@pytest.mark.parametrize('period', [15, 60])
def test_ema_uses_closed_price_relative_to_ema_and_only_the_first_opportunity(period):
    r = rows(spec('A5') | dict(emaMinutes=period))
    assert f'{period}分钟EMA20' in r['EMA额外过滤']
    assert '收盘价>EMA20仅允许UP' in r['EMA额外过滤']
    assert '收盘至少1秒' in r['EMA额外过滤']
    assert '只在首个1U机会' in r['EMA额外过滤']
    assert '不另找更晚机会' in r['机会选择']


def test_common_execution_and_sizing_use_existing_model_parameters():
    book = build_rulebook()
    r = {r['label']: r['text'] for r in book['execution']}
    assert f'{MODEL["orderDelayMs"]}毫秒' in r['模拟执行']
    assert f'{MODEL["maxAgeMs"]}毫秒' in r['校时与盘口']
    assert '不重新计算策略方向' in r['模拟执行']
    assert '持有到官方结算' in r['持仓、退出与资金释放']
    assert '不设置盘中止盈止损' in r['持仓、退出与资金释放']
    assert '不进行翻倍' in book['sizing']['fixed'][0]['text']
    assert '1024U' in book['sizing']['martin11'][0]['text']
    assert '第11档仍亏记失败轮' in book['sizing']['martin11'][1]['text']
    assert '亏损仍保留' in rows(spec('window'))['数据断档']
    assert '保留下注档位' in rows(spec('D1'))['数据断档']


def test_unknown_signal_type_is_not_described_as_a_known_strategy():
    with pytest.raises(ValueError, match='未编写入场说明'):
        entry_rows(spec('D1') | dict(mode='future_unknown'))
