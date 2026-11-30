# 项目结构与放置规则

长期研究入口见 [研究工作台](研究工作台.md)。这里描述实际职责，不再手抄全部历史脚本清单。

## 仓库的三个应用

```text
arbitrage-design/
  arbitrage-research/   采集、回测、纸上观察
  arbitrage-live/       独立实盘执行与风控
  arbitrage-realtime/   通用实时辅助网页
  tools/windows/       客户端启动、停止、环境与打包
  docs/                仓库级部署说明
```

根目录原编号设计文档保留原路径，作为历史设计资料；日常研究从 `arbitrage-research/README.md` 进入。客户包采用明确文件白名单，不把研究资料整体打包。

## 研究目录

```text
arbitrage-research/
  arb-monitor           服务启动/停止入口（保持兼容）
  arb-study             离线研究入口
  configs/research/     采集与纸上运行配置，不是实验输出
  contracts/schemas/    标准事件数据契约
  data/                 本地事实与派生数据，不进Git，不在本次整理中搬迁
  experiments/
    catalog.json        从总索引生成的T/E历史目录
    编号/               新研究说明与config.json
    archive/            原实验归档，路径不变
    results/            早期参数扫描结果，路径不变
  outputs/
    research_tests/     原T/E报告与冻结结果，路径不变
    编号/运行编号/      新工作台的独立版本结果
  docs/
    研究工作台.md       日常操作
    研究测试总索引.md   历史研究主索引
    ARCHITECTURE.md     职责与依赖
    structure.md        本文件
  scripts/
    analysis/           历史分析命令，保留入口
    experiments/        早期参数扫描命令
    fetch/              拉取与回填
    monitor/            采集/纸上监控启动包装
    validation/         特定验证工具
  tests/                回归、数据契约与流程测试
```

## 共用代码

| 路径（位于 `src/arb_research/`） | 内容 |
|---|---|
| `data_access/alignment.py`、`io.py` | 因果时点对齐、输入输出 |
| `features/atr.py`、`candles.py` | ATR与完整UTC聚合 |
| `features/supertrend.py`、`ema.py`、`rsi.py` | 指标和可用时间 |
| `features/distance.py`、`probability.py` | 锚定距离时间分数、概率变换 |
| `strategies/frozen_entries.py`、原 `strategy.py` | 策略/冻结机会选择 |
| `execution/budget.py`、`experiments/orderbook_depth.py` | 预算或固定份额逐档成交 |
| `sizing/martingale.py` | 有限资金倍投与结算可用时间 |
| `evaluation/` | 胜率、收益、回撤、时间统计 |
| `research/config.py`、`catalog.py` | 实验参数和历史档案 |
| `research/datasets.py`、`runner.py`、`adapters.py` | 指纹、缓存、调度、引擎适配、归档 |
| `live/`、`cross_market/`、`connectors/`、`recorders/` | 现有采集与纸上运行模块，本次不改策略行为 |
| `experiments/experiment_*.py`、`parameter_sweep.py` | 早期实验管理兼容层 |

## 放置原则

参数变化在实验配置中表达；新因子写入 `features/`，新信号写入 `strategies/`。不在每个新脚本里复制指标、成交或资金逻辑。执行口径发生变化时有独立版本和回归依据。

分析脚本中已迁移的函数通过兼容导入继续可用，原脚本和报告链接不变。其余脚本不为形式统一强行重写。独立冻结参考位于 `tests/fixtures/research_kernel_v1.py`，只用于核对迁移前后结果，不作为生产依赖。

保留事实行情和原始账本；派生缓存可以重建。不要把 `outputs` 的报告、实验参数、在线配置和本地密钥混放。Git只保留输出中的Markdown，完整运行数据保留在原数据机器。
