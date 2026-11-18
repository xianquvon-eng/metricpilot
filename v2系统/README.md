# MetricPilotX v2 使用指南

MetricPilotX v2 提供日级指标风险监测及月结会计分录复核排序。以下命令均在本目录运行，项目使用独立的 Python 3.12 环境。

## 安装与测试

```bash
uv sync --frozen --extra journal-models
uv run --frozen --extra journal-models pytest -q
```

## 日级风险监测

```bash
uv run --frozen python -m metricpilot_v2 run --config configs/demo.yml
```

CLI 返回产物目录，包含数据质量、分数、校准、事件、解释和运行清单。最小样例的历史较短，用于核对导入、回放及写出。有效评分和告警可使用 [分层验收工作流](docs/LAYERED_ACCEPTANCE_WORKFLOW.md) 中的合成样例检查。业务接入需按数据来源配置指标口径、时间可用性、业务日历和告警条件。

S8 通过工程验收的候选采用 98 天回看窗口、至少 8 条有效同星期历史和连续两次普通告警确认，严重异常使用即时通道。真实来源回放可测量可评分覆盖率和首报负担，实际精确率和召回率依赖完整事件标签。[内核工作流](docs/V2_CORE_WORKFLOW.md) · [S8 独立确认](docs/S8_CONFIRMATION.md) · [商业风险验证](docs/BUSINESS_RISK_VALIDATION.md)

## 月结分录复核

```bash
uv run --frozen --extra journal-models python tools/prepare_journal_model_demo.py
uv run --frozen --extra journal-models python tools/compare_journal_models.py develop
uv run --frozen python tools/check_journal_import.py \
  --batch-id close-2026-10 --period 2026-10 \
  --as-of 2026-11-03T09:00:00+08:00 --features \
  > reports/risk_next/04_october_features.json
uv run --frozen --extra journal-models python tools/compare_journal_models.py score \
  --features reports/risk_next/04_october_features.json --method all
```

样例按整张凭证评分。训练入口生成冻结模型，评分入口返回分数、排名和入队标志。正式队列生成时附上原表证据，审计人员复核后回写结论及结论可用时间。模型分数用于决定复核优先级。

[分录开发流程](docs/risk_next/00_learning_path.md) · [数据契约](docs/risk_next/02_data_contract.md) · [复核标签](docs/risk_next/03_labels.md) · [特征与时间边界](docs/risk_next/04_features.md) · [队列与回写](docs/risk_next/07_review_queue.md)

公开 DFKI 总账为合成数据。其后续六个月留出中，梯度提升树每月取 Top 50，300 次复核命中 69 张，精确率 23.0%，已知异常召回率 30.4%。真实总账用于检查导入、评分及证据定位，生产效果仍待真实复核证据验证。[DFKI 训练](docs/risk_next/05_public_retraining.md) · [留出结果](docs/risk_next/06_validation.md) · [真实总账试跑](docs/risk_next/07_dhs_production_acceptance.md)

## 目录与复现

| 路径 | 内容 |
| --- | --- |
| `src/metricpilot_v2/` | 日级监控、事件解释、分录评分与队列模块 |
| `configs/` | 数据映射、候选参数、风险实验和验收协议 |
| `tools/` | 数据准备、模型训练、留出评估和反馈回写入口 |
| `tests/` | 回归测试及合成样例 |
| `docs/` | 开发与验收证据、应用边界和复现步骤 |
| `data/`、`reports/` | 本地数据及运行产物目录 |

[内核实施步骤](docs/IMPLEMENTATION_STEPS.md) · [评估协议](docs/EVALUATION_PROTOCOL.md) · [零售回放数据准备](docs/S0_ACCEPTANCE.md#零售回放输入) · [公开跨来源回放](docs/CROSS_DATASET_VALIDATION.md) · [其他风险基准](docs/RISK_BENCHMARKS.md) · [报表错报筛查](docs/AUDIT_RISK_VALIDATION.md)

配置中的输入输出路径相对本目录解析。公开数据按对应实验说明获取，合成样例、配置与依赖锁随仓库提供。训练产物及详细报告由复现命令生成。
