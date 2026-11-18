# S1：契约、配置与最小样例使用说明

本阶段只建立明确的输入与结果对象，不生成检测结果。独立安装与验证命令见 [S1 验收记录](S1_ACCEPTANCE.md)。

## 对象及语义

所有对象使用不可变 dataclass。标识、枚举、有限数值和时间在构造时校验；嵌套列表转元组、映射复制后只读，外部字典后续修改不会改写配置或结果。

| 对象 | 主要字段 | 已执行的约束 |
|---|---|---|
| `DatasetSpec` | dataset_id、source、timezone、frequency、input_type、field_mapping、entities、日历、availability | IANA 时区、日级频率、唯一实体及营业日配置 |
| `MetricSpec` | metric_id、unit、kind、aggregation、监控方向、业务影响方向、分量、允许范围、维度 | 可加指标使用 sum；比率使用 ratio_of_sums 且分量不同；不接受快照等未支持类型 |
| `Observation` | 数据集/实体/指标、timestamp、available_at、value、quality、分子分母、revision_id、reason | 带时区时间、可用时间不早于事件标签、有限数值、零与缺失状态明确 |
| `ScoreResult` | Observation、scored_at、Versions、valid、score、baseline、scale、direction、reason | 数据可用后才可评分；有效分数非负；无效分数为空且有原因 |
| `Incident` | ID、数据集/实体/指标、方向、估计起点、首报、最近证据、恢复、状态、级别、成员、Versions | 通知与恢复时间一致；pending 尚未首报；firing/resolved 需要首报 |
| `AttributionResult` | 事件与序列标识、Versions、参照期/事件期/截止时刻、方法、维度、贡献、排名、检查与限制 | 时间顺序、有限贡献、布尔检查结果、不可变证据对象 |

`Incident` 是事件记录；监控器的 normal 状态与状态转移算法在 S5 实现。`AttributionResult.checks` 目前只保存调用方提供的检查结论，贡献守恒及归因算法在 S6 实现，不能把构造成功当作算法已验证。

### 时间和唯一键

构造对象时将带时区的 datetime 转为 UTC，业务当地时区保留在 DatasetSpec。无时区 datetime 直接拒绝；本版不会猜测其时区。

Observation 的逻辑唯一键是 `(dataset_id, entity_id, metric_id, timestamp)`。同一时刻的不同 UTC 偏移表示会归为同一个键，跨数据集同名实体则不会混合。

`validate_observation_batch(observations)` 只检查已选定版本的逻辑唯一性。若原始数据含修订，必须先由 S3 适配器按 `available_at <= as_of` 选择可见版本；S1 不隐式保留最后一行，也不执行修订选择。

日级 timestamp 表示当地业务日标签，available_at 表示数据实际或假定可用时刻。契约只校验时间类型与前后关系；营业日补齐、完整日到数和日频对齐在 S3 校验。

### 质量和数值

- `observed`：需要有限 value。
- `true_zero`：value 必须恰为 0。
- `missing/non_trading`：value 必须为空。
- `partial`：可保留有限的部分数值，但不能生成有效评分。
- `invalid`：value 为空，并提供原因；可保留有限的原始分子分母，例如分母为 0。

`validate_metric_value(observation, metric)` 校验已观测点的允许范围、比率分量和商的一致性。分母为零/负数是行级 `INVALID_DENOMINATOR`，不是 YAML 配置错误；S3 将把这类行级错误转换成质量报告。S1 的小样例检查器会直接打印错误，不冒充已实现完整数据质量管道。

### 评分和结果

分数约定为“越大越异常”的非负值，符号由 direction 单独表达。baseline 可以为零或负值，不在契约层自动拒绝；提供 scale 时必须正且有限。

历史不足的对象示例：

```python
from metricpilot_v2.contracts import ScoreResult, Versions, to_dict
from metricpilot_v2.errors import ErrorCode

# observation 为已经校验的 Observation。以下只构造结果，不执行检测。
result = ScoreResult(
    observation=observation,
    scored_at=observation.available_at,
    versions=Versions("fixture-v1", "config-s1", "not-run", "not-calibrated"),
    valid=False,
    reason=ErrorCode.INSUFFICIENT_HISTORY,
)
payload = to_dict(result)  # score 为 None，JSON 中为 null，不伪造正常分数。
```

参照期使用 `[reference_start, reference_end)`；事件边界为含端点的时间标签，可表达单点事件；evidence_cutoff 不能早于事件末点。Incident 的 last_evidence_at 是证据处理时刻，和首报同属通知时钟，不能填入尚未到数的业务日标签。

## 配置使用

实际配置见 [demo.yml](../configs/demo.yml)。一个配置描述一个数据源的一次分析；跨数据源可使用多个配置，数据键始终保留 dataset_id。

```python
from metricpilot_v2.config import load_config, validate_config

config = load_config("configs/demo.yml")
print(config.dataset.dataset_id)
print(config.input_path)
print(config.config_version)
# 已有 Python 字典可以直接 validate_config(mapping, root=project_path)。
```

`load_config` 的配置文件名相对调用者当前目录解释；配置文件必须位于 v2 项目内。配置里的 source、output_directory 始终相对 v2 项目根。换工作目录时传绝对配置路径即可。

绝对数据/输出路径、`..` 和解析后越界的符号链接会被拒绝；配置加载不创建输出目录、不读取业务数据。input_path/output_path 访问时再次检查路径边界，未来实际写入层仍需在写入前执行同样检查。

field_mapping 的键是逻辑字段名，值是 CSV 列名。比率的 numerator/denominator 引用逻辑分量；例如 `sales_amount → numerator`、`order_count → denominator`。它们不要求同时作为被监控的独立指标存在。

配置校验还包括未知字段、重复 YAML 键、指标/实体重复、缺少组件映射、聚合冲突、非日级频率、错误时区和窗口容量。56 个自然日最多容纳 8 个此前同星期观测；49 日窗口不能声明至少 8 个。

`availability=recorded` 必须映射 available_at；`next_local_day` 是显式声明的静态数据假设，其时间生成在 S3 实现。交易明细输入目前仅有类型声明，具体字段与聚合能力约束随 S3 适配器补齐；S1 样例检查器只处理已聚合、带可用时间的 fixture。

config_version 是规范化配置的 SHA-256，包含数据和指标规则，不包含本机根目录，因此同一配置移到另一位置仍有同一配置标识。原始输入文件摘要由后续运行清单单独记录，不能把配置摘要当成数据版本。

## 四行样例怎样核对

运行 `uv run python tools/check_demo.py`，输出已校验的四个 Observation 和指标定义。工具只读取小型开发 fixture；生产 CSV 适配器在 S3 实现。

两实体营收为 120、60，总体为 180。客单价分量为 120/10、60/4，总体按保留分量计算应为 `180/14 ≈ 12.857143`，不能取 12 与 15 的平均值。此样例没有历史，不能证明检测效果。

## 错误接口

`ContractError` 提供 `code/key/reason`，字符串形式为 `CODE [key]: reason`。缺少配置映射报 `INVALID_CONFIG`，数据分母无效报 `INVALID_DENOMINATOR`；通用数值和时间错误通过 key 区分上下文。其他常用代码有 `UNSUPPORTED_METRIC`、`INVALID_TIME`、`DUPLICATE_KEY`、`INVALID_QUALITY` 和 `PATH_OUTSIDE_PROJECT`。

后续模块可以根据 code 分支处理，同时保留 key 和 reason 供用户定位。不要按错误字符串的整句措辞匹配逻辑。
