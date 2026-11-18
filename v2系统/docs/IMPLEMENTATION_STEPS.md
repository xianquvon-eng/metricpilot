# v2 内核重建：具体实施步骤

**首版内核工程验收已通过，下一阶段是 S9 网页接入。** 各阶段验证见 [S0](S0_ACCEPTANCE.md)、[S1](S1_ACCEPTANCE.md)、[S2](S2_ACCEPTANCE.md)、[S3](S3_ACCEPTANCE.md)、[S4](S4_ACCEPTANCE.md)、[S5](S5_ACCEPTANCE.md)、[S6](S6_ACCEPTANCE.md)、[S7](S7_ACCEPTANCE.md)和 [S8 独立确认](S8_CONFIRMATION.md)。所有相对路径均从 `v2系统/` 计算。

## 1. 先确定重建顺序

`S0 冻结参照 → S1 契约与配置 → S2 真值与评价 → S3 适配与质量 → S4 检测 → S5 事件 → S6 解释归因 → S7 回放发布`。

S7 通过后交付可复现的命令行内核；S8 根据失败案例增强；S9 再接网页。每阶段先完成下面列出的最小闭环和验收，再进入下一阶段。

| 阶段 | 最小可检查结果 | 通过后才开始 |
|---|---|---|
| S0 | 知道比较的是哪些输入、代码、口径和标签 | 建立新对象 |
| S1 | 不运行算法，也能校验配置和标准记录 | 生成真值 |
| S2 | 手工预测能得到正确评价，注入轨迹能还原 | 接入业务数据 |
| S3 | 两种不同字段的数据得到相同标准接口 | 计算分数 |
| S4 | 分数可追溯，未来变化不影响历史分数 | 生成事件 |
| S5 | 连续异常只首报一次，缺失不伪造恢复 | 解释事件 |
| S6 | 解释对应原分数，贡献和比率拆分可核对 | 跨来源验证 |
| S7 | 一条命令完成回放，输出版本清单与失败案例 | 发布首版 |

## 2. S0：冻结旧版参照，先把比较条件固定下来

按顺序执行：

1. 创建 `tools/freeze_reference.py`，读取当前 Git HEAD、工作区状态及指定文件，生成 `docs/reference_v1/manifest.json`。当前仓库有未提交修改，HEAD 不能代表当前全部代码。
2. 将当前 `core.py`、`attribution.py`、`inject_eval.py`、`metrics.yml` 和必要调用脚本的实际内容快照到 `docs/reference_v1/source/`，保留相对目录；为每个文件保存 SHA-256。只冻结任务相关文件。
3. 记录旧数据来源、文件摘要、日期范围、频率、质量规则和旧报告摘要。供 v2 使用的数据显式复制或导出到 `data/raw/`，不要让 v2 运行时回写旧库。
4. 完成 [范围协议](V2_SCOPE.md) 中的数据登记；填写 [评估协议](EVALUATION_PROTOCOL.md) 中的效果门槛，再查看最终确认集。
5. 将旧注入逻辑、全期实体选择、窗口语义、比率基线分别列为待核对项。旧报告数字仅作历史参照；新旧方法须按同一新协议重新评价。

**交付：**代码与配置快照、输入摘要、比较条件及预登记门槛。**验收：**快照能还原冻结时的指定文件；明确哪些数据与代码相同、哪些发生变化。快照只供参考，不成为 v2 运行依赖。

## 3. S1：建立独立工程、数据契约与配置校验

先写下列文件：

| 文件 | 具体工作 |
|---|---|
| `pyproject.toml` | 定义独立包 `metricpilot_v2`、实际运行依赖和测试依赖；源码在 `src/` |
| `uv.lock` | 根据本目录配置生成并提交，不复制旧锁文件冒充独立环境 |
| `src/metricpilot_v2/__init__.py` | 定义包版本，不触发数据读取或分析 |
| `src/metricpilot_v2/contracts.py` | 定义 DatasetSpec、MetricSpec、Observation、ScoreResult、Incident、AttributionResult |
| `src/metricpilot_v2/config.py` | `load_config(path)`、`validate_config(config)`，校验引用关系与能力边界 |
| `configs/demo.yml` | 字段映射、业务时区、日历、一个可加指标、一个比率指标、两个实体 |
| `tests/fixtures/minimal_observations.csv` | 使用范围协议中的四行口径样例，补齐时间与质量信息 |
| `tests/test_contracts.py`、`tests/test_config.py` | 验证标准记录、配置解析与明确拒绝错误的情况 |

定义固定错误码，例如 `INVALID_CONFIG/DUPLICATE_KEY/INVALID_DENOMINATOR/INSUFFICIENT_HISTORY/UNSUPPORTED_METRIC`，错误包含对象键和原因。

区分配置级校验与运行数据校验：缺少分母映射、未知指标类型在加载配置时拒绝；某一行分母为零在数据阶段产生质量结果；重复记录在适配后检查。修订版本先按 as_of 选择，再检查逻辑重复。

**验收样例：**合法配置通过；比率缺分母映射、时区缺失、窗口小于最小历史容量时拒绝；改变实体或指标名不修改源码；输入输出路径归一化后不能写出 v2 根目录。

S1 完成后，从本目录执行并记录实际结果：

```bash
uv sync
uv run python -c "import metricpilot_v2; print(metricpilot_v2.__file__)"
uv run pytest tests/test_contracts.py tests/test_config.py -q
```

导入路径必须指向本目录的源码，而不是父项目。此时还不能运行检测。

## 4. S2：先写已知真值与最小评价器

1. 在 `synthetic.py` 写 `generate_series(spec, seed)`：先生成平稳、周周期、受控噪声序列，保留正常真值与生成参数。
2. 写 `inject_events(observations, events)`，返回修改后的观测、逐点实际增量及独立事件真值。原输入保持可追溯，注入不得偷偷改变营业日历。
3. 脉冲只改指定观测；阶跃在声明窗口持续改变；渐变第 k 天增量固定为 `baseline*((1+g)**(k+1)-1)`，不能误用相邻累计增量之差。
4. 在 `evaluation.py` 写 `evaluate_points(...)`、`match_events(...)` 和 `evaluate_events(...)`；先喂手工构造的预测，之后才接检测器。
5. 创建 `tests/test_synthetic.py` 和 `tests/test_evaluation.py`，覆盖轨迹、边界、方向错误、重复通知、漏检及零分母指标。

**输入输出例子：**真值 A 是 market_a 营收向下事件，预测 P1 正确方向且在匹配窗内，P2 是另一实体。预期事件 TP=1、FP=1、FN=0；增加同一事件的第二次通知，TP 不得再增加。

**验收：**固定种子生成结果一致；每一笔注入修改量可重算；手算混淆计数与延迟一致；无标签时返回 `not_evaluable`。真值只在评价调用中传入，不写到检测器读取的配置或数据字段中。

## 5. S3：把外部数据变成统一且可信的 Observation

按以下顺序实现，不直接把旧版 SQL 整段搬入算法：

1. `adapters/csv_series.py`：`load_observations(spec, as_of)` 按字段映射读取聚合序列，解析时区、事件时间与可用时间。
2. `quality.py`：`validate_observations(...)`、`build_calendar(...)`，处理重复、排序、缺口、允许取值及日历。质量问题生成结构化明细。
3. `preprocessing.py`：只由允许历史拟合变换参数；原始值和变换版本一起保留。首个版本可以是显式的 identity 变换。
4. `adapters/retail.py`：显式定义交易粒度、退款、币种、游客和去重键，将明细聚合到同一契约。跨分组人数不能直接相加。
5. 创建 `tests/test_adapters.py`、`tests/test_quality.py` 及两份不同列名的 CSV fixtures。

**聚合验收：**两实体的客单价分别为 120/10 和 60/4，总体应为 180/14；不是两比率的平均值。金额、数量是否可加由 MetricSpec 决定。

**质量验收：**缺一天、值为零、非营业日及尚未完整到数分别产生不同状态；晚到记录在早期 as_of 不可见；重复重放不增加记录；不完整数据不被标成正常分数。

## 6. S4：实现第一个检测器，先保证时间正确

文件顺序：`detectors/base.py` → `detectors/seasonal_mad.py` → `calibration.py`。

1. 定义 `fit(history)`、`score(observation)`、`update(observation)` 协议与能力声明。所有状态按数据集、实体、指标隔离。
2. 首个基线使用 `[t-56D,t)` 内同星期、当时可见且质量合格的历史；样本不足返回原因，不跨过缺口偷偷延伸窗口。
3. 对可加指标取历史中位数，尺度为 MAD 缩放项与配置的绝对、相对下限的最大值；分数、尺度、基线、实际样本数和实际跨度均输出。若尺度仍为零，返回不可评分原因。
4. 比率基线采用明确的分子参考值/分母参考值；保留两个参考分量供归因复用，历史残差与尺度计算约定一并版本化。
5. 先评分当前点，再执行声明的历史更新规则。缺失和 partial 不作为正常训练样本；异常是否入历史必须显式配置并做敏感性比较。
6. `calibration.py` 只读取历史校准段，冻结阈值后评分测试段。原生稳健分数不当成有效 p 值，不默认接入 BH。
7. 写 `tests/test_seasonal_mad.py`、`tests/test_time_boundaries.py`，与 S2 fixture 连通。

**必须通过的测试：**修改未来值不改历史分数；未来才可用的修订不影响早期 as_of；批处理与逐点回放一致；周周期、零值、负值、MAD=0、历史不足均有明确结果；单序列与并发计算一致。

**阶段产物：**每个点有有效分数或原因，尚不需要生成事件；初步报告按异常类型分别给出召回与背景触发，不能据此声称跨业务通用。

## 7. S5：把异常点转为事件与通知

1. `policies.py` 写纯规则判定，输入 ScoreResult 和指标规则，输出候选方向、幅度条件、业务量条件和即时通道条件。
2. `incidents.py` 实现 `normal → pending → firing → resolved`；维护候选起点、首报时间、最近证据、恢复时间和事件 ID。
3. 普通通道按配置计算实际时间持续或 X/Y 个有效观测；即时通道负责声明的严重脉冲。日历、缺失、partial 的处理单独配置。
4. 同一事件后续点更新证据，不重复生成首次通知；恢复后再次触发可创建新 ID。历史重放与重复输入不得产生额外首报。
5. 明确缺失时状态暂停、证据失效或超时的规则。超时不可伪装成业务恢复。
6. 写 `tests/test_policies.py`、`tests/test_incidents.py`，比较无持续抑制与持续策略两组。

**验收：**一日噪声受普通策略约束；持续阶跃只有一次首报；恢复需有效正常证据；再次异常产生新事件；严重脉冲按即时规则通知。报告通知减少量时同时报告漏检与首报延迟变化。

## 8. S6：解释与归因必须共享检测证据

1. `attribution.py` 先输出每个有效告警的基础解释：实际值、基线、绝对偏差、可定义时的相对偏差、方向、质量和规则。
2. 增加 `decompose_additive(...)`：显式传入事件期、参照期、总量基线与不重叠分区；同维度贡献和等于总偏差。不同维度分别解释，不能跨维度求和。
3. 增加 `decompose_ratio(...)`：复用检测保存的分子、分母参考值，按 Workflow 的对称两因子约定分解；输出单位与原比率一致。
4. `diagnostics.py` 输出诊断排名，扰动估计起点并比较排名稳定性。Top-K、实体分层和候选集合只在允许历史确定。
5. 对只有总量的 CSV 返回基础解释及“缺少维度”的限制；无支持证据时不能编造贡献或因果根因。
6. 写 `tests/test_attribution.py`、`tests/test_diagnostics.py`，覆盖守恒、恒等式、隔离、参照期和已知维度注入。

**验收：**贡献守恒在预设数值容差内；比率两项相加等于实际比率变化；零分子可处理、无效分母明确拒绝；起点变化导致不稳定时报告证据不足。事后解释若读取首报以后数据，必须记录证据截止时刻。

## 9. S7：统一入口，跨来源回放并验收首版

1. `pipeline.py` 实现 `run(config)`，串起配置 → 适配 → 质量 → 时间回放 → 评分 → 策略 → 事件 → 解释 → 评价。
2. `__main__.py` 提供 `run --config`；统一处理配置错误、失败退出与结果路径。无标签运行照常输出分数和事件，评价输出不可评价原因。
3. 每次生成独立 run_id；写入前检查目录边界。输出 manifest 包含数据与配置摘要、代码状态、依赖版本、随机种子、时间切分、规则和模型版本。
4. 保存 `quality_report.json/scores.parquet/incidents.jsonl/explanations.jsonl/evaluation.json/summary.md`。运行耗时等环境相关字段与确定性业务结果分开。
5. 在 `configs/datasets/` 登记现有零售数据及两个待选独立来源；每个来源独立完成字段映射、时间切分、标签覆盖和适用能力声明。
6. 比较简单基线、稳健检测、加策略后的系统；按来源、指标和事件类型分别报告收益与失败。配置在最终确认前冻结。
7. 写 `tests/test_pipeline.py` 和 `tests/test_reproducibility.py`，核对固定输入重复运行、输出结构、失败原因和独立目录运行。

统一运行方式

```bash
cd "v2系统"
uv sync
uv run pytest tests -q
uv run python -m metricpilot_v2 run --config configs/demo.yml
```

**发布门：**所有正确性检查通过，三个独立来源完成回放，并满足预先登记的效果门槛。任一来源缺失、标签不足以支持效果结论或门槛未填时，保留“开发版/证据不足”状态，不宣称首版验证完成。

## 10. S8 / S9：后续增强与网页

先根据失败案例在学习型 X-Y、组合归因、系统联动、变点或稀疏序列中选择一个方向，每次固定其他组件，重新走 S7 验证。具体触发条件见 Workflow。

网页在内核验收后实现，文件仍放在 `v2系统/`，由页面调用 pipeline；上传、字段映射、任务状态、结果展示不复制算法。未来采用哪种 Web 技术单独决定，本次不创建网页实现。

## 11. 已完成的第一批代码与下一步

S7 完成统一入口和跨来源回放，定位到零售与首尔的可评分覆盖率缺口。S8 的 98 天窗口、至少 8 条历史及连续两次普通确认配置已通过[独立确认](S8_CONFIRMATION.md)。网页接入以该候选和统一运行入口为基础。

每阶段在 README 更新实际完成项和验证命令；不得通过预先建立空 Python 文件把进度标为已实现。
