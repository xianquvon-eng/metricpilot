# 任务 03 · 月结分录复核标签

一张可评分分录对应一条标签。用 `company_id`、`ledger_id`、`journal_id` 关联任务 02 的 `scoring_objects` 和 `review_records`，保留月结批次 `batch_id`、评分快照 `as_of` 和独立的标签读取截止 `labels_as_of`。复核人员记录查证结论，审计负责人确认需跟进的事项。实际岗位、裁决权限和结果发布时间待业务确认。[任务 01 场景与时间边界](01_scope.md) · [任务 02 数据契约](02_data_contract.md)

## 标签字典

| 状态 | `review_status` | `target` | 判定口径 |
| --- | --- | ---: | --- |
| 已确认异常 | `confirmed_issue` | `1` | 依据查证材料确认存在需跟进的错记、重复入账或流程异常。 |
| 已复核正常 | `reviewed_normal` | `0` | 已完成查证并确认无需跟进。 |
| 待确认 | `pending` | 空 | 已开始查证，正等待证据或确认，或存在尚未裁决的相反结论。 |
| 未复核 | `unreviewed` | 空 | 截止时点明确记录为未复核，或无可读取的复核记录。`label_reason` 区分这两种情况。 |

源 `reviews.csv` 保留每次状态记录的 `review_id`、`reviewer_id`、`reviewed_at`、`confirmed_at`、`label_available_at`、`finding_code` 和 `evidence_ref`。最终结论须有复核人、复核时间、确认时间、证据引用，时间满足 `reviewed_at <= confirmed_at <= label_available_at`，最后一个时间取结论首次可读取时点。合成异常类别使用 `duplicate_posting`（重复入账），生产类别与源枚举待审计确认。

| `reviews.csv` 新增可选列 | 口径 |
| --- | --- |
| `impact_amount`、`impact_currency` | 成对填写证据支持的影响金额和三位大写币种代码。金额为非负十进制定点数，最多 18 位整数及 6 位小数。缺少可靠金额时两列留空，明确为零时填 `0` 并注明币种。样例金额来自裁决证据，借贷总额仍按任务 02 单独记录。 |
| `supersedes_review_ids` | 授权裁决来源标明当前最终结论替代哪些既有最终结论，单元格为复核记录 ID 的 JSON 数组。只引用同张分录内确认时间更早且读取时间不晚于本条的最终结论。无替代记录可留空。 |

旧版 `reviews.csv` 可直接使用。标签结果保留所选记录的 ID、复核时间和证据引用。`confirmed_at` 与 `label_available_at` 在单条标签上表示当前可判定结论的时间，待确认与未复核时为空。已确认异常同时带出所选记录的类别、影响金额与币种。`review_records` 保留该分录在截止时可见的所有记录，包括待确认详情、冲突来源和被替代的旧结论。

## 关联与裁决

1. 先按 `as_of` 固定可评分分录，之后只读取 `label_available_at <= labels_as_of` 的复核记录。复核来源缺失、文件仅有表头、分录无可见记录都保留候选，来源差异记录在 `review_source_state`。标签截止须等于或晚于评分截止。
2. 样例采用显式裁决规则。可见的裁决仅替代它引用的旧结论。两种相反的最终结论同时有效时，标为 `pending`，原因是 `conflicting_final_reviews`，不产生训练目标。保留双方及裁决证据。裁决记录进入系统后，才按剩余有效结论重新判定。跨分录、自引用、引用未确认记录或引用在裁决后才可读的记录会使导入失败。
3. 有效的最终结论一致时，取确认时间最近的一条，同刻按可用时间再按记录 ID 决定。复核时间明确晚于该最终确认的 `pending` 可把分录重新置为待确认，较早复核的迟到回填保留在记录中。无最终结论时，有待确认记录则保留待确认，否则标为未复核。

实际接入前，由审计负责人确认裁决权限、权威导出、冲突处理和重开规则。导入端校验记录、时序和引用，生产裁决权限由复核系统的导出流程核实。延迟基于当前选中的可判定结论，历史训练应按当时的 `labels_as_of` 重建快照，以复现当时的冲突和裁决状态。标签和完整交付的 `snapshot_id` 用于追踪结果来源。

## 复跑命令

从 v2 项目根执行，输出为 JSON。保留任务 02 的 `--as-of`，增加 `--labels-as-of` 读取标签。真实导出整理为任务 02 的目录结构后可用 `--input` 指定。导入拒收时，命令输出问题报告并以状态码 `2` 退出。

```bash
mkdir -p reports/risk_next
uv run --frozen python tools/check_journal_import.py \
  --batch-id close-2026-10 --period 2026-10 --as-of 2026-11-03T09:00:00+08:00 \
  --labels-as-of 2026-11-04T11:05:00+08:00 > reports/risk_next/03_labels_mature.json
```

冲突和裁决沿用同一批的四张业务表，并将复核表替换为[任务 03 合成复核记录](../../tests/fixtures/risk_next/reviews_task03.csv)。

```bash
mkdir -p .cache
delivery_dir=$(mktemp -d .cache/risk_next_03.XXXXXX)
cp tests/fixtures/risk_next/{journal_headers,journal_lines,approvals,reversals}.csv "$delivery_dir/"
cp tests/fixtures/risk_next/reviews_task03.csv "$delivery_dir/reviews.csv"
uv run --frozen python tools/check_journal_import.py --input "$delivery_dir" \
  --batch-id close-2026-10 --period 2026-10 --as-of 2026-11-03T09:00:00+08:00 \
  --labels-as-of 2026-11-05T10:20:00+08:00 > reports/risk_next/03_labels_conflict.json
uv run --frozen python tools/check_journal_import.py --input "$delivery_dir" \
  --batch-id close-2026-10 --period 2026-10 --as-of 2026-11-03T09:00:00+08:00 \
  --labels-as-of 2026-11-06T10:05:00+08:00 > reports/risk_next/03_labels_adjudicated.json
```

## 标签质量报告

合成回放固定 10 月月结的 3 张候选 `J016`、`J017`、`J018`，以下时间为 UTC+08:00。可判定覆盖率为（已确认异常 + 已复核正常）/ 当批可评分分录数。空批次覆盖率为 `null`。[质量汇总](../../reports/risk_next/03_label_quality.json)

| 标签读取截止 | 已确认异常 | 已复核正常 | 待确认 | 未复核 | 阳性数 | 可判定覆盖率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 11-03 09:00 · 评分 | 0 | 0 | 0 | 3 | 0 | 0/3（0%） |
| 11-03 14:05 · 首条查证记录可读 | 0 | 0 | 1 | 2 | 0 | 0/3（0%） |
| 11-04 11:05 · 初次标签成熟 | 1 | 1 | 0 | 1 | 1 | 2/3（66.7%） |
| 11-05 10:20 · 相反结论可读 | 0 | 1 | 1 | 1 | 0 | 1/3（33.3%） |
| 11-06 10:05 · 裁决可读 | 1 | 1 | 0 | 1 | 1 | 2/3（66.7%） |

初次成熟快照中，`J017` 和 `J018` 的确认到可读取间隔均为 5 分钟，评分到可读取间隔为 25 小时 5 分钟至 26 小时 5 分钟，中位数 25 小时 35 分钟。报告同时给出复核到可读取间隔的样本数、最小值、中位数和最大值。若结论在评分前已可读取，评分到可读取的间隔保留负数。原始合成样例的 1 条异常缺少影响金额，计入质量缺口。冲突样例中 `J017` 保留相反结论 `R017-2` 和 `R017-3`，裁决 `R017-4` 可读取后恢复为异常，记录影响金额 `48,000.00 CNY` 和裁决证据引用，`J016` 始终为未复核。[初次成熟快照](../../reports/risk_next/03_labels_mature.json) · [冲突快照](../../reports/risk_next/03_labels_conflict.json) · [裁决快照](../../reports/risk_next/03_labels_adjudicated.json)

## 实际数据缺口与后续输入

工作区目前缺少真实分录级复核结果和历史入队清单。上述数量、延迟和覆盖率均来自合成样例。要估计历史挑选偏差，需要同批全量候选及入队标记。可按批次和账套从未入队分录中随机抽取，记录各层的候选数、抽取数和抽取概率，沿用相同的查证标准。报告入队组及未入队抽查组各自的异常与未判定数量；分层汇总按抽取概率加权，并保留未判定样本对估计的影响。

任务 04 可继续使用任务 02 的 `scoring_objects` 验证特征时点。任务 05 使用本任务的分录主键、批次和历史标签快照与特征关联。已确认异常和已复核正常可作监督学习目标，待确认与未复核仍计入候选池和覆盖率。
