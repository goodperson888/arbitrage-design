# T071 D1冻结机会与有限倍投重放

在T071原始冻结机会和盘口上复核固定1U与11级倍投；这是迁移一致性示例，不是新行情样本外验证。

参数见 [config.json](config.json)。每次运行的参数快照、数据指纹、统计和成交保存在 `outputs/T071_D1_REPLAY/运行编号/`。

运行：`./arb-study run T071_D1_REPLAY`；新数据复验：`./arb-study revalidate T071_D1_REPLAY`。

依赖本机历史T071情景数据；Git仓库不包含行情。原报告见 [T071](../../outputs/research_tests/t071_supertrend_robustness_20261120/Supertrend候选严格复核.md)。禁止用这个机会文件扩大原策略的入场范围。
