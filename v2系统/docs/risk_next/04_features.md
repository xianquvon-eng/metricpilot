# 任务 04 · 生成评分时可用的分录特征

每张可评分分录输出一行，以 `company_id`、`ledger_id`、`journal_id` 标识。沿用任务 02 的月结批次、`as_of`、借贷平衡与迟到归批口径。特征入口读取表头、借贷明细、审批及冲销关联。任务 03 的人工结论在任务 05 训练时按标签截止接入。[评分对象与时间边界](01_scope.md) · [导入数据契约](02_data_contract.md) · [复核标签](03_labels.md)

## 特征字典

| `values` 字段 | 计算口径与时间窗 | 源字段 | `feature_available_at` |
| --- | --- | --- | --- |
| `ledger_amount` | 本张分录的本位币借方合计。 | `journal_lines.ledger_debit`、`journal_headers.ledger_currency` | 表头及全部明细都可读取的 `ready_at`。 |
| `ledger_currency` | 本张分录的账套本位币。 | `journal_headers.ledger_currency` | 表头可用时间。 |
| `period_end_manual` | 手工分录且业务日期在原会计期间最后 3 个日历日内。补录沿用原期间及原业务日期。 | `journal_headers.source`、`business_date`、`accounting_period` | 表头可用时间。 |
| `account_combination_frequency` | 历史窗口内相同科目组合的分录数除以同范围的历史分录数。科目组合由去重排序后的借方科目集合与贷方科目集合组成。 | `journal_lines.account_code`、`ledger_debit`、`ledger_credit`，以及分录的入账及可用时间 | 有历史时取评分 `as_of`。无历史时值和时间均为空。 |
| `rare_account_combination` | 同范围至少有 3 张历史分录时，组合频率 ≤ 5% 则为真。 | 同上 | 可判定时取评分 `as_of`。历史不足时值和时间均为空。 |
| `amount_deviation_from_history` | 同组合至少有 3 张历史分录时，计算 `(当前本位币金额 − 历史中位数) / 历史中位数`。正值表示高于历史中位数。 | 同上，另取每张参考分录的 `ledger_debit` 合计 | 可计算时取评分 `as_of`。历史不足时值和时间均为空。 |
| `approval_status` | 截至评分时已发生且可读取的审批取业务发生时间最新的一条。同刻按可用时间、审批 ID 决定。没有可见审批时取 `unknown`。 | `approvals.approval_id`、`approval_result`、`occurred_at`、`available_at` | 已知时取表头与所选审批可用时间的最大值。未知状态按 `as_of` 记录。 |
| `reversal_role` | 截至评分时已发生且可读、对方表头亦可读的冲销关系。原单为 `original`，冲销单为 `reversal`，同时涉及两种关系为 `both`，无可见关系为 `unknown`。 | `reversals.original_journal_id`、`reversal_journal_id`、`occurred_at`、`available_at`，以及两端表头的 `available_at` | 取涉及的关系和表头可用时间的最大值。未知状态按 `as_of` 记录。 |

历史窗口按当前分录的 `posted_at` 向前取 90 天，每天按 24 小时计。包含窗口起点，排除当前入账时刻及之后的分录。参考分录须同公司、同账套、同本位币，原会计期间不晚于批次期间，且截至 `as_of` 表头和全部明细均可读取并通过平衡检查。同一批次内更早入账且及时可见的分录也能纳入。此前已评分的分录仍可提供历史。缺审批文件和无可见审批事件均映射为 `unknown`，来源覆盖可通过任务 02 的质量报告核对。

3 个期末日、90 天历史窗口、最少 3 张参考分录与 5% 稀有阈值是本版试点口径，记录在输出 `definition`。频率为零表示窗口内已有历史，其中没有匹配组合。`null` 表示缺少计算或判定所需历史。试接时需核实实际交付在窗口内的覆盖范围。

## 输出与追溯

- `features` 内每行包含分录主键、原会计期间、跨期标记、`ready_at`、`values` 和各字段对应的 `feature_available_at`。命令行统一输出 UTC 时间，精确金额及金额偏离以 JSON 十进制字符串表示。
- `evidence` 带回表头、借贷行及其可用时间，保留科目集合、历史范围和计数、匹配组最近完整可用时间、金额中位数、所选审批 ID 以及冲销关联和对方表头可用时间。历史组可按 `history_scope`、`posted_at` 区间和 `as_of` 在原交付复算。
- `batch.snapshot_id` 追溯生成特征所读的业务文件交付。新数据追加后交付摘要会改变。同一 `as_of` 的回放验收比较整行 `features`，涵盖数值、时间和证据。

## 运行入口

从 v2 项目根执行。`--features` 直接从任务 02 的规范 CSV 生成特征，所有可评分对象按同一 `as_of` 处理。使用 `--input` 指定一份包含当批和历史分录的交付目录。只用任务 02 默认样例运行时，`J017` 只有 `J016` 一张匹配历史，金额偏离保留为空。下例添加两张 9 月历史分录，金额分别为 `12,000 CNY` 和 `24,000 CNY`。[合成历史表头](../../tests/fixtures/risk_next/journal_history_headers.csv) · [合成历史明细](../../tests/fixtures/risk_next/journal_history_lines.csv)

```bash
mkdir -p .cache reports/risk_next
delivery_dir=$(mktemp -d .cache/risk_next_04.XXXXXX)
cp tests/fixtures/risk_next/{journal_headers,journal_lines,approvals,reversals}.csv "$delivery_dir/"
tail -n +2 tests/fixtures/risk_next/journal_history_headers.csv >> "$delivery_dir/journal_headers.csv"
tail -n +2 tests/fixtures/risk_next/journal_history_lines.csv >> "$delivery_dir/journal_lines.csv"

uv run --frozen python tools/check_journal_import.py --input "$delivery_dir" --features \
  --batch-id close-2026-10 --period 2026-10 --as-of 2026-11-03T09:00:00+08:00 \
  > reports/risk_next/04_october_features.json
uv run --frozen python tools/check_journal_import.py --input "$delivery_dir" --features \
  --batch-id close-2026-11 --period 2026-11 --as-of 2026-12-03T09:00:00+08:00 \
  --previous-as-of 2026-11-03T09:00:00+08:00 > reports/risk_next/04_november_features.json
uv run --frozen pytest tests/test_journal_features.py -q
```

## 时间边界回放

同一份 10 月候选集由 `J016`、`J017`、`J018` 组成。固定 `as_of` 为 **11 月 3 日 09:00（UTC+08:00）**，在初始交付中追加审批回填、迟到分录 `J019`、迟到明细 `J020`、冲销关系，并加入一张 9 月已经入账但末行 09:01 才可读的分录 `JLATE`。3 张候选的整行特征、时间与证据逐项一致。

| 核对项 | 实测结果 |
| --- | --- |
| `J017` 期末手工与金额 | 原期间为 10 月，业务日期 10 月 31 日，期末手工为真。本位币金额为 ‘48,000 CNY`，10 月 31 日 18:05 整单可读。 |
| `J017` 组合频率和金额偏离 | 可见历史 `J014`、`J015`、`J016` 均匹配该借贷科目组合，频率 3/3，金额中位数为 `24,000 CNY`，当前金额高出 100%。 |
| `J018` 外币账务 | 美元借方按总账本位币折算取 `710 CNY`。此前同范围的 4 张分录无匹配组合，组合频率为 0，稀有为真，金额偏离为空。 |
| 历史明细延迟 | 将读取截止推进至 09:01 时，`JLATE` 首次进入 `J017` 的参考窗口，匹配数变为 4，中位数变为 `36,000 CNY`。 |
| 审批迟到 | `J017` 在原截止时为 `unknown`，09:19:59 回放为 `submitted`，09:20 起为 `approved`，可回查 `A017-2`。 |
| 冲销及后续批次 | `J017` 在 11 月 4 日 11:34:59 时冲销未知，11:35 起可回查冲销关系。11 月批次接收 `J019` 和 `J020`，保留原会计期间。`J019` 已可识别为冲销单。 |

固定截止、延迟到数、审批事件先后、冲销对方表头可见性、历史起止边界、跨公司账套与币种隔离均已验证。[10 月特征](../../reports/risk_next/04_october_features.json) · [11 月特征](../../reports/risk_next/04_november_features.json) · [时间边界回放](../../reports/risk_next/04_feature_replay.json)

## 任务 05 的输入

按 `batch_id`、评分 `as_of` 和分录主键将特征行与任务 03 的标签快照关联，并对账两边候选集合。训练时按相应历史截止取可判定标签，规则与候选模型沿用任务 01 的同一复核预算。当前验证基于合成账套，真实的可见时间、历史覆盖和期末窗口仍需用实际总账导出核实。
