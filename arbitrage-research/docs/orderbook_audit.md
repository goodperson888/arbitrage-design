# 盘口乱序只读校对

把新程序复制到存有原日志的 Windows 电脑后，在项目目录运行：

```powershell
python scripts/maintenance/audit_orderbook_updates.py --data-dir data/live_monitor
```

报告自动写到独立的新目录 `outputs/book_audit/时间-随机码/`。已有 Python 虚拟环境时可把 `python` 换为 `.venv\Scripts\python.exe`。这条命令只运行离线审计，不启动监控、采集、账户引擎或实盘交易。已安装项目也可以运行：

```powershell
python -m arb_research.live.book_audit --data-dir data/live_monitor --start 2026-11-01 --end 2026-11-30
```

纯日期和不带时区的 ISO 时间按北京时间 `Asia/Shanghai` 解释，`--end 2026-11-30` 包含该日全天。带 `Z`、`+08:00` 等 offset 的 ISO 时间按其明确的时区解释，ISO 结束时间不包含端点。报告同时保留 `dateBeijing` 和 `dateUtc`，原日志的 UTC 分区不变。

可以用 `--output-dir outputs/book-audit-review-01` 指定新目录。程序拒绝覆盖已有目录，也拒绝把报告放进传入的原始日志目录。原始文件始终只读，不创建旧 data 中的目录、锁、账本或修补文件。

程序自动发现 `raw`、`events`、`signals`、`sessions` 的普通或 gzip NDJSON/JSONL，以及 `candidates/v1`、`candidates/inventory-v1` 和 `candidates/batches/<批次ID>` 下的账户日志。新批次的 `manifest.json` 也会校验。不会遍历候选目录中的符号链接；普通文件与归档 gzip 共存时，相同记录只计一次。

每个文件按发现时的字节长度冻结读取。正常追加的数据留到下次审计，未写完的最后一行或尚未封口的 gzip 会单独记录覆盖缺口。程序记录冻结前缀的扫描前、扫描后 SHA-256；若前缀被替换或改写，本次全部执行验证结果都会改为“无法判定”。

报告分三层：

|文件|能回答的问题|结论边界|
|---|---|---|
|`out_of_order_facts.ndjson`|哪个市场/token 的 `book` 或 `price_change` 来源时间早于已接受水位；原日志文件、行、事件位置在哪里|只证明已经记录到的乱序；采样日志会漏掉其他事件|
|`disorder_incidents.ndjson`|首条旧消息、末条旧消息、下次可接受更新分别是什么时间；旧/过滤盘口何时观察到重新一致|这是日志观察间隔；采样不能定位真实异常起止，重连或数据结束未见恢复时保留“未观察到恢复”|
|`decision_execution_intersections.ndjson`|观察到的新旧盘口分歧时段与哪个策略/账户的决策或执行时段相交|相交不等于成交或收益已经变化|
|`execution_checks.ndjson`|固定实际成交单的原预算/数量、限价、调度时点，新旧盘口的可成交深度、VWAP、费用、成本是否不同|只有覆盖完整、执行模型可核验且旧重建精确对上实际成交，才标“已验证”；其余标“无法判定”|

`report.md` 为可读汇总，`summary.json` 为机器可读汇总，`strategies.ndjson` 列出所有发现的策略/账户，包括选定时段没有成交的账户。`input_manifest.ndjson` 保存原输入哈希，`read_problems.ndjson` 保存尾行、损坏文件和解析缺口。`audit_index.sqlite3` 是输出目录内的磁盘归并索引，包含完整订单证据，可用 SQLite 工具继续查询。

时间统计写在 `summary.json` 的 `timingStatistics`，全部以微秒为单位（1,000 微秒 = 1 毫秒）。每个指标给出计数、最小值、中位数、P95 和最大值；分位数在磁盘索引上按真实观察样本精确计算，不把全部逐条数据加载到内存。

|字段|含义|
|---|---|
|`sourceRegressionUs`|旧消息来源时间比同 token 已接受水位落后多少|
|`sourceToReceiveUs`|本机接收时间减消息来源时间，保留正负值；混合本机/上游时钟偏差、传输和处理，不能当成纯网络延迟|
|`sincePreviousAcceptedReceiveUs`|旧消息到达时，距离前一次接受盘口的接收间隔|
|`observedRejectRecoveryUs`|首条已记录旧消息到下一条带有效时间戳、可接受更新之间的观察间隔|
|`observedBookDivergenceUs`|假设旧逻辑盘口与过滤逻辑盘口开始分歧，到观察上重新一致的间隔|

异常片段额外保留前一次接受、首条旧消息、恢复消息的来源与接收时间差，以及旧消息首尾跨度 `rejectedSpanUs`、末条旧消息到恢复的等待 `recoveryWaitUs`。重连、切换市场或数据结束未见恢复时，`endUs=null`、`recoveryObserved=false`，不加入恢复时长分位数；`observedDurationUs` 只描述已记录观察窗口。`durationIsLowerBound` 的作用域明确为 `observed_log_window_only`，历史采样时不能据此声称真实异常至少持续这么久。拒绝旧消息本身也不等于程序停止交易或订单一定受损。

旧/新盘口按接收顺序分别重建：旧分支保留原来直接覆盖的行为，新分支与在线监控共用 `book_update_policy.py` 的纯时间戳判定函数，仅拒绝严格小于同 token 水位的来源时间；来源时间相等的合法增量照常处理。缺少来源时间时接受消息但保留原水位，同时记录证据不足。重连的完整快照在新连接内重新建立水位。这个共享函数统一的是时间戳接受规则，不代表项目内所有历史回测读取器已经改造为同一完整重放引擎。原始数据不会被改写为“修正后的数据”。

完整执行验证要求：原始 `book` 和 `price_change` 均无采样，连接起点与接收序号可核验，初始完整盘口存在，没有读取缺口，账户规则/批次清单与已支持的冻结执行模型相符，且旧分支重建的数量、VWAP、费用和成本逐项符合实际 `FILLED` / `PAPER_FILL` / `PAPER_EXIT`。若执行与原始帧共用接收时间而帧内先后无法确定，也会保留为“无法判定”。

候选预算单沿用既有冻结 `0.07` 费用模型、`0.01` 数量步长及原有深度/限价规则；监控主策略沿用当时 session 的费用与执行配置，不用新费率重写历史。执行记录中有 worker 的盘口来源/接收时间时，也会逐项匹配，避免把异步 worker 实际看到的盘口误当成后来收到的盘口。

现有历史 raw 默认对价格增量和盘口采样，且旧日志通常缺少连接标识和接收序号，所以很多历史成交只能得到“观察重建对照＋覆盖不足原因”，不能据此认定没有影响。新程序仅给现有 raw 行增加连接标识与序号，保持原采样默认值，不自动改为全量采集。

全策略重新决策、调度、资金链、连败档位、后续机会与收益在本工具中始终标为“无法判定”。即使某单执行可验证，`conditionalAccountDelta` 也只是在固定该单原决策与其他订单不变的假设下，对其现金/费用/数量的局部比较，不能累加伪造重算收益。
