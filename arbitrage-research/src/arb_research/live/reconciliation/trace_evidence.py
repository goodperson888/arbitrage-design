"""Optional public decisionTrace v1 codes. Never import V2 or trust supplied labels."""

REASON_LABELS = {
    'post_only': '平台暂时只允许挂单和撤单，等待限制结束后重新判断',
    'minimum': '本地最低份额校验未通过',
    'market_buy_minimum': '平台明确拒绝：费前买入本金低于最低金额',
    'stopped': '策略账户已停止，查看轮次与风控记录',
    'metadata': '预热市场参数冲突或重查失败，未发送',
    'price_range': '最新卖一为空或超出允许价格区间',
    'precision': '订单金额、份额或价格精度未通过',
    'depth': '限价内完整预算深度或盘口余量未通过',
    'probe': '等待首个1U理论可成交探测（未发送订单）',
    'probe_expired': '首次理论机会已过去，本场不补找',
    'ema': '首次机会EMA未通过',
    'used': '本场同方向已使用，等待下一场',
    'book': '等待新鲜且价格合适的盘口',
    'settlement_wait': '上一笔已结算，正在重新核对余额和授权，本场机会保留',
    'wallet_wait': '余额快照未就绪，等待重新核对，本场机会保留',
    'account_review': '校时已通过，等待余额、授权和外部挂单复核',
    'clock': '等待可靠校时',
    'candles': '分钟线不连续，等待自动补齐后复核指标',
    'fee': '等待新鲜真实费率',
    'market': '等待当前市场',
    'time': '等待策略入场时间',
    'position': '已有持仓或待执行意图',
    'release': '等待官方结果及资金释放',
    'observed': '观察到机会，真实下单未开启',
    'intent': '已生成订单意图，查看后续签名及平台回执',
    'risk': '账户、预算或风控条件未通过',
    'signal': '等待共享策略信号或其他条件，具体原因见本机记录',
    'unavailable': '入场详情暂不可用，以原执行检查为准',
}
RECOVERY_LABELS = {
    'clock': '等待连续两次校时通过', 'book_UP': '等待新 UP 盘口', 'book_DOWN': '等待新 DOWN 盘口',
    'spot': '等待新现货行情', 'fee': '等待重新核验费率', 'wallet': '等待余额、授权和外部挂单复核',
    'data': '等待策略指标或开盘数据', 'atr': '等待已收盘 ATR 预热', 'candles': '等待分钟线补齐',
    'orders': '等待未决订单或意图核对', 'checks': '等待其他交易条件复核', 'resumed': '复核通过，等待新机会',
}
TRACE_CODES = {'reasonCode': tuple(REASON_LABELS), 'recoveryStage': tuple(RECOVERY_LABELS)}


def describe(trace):
    """Labels are derived at display/export time, not persisted as client text."""
    result = dict(trace)
    if trace.get('reasonCode') in TRACE_CODES['reasonCode']:
        result['reasonLabel'] = REASON_LABELS[trace['reasonCode']]
    if trace.get('recoveryStage') in TRACE_CODES['recoveryStage']:
        result['recoveryLabel'] = RECOVERY_LABELS[trace['recoveryStage']]
    return result


def enrich(old, new):
    """Optional evidence can be absent in an older projection or shorter package."""
    merged = dict(old)
    for key, value in new.items():
        if key in old and isinstance(value,dict) and isinstance(old[key],dict):
            value = enrich(old[key],value)
        elif key in old and old[key] != value:
            raise ValueError('同一决策附加证据冲突，未保存此包')
        merged[key] = value
    return merged


def merge_trace(old, new):
    """Only fill absent optional evidence; require identical identity and observations."""
    if 'follow' in old or 'follow' in new:
        info = enrich(old.get('follow',{}),new.get('follow',{}))
        old, new = dict(old,follow=info), dict(new,follow=info)
    for key in old.keys() | new.keys():
        if key in TRACE_CODES and (key not in old or key not in new):
            continue
        if key not in old or key not in new or old[key] != new[key]:
            raise ValueError('同一决策轨迹证据冲突，未保存此包')
    return {**old, **new}
