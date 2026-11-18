# S0：首版范围协议（s0-v1.0）

本协议于 2026-11-13 预登记。旧版参照冻结方式和比较条件见 [S0 比较协议](S0_COMPARISON.md)，三个来源及切分见 [数据登记册](../configs/datasets/registry.json)，数值验收目标见 [s0_protocol.json](../configs/s0_protocol.json)。所有相对路径以 `v2系统/` 为根；实际冻结与验证结果以 S0 验收记录为准。

## 首版解决什么问题

输入规则采样的日级业务序列，通过配置确定数据和指标口径，输出可追溯的异常分数、事件和解释。更换数据源时修改字段映射与业务规则；检测器不写死国家、实体或七个指标名称。

首版包括：

- 多数据集、多实体、多指标，唯一序列键是 `(dataset_id, entity_id, metric_id)`。
- 已聚合 CSV；现有零售交易明细的专用适配器。
- 可加总数值，以及保留分子、分母的比率。
- 日历匹配中位数、MAD 和明确的尺度下限。
- 幅度与持续条件、事件状态、恢复、重复通知控制。
- 基础解释；有不重叠维度分区时做贡献分解，有分子分母时做比率拆分。
- 合成真值、时间回放、独立来源验证和结构化运行报告。

首版不承诺小时级、多变量、稀疏计数、学习型持续策略、BOCPD、长期风险预算或所有业务通用。去重人数仅在适配器有原始去重键时计算；库存快照等未支持类型明确拒绝。

## 输入与时间语义

标准记录包含 `dataset_id/entity_id/metric_id/timestamp/available_at/value/quality`，比率保留 `numerator/denominator`。日期按配置的业务时区解释，内部时间带时区。

无可用时间的静态历史 CSV 必须显式声明“假定完整日数据于下一本地日边界可用”等规则；该假设记录入 manifest，不能宣称验证了真实迟到数据场景。带修订记录的输入另含 `revision_id`，按 as_of 选择当时最新可见版本，再校验逻辑唯一键。

质量状态至少包括 `observed/true_zero/missing/non_trading/partial`。缺失不能填作真实零值，也不能当作恢复证据。分母不正的比率返回无效状态与原因。

## 第一个人工可核对样例

在 S1 创建 `tests/fixtures/minimal_observations.csv`：

| dataset_id | entity_id | metric_id | 本地业务日 | value | numerator | denominator |
|---|---|---|---|---:|---:|---:|
| demo | market_a | sales | 2026-01-05 | 120 | 空 | 空 |
| demo | market_a | avg_ticket | 2026-01-05 | 12 | 120 | 10 |
| demo | market_b | sales | 2026-01-05 | 60 | 空 | 空 |
| demo | market_b | avg_ticket | 2026-01-05 | 15 | 60 | 4 |

两实体总营收是 180；合并客单价必须是 `180/14`，不能平均 12 与 15。实际 fixture 还须补齐时间、可用时间与质量状态。本样例只验收契约和口径，不能用于评分或性能结论。

S2 另生成至少 112 个连续日、固定种子、两实体和两个指标的完整序列，含前缀历史与互不重叠的脉冲、阶跃、渐变事件。具体事件位置应留足历史、事件间隔和策略恢复期，生成参数随真值保存。

## 参照与首版完成条件

旧版参考：仓库根的 `src/metricpilot/core.py`、`src/metricpilot/attribution.py`、`inject_eval.py`、`metrics.yml` 及相关分析脚本。S0 将实际工作区代码与配置保存在 `docs/reference_v1/`；CSV、ZIP、主库与历史注入库导入 `data/raw/reference_v1/` 后记录摘要。快照同时记录 Git HEAD 和文件相对 HEAD 的差异，保留未提交内容。

正确性验收、效果验收分别完成：前者覆盖口径、时间、实体隔离、评分可复现和分解恒等式；后者按 [评估协议](EVALUATION_PROTOCOL.md) 预先固定条件后执行。三个来源已登记为零售、华盛顿共享单车和首尔共享单车。后两者尚未下载或适配；已登记不等于接入或回放通过。零售全期已被旧版使用，尾段只作回顾比较，新的独立确认段来自另两来源。
