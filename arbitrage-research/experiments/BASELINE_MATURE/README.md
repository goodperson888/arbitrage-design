# 成熟策略固定份额增量对照

冻结既有主动成交、80–85、90–30秒、5秒动量0.01口径，分别观察UP和DOWN新增数据表现，不改变运行中的监控。

参数见 [config.json](config.json)。每次运行的参数快照、数据指纹、统计和成交保存在 `outputs/BASELINE_MATURE/运行编号/`。

运行：`./arb-study run BASELINE_MATURE`；新数据复验：`./arb-study revalidate BASELINE_MATURE`。

仅使用已完成UTC小时的事件分区，默认跳过正在写入的当前小时。UP/DOWN为独立固定10份账户，不是实盘固定金额收益；本例不改监控配置。
