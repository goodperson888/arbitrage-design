"""Read-only explanations of the frozen inventory rules, shared by both views.

This module formats parameters; it never creates an engine or changes registry,
fingerprints, account state, or trading decisions.
"""
from __future__ import annotations


def entry_rows(spec):
    """Return plain text, so the browser can escape every registry value."""
    mode = spec['mode']
    if mode == 'NEW':
        from .new_methods import entry_rows as new_entry_rows
        return [dict(label=label, text=text) for label, text in new_entry_rows(spec)]
    window = mode in ('window', 'engulfing')
    tf, period, factor = spec['timeframe'], spec['period'], spec['factor']
    atr = f'{tf}分钟ATR{period}'
    trend = f'{tf}分钟Supertrend（ATR{period}×{factor:g}）'
    rows = [('标的与信号来源', 'Polymarket BTC五分钟涨跌市场；方向信号来自Binance Spot。'
             + ('连续次数、形态使用已收盘的五分钟K线，阳线为UP、阴线为DOWN，开收相等不触发。' if window
                else f'指标使用已收盘的{tf}分钟K线。'))]

    if window:
        if mode == 'engulfing':
            condition = ('紧邻本场之前的两根五分钟K线方向相反，最近一根的实体区间完全覆盖前一根实体，'
                         '允许边界相等；比较开收盘实体，影线不计入覆盖。')
        elif spec['threshold'] == 1:
            condition = '上一根已收盘五分钟K线与上上根方向相反，首次换向后触发；两根都必须有明确涨跌方向。'
        else:
            n = spec['threshold']
            condition = (f'紧邻本场之前连续{n}根五分钟K线同向，且该连续段之前一根方向相反，首次达到{n}局时触发。'
                         f'继续延长到{n + 1}局不重复触发同一个连续段；所需K线必须齐全。')
        rows.append(('触发条件', condition))
        rows.append(('买入方向', '触发方向为UP则买DOWN，为DOWN则买UP；窗口内固定买反方向。' if spec['reverse']
                     else '触发方向为UP则买UP，为DOWN则买DOWN；窗口内固定使用触发时的方向。'))
        horizon = spec['horizon']
        rows.append(('参与窗口与停止',
                     f'从触发对应的本场起，最多覆盖{horizon}个连续五分钟市场；未成交也消耗局数。'
                     '赢一笔就结束窗口，等待下次新触发；窗口用尽仍未赢时，保留下注档位和未完成轮损益等待新信号。'
                     if horizon else '持续参与后续满足入场条件的市场，直到赢一笔或本规则的断档重置结束窗口；'
                     '使用11档倍投时，失败轮也结束窗口。窗口内的新信号不改变原方向。'))
        rows.append(('信号可用时间', '本场开始至少1秒，且所需已收盘K线均已实际收到后才使用。'
                     '已有持仓、待执行单或活动窗口时，新触发不排队保存。'))
    else:
        if mode in ('S1', 'F'):
            signal = (f'{trend}发生真实翻转：DOWN→UP买UP，UP→DOWN买DOWN。'
                      '最新有效指标必须带有该翻转；初始化方向不算翻转。')
        elif mode == 'P':
            signal = (f'{trend}的已确认方向为UP买UP，为DOWN买DOWN。'
                      '指标须完成预热且历史上已出现真实翻转，初始化时默认方向不直接参与。')
        elif mode == 'C':
            signal = (f'{trend}已确认方向，与1分钟Supertrend（ATR{period}×{factor:g}）的真实翻转方向一致；'
                      '两者均UP买UP，均DOWN买DOWN，两周期指标都必须有效。')
        elif mode in ('D1', 'S3', 'S13'):
            signal = (f'D = |P − O| ÷ [{atr} × √(T ÷ 60)]，要求D ≥ 1。'
                      'P为新鲜Binance Spot价格，O为本场起点的Binance开盘价，T为剩余秒数；P>O选UP，P<O选DOWN。')
            if mode in ('S3', 'S13'):
                signal += f'还要求{trend}已确认方向与上述方向一致。'
            if mode == 'S13':
                signal += '最新有效Supertrend指标还必须发生同方向的真实翻转。'
        elif mode in ('A5', 'A6', 'A7'):
            threshold = '1.5' if mode == 'A6' else '1'
            opening = '本场起点的Binance开盘价' if mode != 'A7' else '同一场内约60秒前的Binance Spot价格'
            signal = (f'Z = ln(P ÷ O) ÷ ({atr} ÷ P)，Z ≥ {threshold}买UP，Z ≤ −{threshold}买DOWN。'
                      f'P为新鲜Binance Spot价格，O为{opening}。')
            if mode == 'A7':
                signal += '需先积累本场60秒历史；取60秒前最近一个可用秒级样本，样本额外滞后不得超过2秒。'
        else:
            raise ValueError(f'未编写入场说明的策略类型：{mode}')
        rows.append(('触发条件与买入方向', signal))
        rows.append(('指标可用时间', f'K线收盘至少{spec["lagMs"]}毫秒且已实际收到后使用；'
                     '到下一根同周期K线的收盘边界时旧指标过期，缺失或未预热时等待。'))
        if mode in ('D1', 'S3', 'S13', 'A5', 'A6', 'A7'):
            rows.append(('距离数据要求', 'Spot来源时间与接收时间均须在2秒以内；本场开盘锚定须精确存在且已收到，ATR和价格须为正。'
                         '涨跌收益按Polymarket官方结果结算。'))
        rows.append(('ATR计算口径', f'{atr}使用Wilder平滑：TR=max(高−低，|高−前收|，|低−前收|)；'
                     f'初值取{period}根TR均值，此后ATR=(前ATR×{period - 1}+本根TR)÷{period}。'))

    lower, upper = spec['askMin'], spec['askMax']
    boundary = '<' if spec['strictCap'] else '≤'
    rows.append(('价格条件', f'决策时 {lower:g} ≤ 对应方向卖一 {boundary} {upper:g}，且报价须大于0。'
                 f'逐档模拟成交价同样须{boundary}{upper:g}；最终VWAP按实际吃到的档位计算。'
                 '价格下限用于决策卖一检查，延迟执行时重验价格上限和深度。'))
    minimum, maximum = spec['minRemaining'], spec['maxRemaining']
    time_condition = f'{minimum:g} ≤ T ≤ {maximum:g}' if minimum else f'0 < T ≤ {maximum:g}'
    rows.append(('剩余时间', f'{time_condition}秒，T为市场距结束的秒数；执行时仍须未到收盘且T ≥ {minimum:g}秒。'
                 '信号出现后，还须同时满足价格、资金和成交要求。'))
    rows.append(('机会选择', '活动窗口内等待首个1U能完整成交的机会，再按本账户当前金额检查一次深度。'
                 if window else '每场每方向只取首个1U能完整成交的秒级机会；按当前注额放大一次。'
                 '首个机会因EMA、账户占用或放大深度等原因未能下单时，本场该方向不另找更晚机会。'))
    if spec['emaMinutes']:
        ema = spec['emaMinutes']
        rows.append(('EMA额外过滤', f'{ema}分钟EMA20：该周期已收盘收盘价>EMA20仅允许UP，<EMA20仅允许DOWN，等于则不参与。'
                     'EMA使用已收盘至少1秒且实际收到的有效指标；只在首个1U机会检查方向，不等待之后转为符合。'))
    else:
        rows.append(('EMA额外过滤', '无EMA方向过滤。'))
    rows.append(('数据断档', '结束当前活动窗口，将未完成轮损益计入断档中断轮，并回到1U；'
                 '已有持仓先等官方结算，再处理该轮，亏损仍保留。' if spec['gapReset'] else
                 '保留下注档位和未完成轮损益；连续数据段连亏重新计数，跨断档最长连亏继续保留。'))
    return [dict(label=label, text=text) for label, text in rows]


def build_rulebook(definitions=None, *, execution_profile=None, retry_policy=None):
    from ...execution import principal_fok, venue_fok
    from .inventory import FINGERPRINT, MODEL, REGISTRY

    m = MODEL
    specs = REGISTRY['strategies'] if definitions is None else list(definitions)
    execution = [
        ('校时与盘口', f'每秒评估入场；校时状态须有效。盘口来源和接收时间均不得超过{m["maxAgeMs"]}毫秒。'),
        ('模拟执行', f'提交后至少{m["orderDelayMs"]}毫秒，用届时盘口逐档重新计算份额、VWAP、最坏价及滑点。'
         f'调度超过计划{m["maxSchedulerLatenessMs"]}毫秒、市场切换、校时不可用、过了入场截止或盘口陈旧则不成交。'
         '延迟执行检查盘口和限价内深度，不重新计算策略方向信号。'),
        ('深度与不补单', '1U深度不足时继续等待首个机会；首个机会出现后，当前注额须在限价内完整成交。'
         '金额放大被拒绝或提交后未成交，本场该方向不补单；各账户独立使用所见深度，不联合扣减流动性。'),
        ('预算、份额与费用', f'每注金额包含模拟费用；份额向下取整到{m["quantityStep"]}份，预算允许最多余下0.01U。'
         f'每份模拟费={float(m["feeRate"]):g}×价格×(1−价格)，沿用冻结研究口径；真实撮合排队及回执未模拟。'),
        ('持仓、退出与资金释放', '单账户同一时刻最多一笔待执行单或持仓。当前持有到官方结算，不设置盘中止盈止损；'
         f'Polymarket官方结果已收到且市场结束至少{m["settlementHoldSeconds"]}秒后才结算释放资金，之后才可开新单。'),
        ('断档判定', '跳过整个五分钟市场，或工作线程停顿超过10秒，按数据断档处理；待执行订单不补成交。'
         '具体是否重置下注档位，依照上方本策略的断档规则。'),
        ('账户关系', f'每个策略、每种金额方式各有{m["bankroll"]}U初始虚拟本金。UP与DOWN共享本策略账户的资金与进度；'
         '不同策略保持各自档位，组合中另一腿盈利不会让本腿归1U。'),
    ]
    sizing = {
        'fixed': [('下注金额', '每次含费1U；亏损后仍为1U，不进行翻倍。')],
        'martin11': [
            ('下注金额', f'共{m["levels"]}档，含费预算依次为1、2、4…{2 ** (m["levels"] - 1)}U；每档重新检查足额深度。'),
            ('加仓与轮次结束', f'赢一笔后回1U；未赢则下一笔翻倍，第{m["levels"]}档仍亏记失败轮。'
             '新版监控停止该倍投账户新增开仓并归档，原持仓继续结算；旧版曾归1U继续运行的记录保留。'
             '余额不足下一档也会停止，原因单列。赢一笔重置不保证整轮盈利，未完成轮已结算亏损仍计入总收益。'),
        ],
    }
    if specs and all(s.get('mode') == 'NEW' for s in specs):
        delays = sorted({s.get('executionDelayMs', 300) for s in specs})
        delay_text = ' / '.join(str(d) for d in delays)
        execution[0] = ('校时与盘口', '每秒检查本场决策点；决策和执行均须校时有效，盘口来源与接收时间均在2秒以内且不来自未来。')
        execution[1] = ('模拟执行', f'按本批次{delay_text}毫秒延迟，用执行时盘口重新检查完整预算、严格价格上限、VWAP和最坏价。'
                        '超过计划1秒、剩余不超过60秒、市场切换、盘口或校时无效时不成交，本场不补单。')
        execution[2] = ('机会与深度', '连续局序列在开场1秒冻结方向，符合账户按当前完整注额等待第一个足额可成交的秒级机会；'
                        '概率、现货响应和成交流类只在固定检查点判断一次，不因后来深度改善补找。'
                        '不同虚拟账户独立使用所见深度，不联合扣减流动性。')
    if execution_profile in (venue_fok.PROFILE, principal_fok.PROFILE):
        execution[1] = ('FOK执行对照', '按本批次延迟后的盘口检查V2完整含费预算，再按原编码订单的完整份额逐档成交。'
                        '限价向下映射到平台合法价格步长；不足整单则零成交，不自动追价、不补单。')
        execution[3] = ('实时执行参数', '公开CLOB读取本场费率及指数、价格步长和最小份额，最多允许30秒。'
                        '本金及份额按V2固定SDK 0.22.0向下取整；低于最小份额拒绝，不自动提高1U首档。'
                        '按各价位模拟手续费取整；实际平台拆分成交产生的尾数可能不同。')
        execution.extend([
            ('余量与滑点', '只要求限价内足额深度，不加80%余量，也没有独立最大滑点限制；每份价格仍须在策略限价以内。'),
            ('未成交与档位', '拒单、深度不足和零成交不计胜负、不扣本金、不推进倍投档位；断档重置仍遵循本策略原规则。'),
            ('模拟边界', '使用公开盘口快照模拟，不发送真实订单；不模拟平台撮合竞争、未知回执或链上确认。'
                         '各策略独立使用所见深度。新旧批次收益分别统计，不追写旧账本。'),
        ])
    rules = {s['id']: dict(name=s['name'], rows=entry_rows(s)) for s in specs}
    if retry_policy:
        from .retry_policy import POLICIES, identity
        identity(retry_policy)
        retry_text = ('首次有效信号一旦失效，本场停止重试。' if retry_policy == 'continuous' else
                      '条件失效暂停；本场首次方向重新满足全部条件后恢复。方向改变不追另一边。')
        explanation = ('每秒重算当前信号、EMA与价格，深度不足或明确零成交后保留原档位；'
                       '至少间隔1秒且对应方向有新盘口才再次报价。同账户本场最多成交一单。'+retry_text)
        for s in specs:
            rows = rules[s['id']]['rows']
            rows[:] = [row for row in rows if row['label'] not in
                       ('机会选择', 'EMA额外过滤', '决策时点', '机会与深度',
                        '信号冻结', '固定决策时间', '执行观察')]
            rows.append(dict(label='本批次机会规则', text=explanation))
            for row in rows:
                if row['label'] == '价格条件':
                    row['text'] = row['text'].replace('价格下限用于决策卖一检查，延迟执行时重验价格上限和深度。',
                        '价格下限与上限在决策和延迟执行时均重新检查，同时重验完整深度。')
            if s['mode'] == 'NEW':
                rows.insert(0, dict(label='连续观察变体', text='从原检查点起逐秒重新计算本时刻信号、剩余时间和价格，'
                    '概率模型参数不变；这与原固定检查点策略是独立版本，不沿用旧概率追单，允许晚启动后观察当前机会。'))
            elif s.get('emaMinutes'):
                rows.append(dict(label='EMA实时重验', text=f'{s["emaMinutes"]}分钟EMA20已收盘方向须与入场方向一致；每次重试重新判断。'))
        execution[1] = ('FOK执行与重验', '编码后等待本批次延迟，再重验当前信号、价格、校时、市场、参数及足额深度；'
                        '按本次编码的完整份额模拟FOK。失效时取消本次，零成交不扣本金、不升档。')
        execution[2] = (POLICIES[retry_policy], explanation)
        execution[0] = ('校时与盘口', '每秒重算当前信号；决策和执行均须校时有效，来源与接收时间在2秒以内。新方法拒绝未来盘口。')
        execution.append(('停止与恢复', '超过入场截止、账户停止、余额不足、最小份额或编码不支持时本场停止。'
                          '检查与拒绝次数只聚合，实际编码、零成交、成交及条件暂停/恢复保留事件证据。'))
    if execution_profile == principal_fok.PROFILE:
        execution[1] = ('本金FOK模拟', '限价向下对齐本场步长，按固定本金编码份额。'
                        '延迟300毫秒后用当时盘口检查完整份额，'
                        '不追价、不补差额。盘口超过2秒、调度超计划1秒或执行参数变化时不成交。')
        execution[3] = ('本金与费用', '假设最低编码本金1U，低于盘口最小份额仅作条件模拟，不证明平台接受。'
                        '按30秒内公开费率与指数另预留费用；余额须覆盖总上限，只扣实际成交成本。')
        sizing['fixed'][0] = ('下注本金', '每次固定本金1U，手续费另计，不翻倍。')
        sizing['martin11'][0] = ('下注本金', '本金1、2、4…1024U，逐档另预留费用。初始2047U不保证覆盖全部11档，不自动补资。')
        if retry_policy:
            execution[-1] = ('停止与恢复', '超过入场截止、账户停止、余额不足或编码不支持时本场停止。重新报价仍按原档本金预留一次费用。')
            if not all(s.get('mode') == 'NEW' for s in specs):
                execution.append(('重试深度', '每次先检查含费1U探测深度，执行时按原编码份额检查。'))
        elif not all(s.get('mode') == 'NEW' for s in specs):
            execution[2] = ('机会与深度', '仍以含费1U探测首个机会，再按本档本金检查编码份额；本场该方向不补单。')
    return dict(version='inventory-rulebook-v1', fingerprint=FINGERPRINT,
                rules=rules,
                execution=[dict(label=k, text=v) for k, v in execution],
                sizing={key: [dict(label=k, text=v) for k, v in rows] for key, rows in sizing.items()})
