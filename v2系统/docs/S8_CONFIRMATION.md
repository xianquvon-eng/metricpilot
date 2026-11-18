# S8 八条历史候选独立确认

候选保持 98 天回看窗口和至少 8 条有效同星期历史。普通告警要求连续两个可评估点触发同方向候选，严重异常沿用即时告警。候选、数据、日期、验收脚本和依赖摘要均在评分前冻结。沿用 S0 的数值门槛，按新登记的来源和种子检查确认范围。[确认登记](../configs/confirmation/s8_protocol.json) · [冻结清单](S8_CONFIRMATION_FREEZE.json)

**首版内核工程验收通过。** 完整历史组和带缺口组均通过 36/36 项检查。170 项测试和 S0 的 35 项快照校验通过。三轮各 100,000 评估点的回放中，评分、告警、评估和 Parquet 写入最大耗时 7.90 秒，最大峰值内存 294.75 MiB。[逐项验收证据](S8_CONFIRMATION_EVIDENCE.json)

## 真实回放

| 来源与范围 | 合格序列日可评分 | 可进入告警判定 | 首报数 | 每百个可评分序列日首报 |
|---|---:|---:|---:|---:|
| 芝加哥 CTA，2023-09-01 至 2024-08-31 | 1,464 / 1,464 | 1,464 / 1,464 | 17 | 1.16 |
| 纽约 MTA，2023-09-01 至 2024-08-31 | 732 / 732 | 732 / 732 | 8 | 1.09 |
| Walmart M5 加州四店，2015-05-01 至 2016-04-30 | 1,464 / 1,464 | 1,464 / 1,464 | 21 | 1.43 |
| 原 Online Retail 回顾，2011-09-01 至 2011-12-08 | 2,471 / 2,625（94.1%） | 1,190 / 2,625（45.3%） | 17 | 0.69 |

三个新来源达到 80% 的可评分覆盖率门槛，原零售回顾段也达标。零售有 1,281 个已有分数的序列日缺少校准阈值。校准要求每条序列至少 30 个合格分数，EIRE、France、Germany 分别只有 10、24、27 个。当前门槛检查评分覆盖率和首报负担，报告同时保留告警判定覆盖率。真实数据缺少完整异常标签，无法估计实际误报率和召回率。

芝加哥为官方公交和轨道上车次数，核对总上车数等于两种交通方式之和。纽约使用官方公布的公交与地铁客流估计。Walmart 选择 M5 的四个加州门店，按门店和日期累加 3,049 种商品的销量单位。M5 的独立证据覆盖销量，原 Online Retail 回顾继续检查交易聚合与比率。四组历史档案均按次日本地零点可用的假设回放，档案公布或修订的实际到达时间未经观测。[芝加哥 CTA](https://data.cityofchicago.org/Transportation/CTA-Ridership-Daily-Boarding-Totals/6iiy-9s97) · [纽约 MTA](https://data.ny.gov/Transportation/MTA-Daily-Ridership-Data-2020-2025/vxuj-8kew/about_data) · [M5 主办方](https://github.com/Mcompetitions/M5-methods) · [复现使用的档案](https://zenodo.org/records/12636070)

## 合成确认

新登记种子 3001–3010，完整历史和带缺口历史分别回放相同的 2,880 个场景，其中各有 2,640 个注入事件。带缺口组加入 9 个预登记的缺失日期，保留注入事件的日期与真值。两组独立检查门槛。

| 指标 | 完整历史 | 带缺口历史 |
|---|---:|---:|
| 事件匹配 | 2,626 / 2,640 | 2,620 / 2,640 |
| 首报精确率 | 93.5% | 92.9% |
| 下行脉冲首个可评估点检出 | 240 / 240 | 234 / 240 |
| 上行脉冲首个可评估点检出 | 466 / 480 | 466 / 480 |
| 阶跃两天内检出（每方向） | 480 / 480 | 480 / 480 |
| 正常有噪声对照首报 / 千个可评分点 | 0.45（16 / 35,840） | 0.45（16 / 35,360） |
| 归因第一名命中且贡献守恒 | 832 / 832 | 830 / 830 |

两组合格点可评分覆盖率均为 100%，无噪声正常对照无首报，事件无重复首报。未形成告警的可归因注入分别为 8 和 10 个。带缺口组的前一周同星期逐点基线共 41,486 条通知，98 天稳健基线逐点共 27,764 条，候选的持续策略共 2,820 条。三种方式使用同一数据、事件真值和匹配逻辑。

## 历史验收的输入与复现

原始档案放在 `data/raw/s8_confirmation/`，文件名见确认登记。Online Retail 回顾按 [零售回放输入](S0_ACCEPTANCE.md#零售回放输入) 准备与验收摘要一致的 CSV。两个交通档案为官网 CSV 查询结果，限定在 2023-01-01 至 2024-08-31，按业务日排序。CTA 数据集 ID 为 `6iiy-9s97`、字段为 `service_date,bus,rail_boardings,total_rides`。MTA 数据集 ID 为 `vxuj-8kew`、字段为 `date,subways_total_estimated_ridership,buses_total_estimated_ridersip`。Walmart 使用 DOI 记录中的原 ZIP，核对公开的 MD5 后读取 `calendar.csv` 和 `sales_train_evaluation.csv`。

下列命令记录当次验收流程。严格复现需要冻结清单中相同的数据、包源码、`pyproject.toml` 和 `uv.lock`。当前风险监测发布包纳入了后续审计分录模块及依赖，整包指纹已与当次验收不同。当前包的安装、评分与回归检查以 [使用指南](../README.md) 为准。

```bash
mkdir -p .cache/s8_confirmation
uv run --frozen python tools/prepare_s8_confirmation.py
uv run --frozen python tools/validate_s8_confirmation.py freeze
uv run --frozen pytest tests -q > .cache/s8_confirmation/tests.log || exit 1
uv run --frozen python tools/validate_s8_confirmation.py real > .cache/s8_confirmation/real.json
uv run --frozen python tools/validate_s8_confirmation.py synthetic --condition complete > .cache/s8_confirmation/synthetic-complete.json
uv run --frozen python tools/validate_s8_confirmation.py synthetic --condition missing > .cache/s8_confirmation/synthetic-missing.json
for run in 1 2 3; do
  uv run --frozen python tools/validate_s8_confirmation.py benchmark > ".cache/s8_confirmation/benchmark-$run.json"
done
uv run --frozen python tools/validate_s8_confirmation.py summary
```
