# MetricPilotX v2 系统

v2 的独立项目目录。**首版内核在 S8 独立确认中通过工程发布门槛。** 采用 98 天回看窗口、至少 8 条有效同星期历史和连续两次普通告警确认。接入网页属于 S9。

**当前应用重点是商业指标与客户群体的日级异常监控。** 风控验证使用事后结果检验群体高风险日的预警表现。线上支付欺诈、订单履约和银行支付仿真的首轮留出实验均未达到高精度目标。[商业风控验证](docs/BUSINESS_RISK_VALIDATION.md)

**审计分录复核**支持月结数据导入、时点特征、风险排序、队列抽查和反馈回写。DFKI 合成总账留出验收通过，真实总账完成流程试跑，生产上线验收仍待通过。[分录复核流程](docs/risk_next/00_learning_path.md) · [DFKI 留出结果](docs/risk_next/06_validation.md) · [真实总账验收](docs/risk_next/07_dhs_production_acceptance.md)

最小演示使用随仓库提供的测试样例。完整回放所需的公开数据按各实验文档取得，训练模型和详细报告由相应复现命令生成。

建议按顺序阅读：

1. [重建实施步骤](docs/IMPLEMENTATION_STEPS.md)：每阶段具体先写什么、输出什么、怎样验收。
2. [首版范围协议](docs/V2_SCOPE.md)：支持的数据、能力边界与首个验收样例。
3. [评估协议](docs/EVALUATION_PROTOCOL.md)：真值、数据切分、匹配及发布条件。
4. [内核 Workflow](docs/V2_CORE_WORKFLOW.md)：完整设计依据、数学约束与后续增强。
5. [S0 验收记录](docs/S0_ACCEPTANCE.md)：快照、数据核对、验证命令和已知边界。
6. [S1 验收记录](docs/S1_ACCEPTANCE.md)与[契约说明](docs/S1_CONTRACTS.md)：已实现的配置、对象和验证方法。
7. [S2 验收记录](docs/S2_ACCEPTANCE.md)包含手算样例、评价接口及运行命令。
8. [S3 验收记录](docs/S3_ACCEPTANCE.md)包含 CSV 映射、质量检查、零售指标和运行命令。
9. [S4 验收记录](docs/S4_ACCEPTANCE.md)包含评分口径、阈值校准和回放结果。
10. [S5 验收记录](docs/S5_ACCEPTANCE.md)包含告警规则、状态和通知比较。
11. [S6 验收记录](docs/S6_ACCEPTANCE.md)包含解释、贡献分解和起点诊断。
12. [S7 验收记录](docs/S7_ACCEPTANCE.md)包含统一入口、冻结证据和发布状态。
13. [S8 覆盖率开发验证](docs/S8_COVERAGE.md)、[八条历史候选比较](docs/S8_EIGHT_HISTORY.md)及[独立确认](docs/S8_CONFIRMATION.md)包含回放、压力测试和发布验收。
14. [开发流程图](docs/figures/metricpilot-v2-development.png)：S0 → S7 发布内核，S8 增强，S9 接网页。
15. [跨数据集验证](docs/CROSS_DATASET_VALIDATION.md)记录冻结 S8 配置在电网负荷和河流流量上的真实回放、异常注入结果及复现方法。
16. [商业风控验证](docs/BUSINESS_RISK_VALIDATION.md)记录分组行为信号、延迟结果标签及时间留出测试。
17. [逐笔支付风控实验](docs/PAYMENT_RISK_MODEL.md)记录银行卡欺诈评分、限量人工复核与独立时间留出结果。
18. [多任务风控基准](docs/RISK_BENCHMARKS.md)记录支付欺诈、信贷违约和链上非法交易在相同复核名额下的模型对比与评分入口。
19. [审计错报筛查](docs/AUDIT_RISK_VALIDATION.md)记录财务报表错报模型的时间留出结果与四大公开审计客户分组。
20. [审计两阶段复验](docs/AUDIT_TWO_PHASE_VALIDATION.md)比较 MD&A 融合和年度滚动更新在开发期与后续年份的表现。

## 所有 v2 文件放在哪里

下面是当前工程结构；adapters/detectors 中的 `.gitkeep` 只保留目录，不代表已实现算法。

```text
v2系统/
├── README.md
├── AGENTS.md                       # 后续开发的目录边界和完成标准
├── .gitignore
├── pyproject.toml                  # 已建立，独立依赖与包配置
├── uv.lock                         # 已生成，独立依赖锁
├── uv.toml / .python-version        # 项目内缓存及 Python 3.12
├── .venv/                          # 已建立，独立环境，不提交
├── docs/                           # 步骤、协议、流程图、S0 验收与 reference_v1 快照
├── src/metricpilot_v2/              # 已实现契约、配置、合成真值和评价
│   ├── __init__.py / errors.py
│   ├── contracts.py / config.py
│   ├── synthetic.py / truth.py / evaluation.py
│   ├── quality.py / preprocessing.py
│   ├── adapters/                   # 长表、宽表和零售明细适配
│   ├── calibration.py              # 历史阈值
│   ├── policies.py / incidents.py  # 告警规则、事件和首报
│   ├── attribution.py / diagnostics.py  # 解释、分解和排序
│   ├── pipeline.py / artifacts.py / __main__.py  # 运行和交付
│   └── detectors/                  # 检测器接口及日历 MAD
├── configs/                        # S0 协议、来源登记与 demo.yml
│   ├── datasets/
│   └── experiments/                # S8 覆盖率实验和开发候选配置
├── tests/                          # S0 至 S7 测试
│   └── fixtures/                   # 小型确定性样例与人工真值，提交版本库
├── data/                           # 运行数据，不提交
│   ├── raw/
│   └── processed/
├── reports/                        # 运行结果，不提交
└── tools/                          # 参照冻结和各阶段检查
```

源码、测试、配置、数据、依赖锁、日志、缓存、实验和后续 Web 文件均在本目录。旧版数据如需复用，显式导入本目录并记录摘要；旧版文档只作阅读参考。运行时不通过父目录导入旧版内核，也不把结果写入旧版 `reports/`。

配置内的输入输出路径统一相对本目录解析；配置文件自身的路径由命令行解析。实现时拒绝把写入目标解析到本目录之外，不依赖调用者的当前工作目录。

## 开发顺序与当前进度

- [x] 建立独立目录，迁入 v2 Workflow 和三种格式的开发流程图。
- [x] 整理文件级实施步骤、范围协议和评估协议草案。
- [x] S0：冻结旧版参照、登记三个数据来源与预先固定工程验收标准。
- [x] S1：独立工程配置、契约、配置校验及最小样例。
- [x] S2：确定性真值与最小评价器。
- [x] S3：数据适配、指标聚合和质量状态。
- [x] S4：因果基线、评分与校准。
- [x] S5：策略和事件状态机。
- [x] S6：证据解释、贡献归因和起点稳定性。
- [x] S7：统一入口和跨来源回放，定位首版覆盖率缺口。
- [x] S8：八条历史候选通过独立确认及内核工程验收。
- [ ] S9：内核验收后接入网页。

以下命令运行完整流程并输出产物目录。

```bash
cd "v2系统"
uv sync
uv run python -m metricpilot_v2 run --config configs/demo.yml
uv run pytest tests -q
```

## 现在可以执行的 S0 检查

以下命令使用系统 Python 标准库，不依赖父项目环境；完整运行日志保存在 `.cache/s0/`。

```bash
cd "v2系统"
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_freeze_reference.py' -v
python3 tools/freeze_reference.py --verify
```

已冻结的参照不会被覆盖。`--verify --compare-source` 额外比较现有旧版及 S0 协议与快照；后续开发中源文件发生变化是允许的，快照独立校验仍使用 `--verify`。

## 现在可以执行的 S1 检查

```bash
cd "v2系统"
uv sync --frozen
uv run python tools/check_demo.py
uv run pytest tests -q
```

样例检查器输出四行标准对象及指标定义；它不执行检测，也不替代 S3 的生产 CSV 适配器。

## S2 样例与专项测试

在 `v2系统/` 中运行以下命令。样例输出注入明细与手写预测的评价结果。

```bash
uv run --frozen python tools/check_s2.py
uv run --frozen pytest tests/test_synthetic.py tests/test_evaluation.py -q
```

## S3 导入与质量检查

在 `v2系统/` 中运行。

```bash
uv run --frozen python tools/check_s3.py
uv run --frozen pytest tests/test_adapters.py tests/test_quality.py -q
```

## S4 异常评分与阈值

在 `v2系统/` 中运行。

```bash
uv run --frozen python tools/check_s4.py
uv run --frozen python tools/check_s4.py --retail
uv run --frozen pytest tests/test_seasonal_mad.py tests/test_time_boundaries.py -q
```

## S5 告警规则与事件回放

在 `v2系统/` 中运行。

```bash
uv run --frozen python tools/check_s5.py
uv run --frozen python tools/check_s5.py --retail
uv run --frozen pytest tests/test_policies.py tests/test_incidents.py -q
```

## S6 事件解释与归因

在 `v2系统/` 中运行。

```bash
uv run --frozen python tools/check_s6.py
uv run --frozen python tools/check_s6.py --retail
uv run --frozen pytest tests/test_attribution.py tests/test_diagnostics.py -q
```
