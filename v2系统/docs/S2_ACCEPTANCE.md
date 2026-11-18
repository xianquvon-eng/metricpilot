# S2 合成真值与评价器验收

**S2 已完成。** 合成序列、异常注入与评价器可以从独立 v2 环境运行。以下结果来自手写预测和确定性检查。检测效果评估从 S4 开始。

| 文件 | 用途 |
|---|---|
| [synthetic.py](../src/metricpilot_v2/synthetic.py) | 生成平稳、周周期和带噪声的日级序列，注入脉冲、阶跃和渐变 |
| [truth.py](../src/metricpilot_v2/truth.py) | 点级标签、事件范围、方向和可用契约 |
| [evaluation.py](../src/metricpilot_v2/evaluation.py) | 点级计数、事件一对一匹配、重复通知与延迟评估 |
| [check_s2.py](../tools/check_s2.py) | 可复现的双实体、双指标手算样例 |
| [test_synthetic.py](../tests/test_synthetic.py)、[test_evaluation.py](../tests/test_evaluation.py) | 注入轨迹、时间边界、隔离、计数和匹配测试 |

## 本地运行

从仓库根进入独立项目并运行。

```bash
cd "v2系统"
uv sync --frozen
uv run --frozen python tools/check_s2.py
uv run --frozen pytest tests/test_synthetic.py tests/test_evaluation.py -q
uv run --frozen pytest tests -q
```

样例使用开发种子 101，生成 2,240 条观测。三次注入分别影响 1、7 和 14 个业务日。手写通知中，一条命中脉冲，一条命中阶跃，一条渐变方向错误，一条是阶跃的重复通知。

| 评价单位 | TP | FP | FN |
|---|---:|---:|---:|
| 观测点 | 2 | 1 | 20 |
| 事件与通知 | 2 | 2 | 1 |

脉冲在数据首次可用时发出通知。该样例从真实起点到首报经过 24 小时，从数据首次可用到首报经过 0 小时。阶跃首报的两种延迟分别是 48 小时和 24 小时。

## 生成与评价接口

- `generate_series(spec, seed)` 返回观测、正常标签、生成参数和版本。周期曲线每天都按当地业务日生成，完整观测假定次日当地 00:00 可用。随机噪声由种子和序列键共同决定。
- `inject_events(observations, events)` 返回修改后的观测、独立点标签和独立事件详情。详情保留原值、修改值、实际增量、比率分量、事件参数及跳过的非营业日。渐变指数按事件开始后的当地自然日计算。比率通过修改分子并保持分母固定来产生波动。
- `iter_protocol_cases(protocol, split)` 按冻结的 [S0 协议](../configs/s0_protocol.json) 逐个产出场景。每个场景独立回放，仅把 `case.observations` 传给后续检测。评价使用指定时间段内的 `case.point_truth` 和事件真值。零噪声对照与有噪声对照可按生成参数区分。
- `evaluate_points(truth, predictions)` 以完整观测键对齐。误判方向计一个 FP 和一个 FN。质量不合格的点单列，合格异常点无法评分时计入 FN，并保留无法评分的原因。
- `match_events(truth, notifications)` 按数据集、实体、指标、方向和证据业务日建立候选，校验首报时间，再依次优化匹配数、总首报延迟和 ID 顺序。
- `evaluate_events(truth, notifications)` 记录匹配、漏检、未匹配通知、重复通知和按事件类型与方向计算的召回。可为脉冲配置零附加延迟门槛，为阶跃配置两天门槛。限时召回的分母包括漏检事件。

调用方应传入同一个评价时间段的标签和预测，并明确标签覆盖。`truth=None` 表示没有标签。事件评价中，空标签序列配合 `complete_labels=True` 表示已确认无异常的对照。标签不完整时，结果为 `not_evaluable`，未匹配通知保留待判定状态。零分母指标返回空值和原因。

## 验证记录

- S2 专项 **22 项通过**，全量 **91 项通过**。
- 匹配器与 300 个小规模穷举案例一致，覆盖最大匹配数量、最小总延迟和 ID 排序。
- 完整开发集生成 **2,880 个场景**。下行脉冲 240 个，上行脉冲 480 个，阶跃和渐变各方向分别有 480 个。评估期包含 17,920 条带噪声对照观测和 8,960 条零噪声对照观测。
- S0 的 35 个冻结对象通过完整性和源文件对照检查。
- 样例 JSON、开发集计数和穷举核对记录存于 `.cache/s2/`。

S2 的注入操作覆盖序列值及比率分量。受影响维度可以随事件参数登记，维度明细注入与归因验收留在 S6。下一阶段是 S3，接入业务 CSV 和零售数据，处理营业日、缺失、真实零值、聚合和质量报告。
