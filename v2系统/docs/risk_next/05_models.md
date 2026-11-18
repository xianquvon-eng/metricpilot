# 任务 05 · 月结复核排序的同额对照

规则、逻辑回归、梯度提升树各对同一批可评分分录排序，均取前 `min(B, N)` 张。合成样例用任务 01 的每批 2 张名额。分数由高到低排，同分按公司、账套、分录号升序。`cutoff_score` 为当批最后一张入队分录的分数，同分时按上述顺序控制名额。[复核预算](01_scope.md) · [试点配置](../../configs/risk_next/05_demo_protocol.json)

## 训练与开发时间边界

固定种子生成 5 批、每批 24 张分录，包含期末大额正常项、重复入账、少见科目、审批异常、延迟确认和未复核项。每批按自己的月结 `as_of` 生成特征，训练和开发各自读取截止时可用的标签。关联核对批次、评分时点、完整分录键、候选集合及业务交付摘要。[样例生成器](../../tools/prepare_journal_model_demo.py) · [任务 03 标签](03_labels.md) · [任务 04 特征](04_features.md)

| 分区 | 原会计期间 | 标签截止或分区边界（UTC+08:00） | 样本 |
| --- | --- | --- | --- |
| 训练 | 2026 年 4–6 月 | 2026-07-10 09:00 | 72 张中，17 张异常和 48 张正常进入拟合，7 张待确认或未复核。 |
| 开发 | 2026 年 7–8 月 | 2026-09-12 09:00 | 48 张中，11 张异常、32 张正常、5 张待确认或未复核。 |
| 后续留出 | 按评分时点划分 | 从 2026-12-01 00:00 开始 | 本步骤没有读取留出结果。 |

6 月批次的一张合成异常在训练截止时仍为待确认，结论发布后才可用于更晚的训练。开发排序保留待确认和未复核项，它们入队时占用名额。实现校验评分时可用的特征与训练时已成熟的标签。冻结后的评分时点须等于或晚于开发标签截止。[冻结记录](../../reports/risk_next/05_frozen/frozen.json)

## 规则与模型

| 方法 | 实现 |
| --- | --- |
| `rules` | 期末手工加 2 分、稀有科目组合加 1 分、正向金额偏离至少 100% 加 2 分、审批 `rejected` 加 3 分。权重为合成演示口径。 |
| `logistic_regression` | 缺失值填补、缺失指示、标准化及逻辑回归。 |
| `gradient_boosting` | 直方图梯度提升树，拟合时保留数值缺失状态。 |

两个模型各比较两套输入。核心特征为期末手工、科目组合频率、稀有标志和历史金额偏离，另一套加入审批类别与可见冲销标记。拟合只用训练期，开发选择依次比较总命中、高金额命中、较少的入队未判定项及固定候选顺序。冻结配置记录每种模型的入选特征集、参数和每批 Top-K 名额。开发报告记录各方法每批的分数门槛。[模型实现](../../src/metricpilot_v2/journal_models.py) · [冻结参数与版本](../../reports/risk_next/05_frozen/frozen.json)

## 开发对照结果

两批各取 2 张，共 4 个名额。高金额按确认影响金额 ≥ **20,000 CNY** 判定，开发集中 6 张已确认异常达到阈值。误报指入队后已复核正常的分录，待确认与未复核分别计数，影响金额缺失和币种阈值缺失也单独统计。[开发报告与每批明细](../../reports/risk_next/05_frozen/development.json)

| 方法 | 复核数 | 命中 | 误报 | 入队未判定 | 高金额命中 | 高金额漏检 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 演示规则 | 4 | 3 | 1 | 0 | 1/6 | 5 |
| 逻辑回归 · 核心特征 | 4 | 2 | 2 | 0 | 0/6 | 6 |
| 梯度提升树 · 含流程特征 | 4 | 2 | 0 | 2（待确认 1，未复核 1） | 0/6 | 6 |

规则在合成开发集领先。两个学习型模型的命中与高金额命中并列，逻辑回归的入队未判定数较少，作为冻结的学习型候选供任务 06 对照。实际总账和分录级复核记录尚未取得，真实业务基线、批次预算和各币种高金额口径仍待确认。

## 复现与无标签评分

从 v2 项目根执行。开发入口保存 `frozen.json`、`development.json`、`models.joblib`，核对版本、模型摘要、数据快照和依赖版本。用相同输入重跑可核验冻结结果。新实验可使用 `--output` 指定项目内的新目录，评分时以 `--frozen` 指向对应目录。[训练与评分入口](../../tools/compare_journal_models.py)

```bash
uv run --frozen --extra journal-models python tools/prepare_journal_model_demo.py
uv run --frozen --extra journal-models python tools/compare_journal_models.py develop
uv run --frozen --extra journal-models python tools/compare_journal_models.py score \
  --features reports/risk_next/04_october_features.json --method all \
  > reports/risk_next/05_unlabeled_scores.json
uv run --frozen --extra journal-models pytest tests/test_journal_models.py -q
```

`--method` 支持 `rules`、`logistic_regression`、`gradient_boosting` 或 `all`。输入为任务 04 的单批特征 JSON，输出分数、排名、入队标志和模型版本。在同一份 10 月无标签样例上，规则入队 `J017`、`J016`，逻辑回归入队 `J017`、`J018`，梯度提升树入队 `J016`、`J017`。复用任务 04 的样例，固定评分时点并加入后续审批、迟到分录及冲销，三种方法的分数、排名及入队标志逐项一致。[无标签评分结果](../../reports/risk_next/05_unlabeled_scores.json) · [时间边界测试](../../tests/test_journal_models.py)

任务 06 需要独立的后续批次、按时间可读取的确认结果、实际复核名额和高金额口径。沿用冻结模型版本和同额排序规则，按批次对照入队命中、召回、未判定数量与高金额漏检。

后续已使用公开 DFKI 双分录总账完成再训练，模型和开发报告保存在本轮的冻结目录。[公开总账再训练](05_public_retraining.md)
