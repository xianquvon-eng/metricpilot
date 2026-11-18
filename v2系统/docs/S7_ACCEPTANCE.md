# S7 统一运行入口与首版验收

**统一入口与跨来源验证已完成。发布状态为开发版。** 预登记的 34 项检查通过 32 项，零售和首尔两项可评分覆盖率未达到 80%。 [逐项验收与复现证据](S7_RELEASE_EVIDENCE.json) · [候选版本摘要](S7_FROZEN_CANDIDATE.json)

## 运行

从仓库根目录开始。零售回顾命令需先按 [零售回放输入](S0_ACCEPTANCE.md#零售回放输入) 准备 CSV。

```bash
cd "v2系统"
uv sync --frozen

# 快速验证入口与文件格式
uv run --frozen python -m metricpilot_v2 run --config configs/demo.yml --as-of 2026-01-06T00:00:00Z

# 冻结零售回顾回放，附商品分解
uv run --frozen python -m metricpilot_v2 run \
  --config configs/datasets/retail.yml --split retrospective_comparison --retail-dimension product

# 从官方档案准备两个日级数据源
uv run --frozen python tools/prepare_s7_data.py
uv run --frozen python -m metricpilot_v2 run \
  --config configs/datasets/uci_bike_sharing.yml --split confirmation
uv run --frozen python -m metricpilot_v2 run \
  --config configs/datasets/uci_seoul_bike.yml --split confirmation

uv run --frozen pytest tests -q
```

带标签的程序调用可以给 `pipeline.run` 传入 `EvaluationLabels`。标签只在评分和事件生成后交给评价器。无标签回放照常保存评分和事件，评价标记为 `not_evaluable`。自定义时间区间可以用 `--fit-start`、`--calibration-start`、`--calibration-end`、`--start`、`--end` 和带时区的 `--as-of` 明确指定。校准结束日为开区间，评估结束日为闭区间。省略校准区间时保留原生分数，候选状态为空。

## 产物与复现

每次运行在来源配置的 `output_directory` 下创建独立的运行目录。终端输出运行目录，便于后续读取。

| 文件 | 内容 |
|---|---|
| `manifest.json` | 输入、配置、策略、校准及包源码摘要，数据切分、随机种子、依赖与运行时间 |
| `quality_report.json` | 导入质量分布和错误示例 |
| `scores.parquet` | 类型化评分、质量、原始到达时间、版本、阈值、历史样本引用及原因 |
| `incidents.jsonl`、`transitions.jsonl` | 事件状态、首次报告和状态变迁 |
| `explanations.jsonl` | 首报证据与可用的比率或维度分解 |
| `evaluation.json`、`summary.md` | 标签评估、可评分覆盖范围和通知负担 |
| `calibration.json` | 冻结后的逐序列阈值及样本量 |

回放保留日数据的逐次到达版本。能够看到较晚的修订时才更新其对应的历史点；评价范围按业务日截取。运行先写临时目录，完成后再发布。相同输入、配置与截止时点生成相同的业务文件摘要，运行 ID、耗时和生成时刻存放在清单中。

## 三来源验证

阶段 S0 已预先固定全部时间切分。零售使用历史回顾段，两个单车源使用独立确认段。来源档案和标准化文件摘要见 [来源清单](S7_SOURCE_MANIFEST.json)。华盛顿使用官方日级计数并核对总量等于两类租赁量相加；首尔逐日核验 24 个小时槽，并标记 12 个停运日和 1 个部分运行日。 [UCI Online Retail](https://archive.ics.uci.edu/dataset/352/online+retail) · [UCI Bike Sharing](https://archive.ics.uci.edu/dataset/275/bike+sharing+dataset) · [UCI Seoul Bike Sharing Demand](https://archive.ics.uci.edu/dataset/560/seoul+bike+sharing+demand)

| 来源与评估段 | 合格日可评分覆盖率 | 首报数 | 每百个可评分序列日首报 |
|---|---:|---:|---:|
| 零售回顾段 | 1,414 / 2,625，53.9% | 15 | 1.06 |
| 华盛顿确认段 | 736 / 736，100.0% | 9 | 1.22 |
| 首尔确认段 | 35 / 80，43.8% | 0 | 0.00 |

三个来源的通知负担均达到每百个可评分序列日最多 5 次的门槛。真实标签不完整，因此实际误报率和召回率不可评估。零售合格日中有 1,211 个点因历史不足未评分，首尔有 45 个。当前 56 天内至少需有 8 个同星期合格点，窗口中一个历史休市或数据缺口就可能让后续同星期无法评分。首尔的零首报应结合它仅有 35 个有效分数来看。

## 合成确认集

版本冻结后使用预登记的 10 个确认种子，覆盖 2,880 个场景，其中 2,640 个注入事件。三组分别使用单周同星期基线、56 天同星期稳健基线，以及后者加事件策略。每种基线在固定历史校准段拟合自己的阈值，事件策略对照共用同一批稳健分数。

| 方法 | 匹配事件 | 通知量 |
|---|---:|---:|
| 前一周同星期基线，逐点通知 | 2,638 / 2,640 | 42,058 |
| 56 天稳健基线，逐点通知 | 2,640 / 2,640 | 29,724 |
| 56 天稳健基线 + 事件策略 | 2,618 / 2,640 | 2,920 |

完整策略的合成通知精确率为 89.7%。单日下行脉冲首个可用时刻召回 236 / 240，上行 462 / 480；上、下行阶跃均为 480 / 480 个两天内首报。这些组都达到 90% 的预登记门槛。带噪声正常对照报告 28 次首报 / 35,840 个可评分点，约每千点 0.78 次。零噪声对照和事件重复首报均为 0。共有 834 个维度注入事件形成首报并可归因，首位均命中且贡献守恒。完整逐类结果见 [验收证据](S7_RELEASE_EVIDENCE.json)。

## 成本、测试与状态

三次单进程测试各评分并序列化 100,000 个评估观测，最大耗时 6.40 秒，最大峰值 RSS 267.81 MiB。该负载使用完整的正常周周期序列，测量范围包括历史校准、评分、事件状态、评价和 Parquet 序列化，排除输入生成及下载。机器和依赖版本随结果保存。

**6 项 S7 专项测试、170 项全量测试通过。** S0 参照完整性检查通过。真实覆盖率门槛仍未通过，S7 输出为可复现的开发候选版。后续在开发集验证放宽最小历史样本数或显式的短历史回退时，应同时量化通知负担和漏检变化。已查看的确认结果保留作回顾证据，改动后的候选版本需要新的独立确认数据。

`tools/validate_s7.py` 提供版本冻结、合成与真实对比及单次成本测量。`tools/summarize_s7_gates.py` 从保存的评估结果核对门槛。原始输出位于 `.cache/s7/`，汇总结果和版本摘要保存在本目录。
