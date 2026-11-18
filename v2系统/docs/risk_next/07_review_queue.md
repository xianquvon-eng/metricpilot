# 任务 07 · 人工复核队列与结论回写

使用任务 06 验证通过的冻结梯度提升树，为月结批次生成可回查的复核队列。本轮跑通 DFKI 的 2024 年 7 月批次，评分 5,784 张分录，模型队列按冻结名额出 50 张，另从未入队的 5,734 张中抽查 10 张。[任务 06 验收](06_validation.md) · [冻结模型](../../reports/risk_next/05_dfki_frozen/frozen.json) · [队列 JSON](../../reports/risk_next/07_review_demo/queue.json)

## 队列与证据

模型队列按分数降序取前 `min(50, 当批候选数)`，同分按公司、账套、分录号升序。每条记录保留分录主键、评分截止、分数、排名、该批入队门槛、模型版本及模型输入的可用时间。`source_keys` 可关联原表头及行号，`evidence` 随队列保留原始字段、借贷科目、历史窗口和中位数。可见审批、冲销关系也随证据记录。`source_files` 和 `batch.snapshot_id` 支持核对源文件及评分批次。分数决定先查哪张分录，复核人员依据证据确认结论。

抽查名额单独配置，默认 0。抽查从模型队列之外按批次、评分时点和固定种子作哈希排序并无放回选取，覆盖全部未入队分录，独立于风险分数。此例种子为 `7`，每张未入队分录的入样概率为 `10/5734`。队列汇总保留抽查分母与入样概率。[队列生成实现](../../src/metricpilot_v2/journal_review_queue.py)

**证据回查示例。** `DFKI4203 / GL / ad_6554` 在本批排第 1，分数为 `0.63935`，当批入队门槛为 `0.04919`。表头及第 1、2 行可按 `source_keys` 查到。分录本位币金额为 `41.42 EUR`，同借贷科目组合的历史金额中位数为 `208.37 EUR`，该组合在历史范围内出现的频率约为 `0.059%`。队列保留实际用于打分的输入和原始证据。[示例证据](../../reports/risk_next/07_review_demo/queue.json)

## 复核与回写

1. 从队列领取 `work_item_id`，回查表头、明细及可得业务资料。保留队列的 `queue_id` 和分录完整主键。
2. 在反馈 CSV 中，每次状态记录用自己的 `review_id`，记录状态、复核人和证据引用。有可测时长时填 `review_started_at` 与 `reviewed_at`。最终结论填 `confirmed_at` 和结果首次可读的 `label_available_at`。异常类别、影响金额和裁决引用沿用任务 03。影响金额与币种成对填写。
3. `writeback` 核对事件归属和时间顺序。重复送达的同一事件去重，同 ID 内容冲突会拒收。按任务 03 的规则保留待确认、未复核和裁决历史。后续分批反馈可用多个 `--feedback` 读入上次归档和本次新增记录，并指定一个新的输出目录。[标签契约](03_labels.md) · [反馈 CSV 样例](../../reports/risk_next/07_review_demo/simulated_feedback.csv)

回写输出 `feedback.csv` 为带队列及用时字段的事件归档，`reviews.csv` 可按任务 02、03 的正常入口作为该批复核来源，`review_report.json` 提供各 `labels_as_of` 时点的状态、时长和状态转移。回写报告覆盖队列与抽查项，完整批次接入 `reviews.csv` 后，其余分录按无可见反馈处理。同一队列与同一批输入重复执行可复现相同输出。[任务 03 兼容回写](../../reports/risk_next/07_review_demo/writeback/reviews.csv) · [阶段报告](../../reports/risk_next/07_review_demo/writeback/review_report.json)

## 合成批次验收

演练在队列生成后读取 DFKI 合成结论，为 60 张分录写出待确认和最终状态，共 120 条模拟事件。使用柏林时间说明阶段，文件统一输出 UTC。首次评分时，反馈尚不可读。最终 `reviews.csv` 通过原数据导入口校验，60 张有可判定结果，批内其余 5,724 张按未复核保留。

| 标签读取截止（柏林当地时间） | 模型队列异常 | 模型队列正常 | 模型队列待确认 | 模型队列未复核 | 抽查已判定 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2024-08-05 09:00 · 评分 | 0 | 0 | 0 | 50 | 0/10 |
| 2024-08-07 09:00 · 中途 | 13 | 19 | 16 | 2 | 0/10 |
| 2024-08-26 09:00 · 最终 | 18 | 32 | 0 | 0 | 10/10 |

`ad_6554` 的评分时间为 8 月 5 日 09:00，模拟查证结束为 8 月 6 日 09:08，模拟确认时间为当日 11:08，结论于 11:13 可读。全过程把评分、确认与结论可用时间分别保留。重复出现于待确认和最终事件的同一段查证用时只计一次。模型队列模拟查证耗时中位数为 14 分钟，抽查为 14 分半。已判定结论在三个回放阶段之间无重开或更改。抽查 10 张均为合成正常，样本量只支持验证流程。真实复核耗时、岗位权限和抽查成效需要业务工单支持。[阶段报告](../../reports/risk_next/07_review_demo/writeback/review_report.json)

## 复跑

从 v2 项目根执行。DFKI 原始数据及冻结模型按任务 05、06 的说明准备。`demo-feedback` 供合成演练生成模拟事件，实际复核直接提供填好的反馈 CSV。

```bash
uv run --frozen --extra journal-models python tools/review_journal_queue.py build \
  --input data/processed/risk_next/dfki_4203_holdout --batch-id dfki-close-2024-07 --period 2024-07 \
  --as-of 2024-08-05T09:00:00+02:00 --previous-as-of 2024-07-05T09:00:00+02:00 \
  --audit-sample-size 10 --audit-seed 7 --output reports/risk_next/07_review_demo/queue.json

uv run --frozen --extra journal-models python tools/review_journal_queue.py demo-feedback \
  --queue reports/risk_next/07_review_demo/queue.json --truth data/processed/risk_next/dfki_4203_holdout/reviews.csv \
  --output reports/risk_next/07_review_demo/simulated_feedback.csv

uv run --frozen --extra journal-models python tools/review_journal_queue.py writeback \
  --queue reports/risk_next/07_review_demo/queue.json --feedback reports/risk_next/07_review_demo/simulated_feedback.csv \
  --labels-as-of 2024-08-05T09:00:00+02:00 --labels-as-of 2024-08-07T09:00:00+02:00 \
  --labels-as-of 2024-08-26T09:00:00+02:00 --output reports/risk_next/07_review_demo/writeback
```

真实总账使用 `build --input-data-kind business` 记录业务数据来源及模型训练来源。Desert Hot Springs 的 507 张凭证已完成流程实测，入账来源和真实复核结论仍是上线阻塞项。[真实总账验收](07_dhs_production_acceptance.md)
