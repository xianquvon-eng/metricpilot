# MetricPilotX v2 分层验收工作流

本流程覆盖 S0–S8 内核。顺序沿用[实施步骤](IMPLEMENTATION_STEPS.md)，发布条件以 [S0 预登记协议](../configs/s0_protocol.json)和 [S8 确认登记](../configs/confirmation/s8_protocol.json)为准。S9 网页接入另有实施阶段。

```mermaid
flowchart TD
    A["记录本轮代码、配置和数据版本"] --> B["S0–S3 数据、契约与评价"]
    B --> C["S4–S6 评分、事件与归因"]
    C --> D["S7 统一入口与产物复现"]
    D --> E["S8 冻结候选与发布门槛"]
    E --> F["汇总本轮结论和证据"]
    B & C & D & E -->|失败或证据不足| G["定位最早出现偏差的阶段"]
    G --> H["补齐证据或用开发样例修复"]
    H --> I["复验该阶段及受影响的下游"]
```

## 开始一轮验收

从仓库根目录进入 `v2系统/`，记录 Git HEAD 和工作区状态。涉及回放时，记录配置和输入摘要、数据切分、`as_of` 与种子，优先引用运行清单中的字段。可以按层执行，结论按实际执行范围填写。下方命令均在 `v2系统/` 中运行。

```bash
cd "v2系统"
git rev-parse HEAD
git status --short
uv sync --frozen
```

## 第一层 · S0–S3 数据、契约与评价

```bash
python3 tools/freeze_reference.py --verify
uv run --frozen pytest -q tests/test_freeze_reference.py tests/test_contracts.py tests/test_config.py tests/test_synthetic.py tests/test_evaluation.py tests/test_adapters.py tests/test_quality.py
uv run --frozen python tools/check_demo.py
uv run --frozen python tools/check_s2.py
uv run --frozen python tools/check_s3.py
```

| 阶段 | 现场核对 | 预期 |
|---|---|---|
| [S0](S0_ACCEPTANCE.md) | 冻结快照摘要 | `snapshot_integrity` 为 `PASS`，35 个对象完整 |
| [S1](S1_ACCEPTANCE.md) | 最小样例与非法配置用例 | 4 条标准观测，保留业务时间、可用时间、质量及比率分量。缺少时区或比率分母映射时拒绝配置 |
| [S2](S2_ACCEPTANCE.md) | 手算注入和预测 | 点级 TP/FP/FN 为 2/1/20，事件级为 2/2/1。同一真值只匹配一次，样例中的重复通知计为事件 FP |
| [S3](S3_ACCEPTANCE.md) | 标准化结果、质量报告及聚合测试 | 区分真实零值、缺失、部分到数和非营业日。迟到修订在可用后才可见。两组客单价合并为 `180 / 14` |

专项测试通过且样例输出符合预期后，记录样例输入、实测值和对应测试。快照完整性校验以冻结内容为准，旧版源文件的后续变化可用 `--compare-source` 单独核对。

## 第二层 · S4–S6 评分、事件与归因

```bash
uv run --frozen pytest -q tests/test_seasonal_mad.py tests/test_time_boundaries.py tests/test_policies.py tests/test_incidents.py tests/test_attribution.py tests/test_diagnostics.py
uv run --frozen python tools/check_s4.py
uv run --frozen python tools/check_s5.py
uv run --frozen python tools/check_s6.py
```

| 阶段 | 现场核对 | 预期 |
|---|---|---|
| [S4](S4_ACCEPTANCE.md) | 找一条有效评分，查参考样本、基线、尺度和冻结阈值 | 先评分后更新。修改未来数据或晚到修订，已生成的历史评分保持一致。历史不足和缺阈值分别给出原因 |
| [S5](S5_ACCEPTANCE.md) | 跟踪一个持续阶跃和一个严重脉冲 | 阶跃达到配置的持续条件后只首报一次。严重脉冲按即时规则首报。恢复需要有效正常证据 |
| [S6](S6_ACCEPTANCE.md) | 从首报回查评分，再复算偏差与贡献 | 解释引用原评分。可加贡献和比率分解分别等于对应偏差，使用协议容差。缺少维度时保留基础解释和限制 |

专项测试通过后，保存能串起评分、首报和解释的样例证据。默认检查脚本使用开发样例。查逐条业务证据时，可给这三个脚本加 `--retail`，对照 2011-10-11 英国市场的退货量 8,420、基线 33 和贡献合计 8,387。验收 S8 候选时，按冻结登记核对 **98 天回看、至少 8 条有效同星期历史、连续 2 个可评估点触发同方向普通候选**。

## 第三层 · S7–S8 端到端回放与发布

### S7 统一入口和复现

```bash
uv run --frozen pytest -q tests/test_pipeline.py tests/test_reproducibility.py
uv run --frozen python -m metricpilot_v2 run --config configs/demo.yml --as-of 2026-01-06T00:00:00Z
```

- 从 CLI 返回的 `output_path` 核对运行清单、质量报告、评分 Parquet、校准文件、事件和状态变迁、解释、评价与摘要。最小 demo 的 4 个序列日均无有效评分，评价状态为 `not_evaluable`，原因为 `no_labels`。
- 有评分、首报和解释的路径由 `test_calibration_and_alert_flow_uses_only_explicit_prefix` 验证。同一输入、配置和 `as_of` 的业务产物摘要应相同。失败写出不得发布残缺运行目录。
- [S7 历史发布记录](S7_ACCEPTANCE.md)保留旧候选的覆盖率失败。当前候选的发布判定使用 S8 独立确认。

### S8 当前候选的发布确认

复验前读取 [S8 冻结清单](S8_CONFIRMATION_FREEZE.json)。如缺少确认档案，按 [S8 复现说明](S8_CONFIRMATION.md)恢复原归档与标准化数据，再校验摘要。以下命令重新生成本轮证据，`summary` 读取 `.cache/s8_confirmation/` 中的固定文件名。

```bash
(
  set -e
  test -f docs/S8_CONFIRMATION_FREEZE.json
  mkdir -p .cache/s8_confirmation
  uv run --frozen python tools/validate_s8_confirmation.py freeze > .cache/s8_confirmation/freeze.json
  uv run --frozen pytest tests -q > .cache/s8_confirmation/tests.log
  uv run --frozen python tools/validate_s8_confirmation.py real > .cache/s8_confirmation/real.json
  for condition in complete missing; do
    uv run --frozen python tools/validate_s8_confirmation.py synthetic --condition "$condition" > ".cache/s8_confirmation/synthetic-$condition.json"
  done
  for run in 1 2 3; do
    uv run --frozen python tools/validate_s8_confirmation.py benchmark > ".cache/s8_confirmation/benchmark-$run.json"
  done
  uv run --frozen python tools/validate_s8_confirmation.py summary > .cache/s8_confirmation/summary.json
)
```

打开 `summary.json`，检查总状态为 `release_gates_passed`，两组 `gate_reports` 均为 36/36。重点核对下列口径，完整检查项以报告和协议为准。

| 证据 | 通过依据 |
|---|---|
| 合成确认 | 完整历史与带缺口历史分别达标。脉冲与阶跃按类型和方向的召回及限时召回均 ≥ 90%，首报精确率 ≥ 80%，可评分覆盖率 ≥ 95%。带噪声正常对照每千个可评分点首报 ≤ 1，零噪声对照首报和重复首报均为 0 |
| 真实回放 | CTA、MTA、Walmart M5 和 Online Retail 回顾段使用登记的切分。每个来源的合格日可评分覆盖率 ≥ 80%，每百个可评分序列日首报 ≤ 5。另记告警判定覆盖率和排除原因，实际精确率和召回率保留为 `not_evaluable` |
| 归因和成本 | 至少 40 个受支持的归因样本，Top-1 命中率 ≥ 80%，贡献守恒。三次各 100,000 个评估点，最大耗时 ≤ 60 秒且最大峰值内存 ≤ 1,024 MiB |

## 验收记录与复验

每层记录一次结论。遇到偏差时，沿运行产物向上游追到第一处不符，保留用例、预期值和实际值。修复后复验该阶段与受影响的下游。候选的评分、告警、归因或评估行为发生变化时，遵循预登记协议，在开发数据上验证后冻结新候选，并使用新的独立确认数据。

| 层 / 阶段 | 结论 | 命令、版本与证据路径 | 预期 / 实测 | 待办或限制 |
|---|---|---|---|---|
| 填写本轮阶段 | 通过 / 失败 / 证据不足 / 未执行 | 测试日志、样例输出、run ID 或门槛报告 | 写明计数分母、拒绝原因或关键数值 | 记录复验范围和下一步 |

2026-11-17 启动检查已通过 170 项全量测试、S0 快照和 S8 冻结校验，CLI demo 生成了运行产物。本轮待从第一层开始记录逐项样例，S8 合成、真实回放与成本实验尚未重跑。历史发布结果见 [S8 独立确认报告](S8_CONFIRMATION.md)。
