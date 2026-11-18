# MetricPilotX v2 风险监测

面向财务运营风险和内控监测的 Python 工程。系统将日级指标异常转为可追溯的风险事件，并按月结批次生成会计分录的人工复核队列。

| 场景 | 输入 | 输出 |
| --- | --- | --- |
| 日级风险监测 | 按日期、实体和指标记录的数据及其可用时间 | 稳健基线、异常分数、告警事件和偏差解释 |
| 月结分录筛查 | 凭证表头、借贷明细及可取得的审批、冲销和复核记录 | 分录风险排序、Top-K 复核队列、原表证据和反馈记录 |

## 快速开始

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)。以下命令使用仓库自带样例，展示日级回放及分录模型训练。

```bash
cd "v2系统"
uv sync --frozen --extra journal-models
uv run --frozen python -m metricpilot_v2 run --config configs/demo.yml
uv run --frozen --extra journal-models python tools/prepare_journal_model_demo.py
uv run --frozen --extra journal-models python tools/compare_journal_models.py develop
uv run --frozen --extra journal-models pytest -q
```

日级最小样例用于检查 CLI 及产物结构。分录演示生成合成月结批次，并比较规则、逻辑回归和梯度提升树。完整的数据契约、评分和回写命令见 [v2 使用指南](v2系统/README.md)。

## 验收状态

- **日级监测。** S8 候选通过独立工程验收。以同星期历史构建稳健基线，按配置校准阈值，并把持续异常合并为事件。[S8 验收](v2系统/docs/S8_CONFIRMATION.md)
- **分录复核。** DFKI 合成总账留出集上，同样复核 300 张凭证，梯度提升树命中 69 张，演示规则命中 6 张。Desert Hot Springs 的真实总账已通过导入、评分和证据回查试跑，生产效果仍需核实入账来源并取得逐凭证复核结论。[留出结果](v2系统/docs/risk_next/06_validation.md) · [真实总账试跑](v2系统/docs/risk_next/07_dhs_production_acceptance.md)

仓库提供源码、依赖锁、配置、合成样例及验收证据。完整回放所需的公开数据按实验文档取得，模型文件和运行报告在本地生成。
