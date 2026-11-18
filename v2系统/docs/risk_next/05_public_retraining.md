# 任务 05 · 用公开总账数据再训练

本轮采用德国人工智能研究中心（DFKI）发布的合成总账。发布文件通过 Zenodo MD5 校验，包含 **102,429 张分录、256,232 行明细**，按 CC BY 4.0 发布。训练和开发使用同一来源内按时间分开的批次。[Zenodo 数据](https://doi.org/10.5281/zenodo.22014653) · [数据说明](https://pmc.ncbi.nlm.nih.gov/articles/PMC13599566/)

## 候选数据

| 数据 | 核对结果 | 来源 |
| --- | --- | --- |
| DFKI General Ledger Data | 有分录 ID、完整借贷行、会计日期、入账时间及注入异常标记，适合现有分录级时序训练。 | [发布记录](https://doi.org/10.5281/zenodo.22014653) |
| Würzburg ERPsim | 发布方提供 5 次 ERP 仿真的原始及聚合数据。核对其中一份作者仓库聚合 CSV 的 36,778 行，包含多种交易类型及录入时分秒，表头缺会计日期，未用它切分月结训练。 | [大学发布页](https://www.informatik.uni-wuerzburg.de/en/datascience/projects/machine-learning-for-cyber-security-fraud-detection/deepscan-concluded/erp-fraud-data/) · [聚合样本](https://github.com/LSX-UniWue/ERP-fraud-mas/tree/master/ml-framework/data/erp_fraud) |
| Synthetic CFO SAP ECC 样例 | 18 张表合计 12,028 行，含 38 条标记的欺诈记录，异常键跨多个业务表，整单标签需另作核对。公开样例适用评估和非商业研究条款。 | [数据卡](https://huggingface.co/datasets/syntheticcfo/synthetic-cfo-sample) · [发布条款](https://app.syntheticcfo.com/terms) |

## 导入与切分

按 `posting_id` 合并整单，使用 `posting_date` 对应原会计期间和业务日期，取同单最迟的 `entered_date` 作为整单入账与可读时间。源时间按 `Europe/Berlin` 解析，金额按 EUR 分位核对借贷平衡。论文描述由模拟用户入账，因此使用手工来源口径，期末手工特征在本数据上主要表达会计日期是否接近期末。审批和冲销关系保持未知。[字段说明](https://pmc.ncbi.nlm.nih.gov/articles/PMC13599566/) · [导入代码](../../tools/prepare_dfki_journals.py)

每单以任一明细的 `label=1` 形成合成阳性，`marking` 只保留作标签证据。两类标签均模拟在整单可读后 14 天发布。部分异常按预先设计的审计规则注入，且来源缺少实际复核时间和确认影响金额。开发指标反映本公开合成来源的效果，高金额检出列缺少测量依据。[导入质量](../../data/processed/risk_next/dfki_4203_development/source_quality.json) · [数据局限](https://pmc.ncbi.nlm.nih.gov/articles/PMC13599566/)

截至 2024 年 6 月，纳入准备范围的 75,458 张分录均通过金额及借贷完整性检查。其中 2023 年 1–3 月提供历史参考，2023 年 4–12 月训练，2024 年 1–6 月开发。2024 年 7–12 月的 26,971 张按原会计期间预留。实验使用次月 5 日 09:00 的月结快照，训练标签截止 2024 年 1 月 25 日 09:00，开发标签截止 7 月 25 日 09:00，均为柏林当地时间。[实验配置](../../configs/risk_next/05_dfki_protocol.json)

使用任务 05 的规则、逻辑回归及梯度提升树。每批三种方法各复核 50 张，同分按公司、账套、分录号排序。训练使用现有候选特征集，开发选择适合该来源的候选。原 120 张合成演示与本轮数据来源、名额不同，分别评估。[任务 05 口径](05_models.md)

## 再训练结果

最终训练使用 **41,804 张分录**，其中合成异常 319 张。开发集 **24,357 张分录**，其中合成异常 215 张。六个月每月复核 50 张，三种方法各用 300 个名额，判断口径一致。[开发明细](../../reports/risk_next/05_dfki_frozen/development.json)

| 方法 | 命中异常 | 入队正常 | 每百次复核命中 | 已知异常召回率 |
| --- | ---: | ---: | ---: | ---: |
| 任务 05 演示规则 | 3 | 297 | 1 | 1.4% |
| 逻辑回归 | 48 | 252 | 16 | 22.3% |
| 梯度提升树 | 60 | 240 | 20 | 27.9% |

梯度提升树在同额开发比较中命中最多，比逻辑回归多命中 12 张，仍漏掉 155 张已知异常。两个模型均选定核心特征集，由期末手工、科目组合频率、稀有标志和历史金额偏离构成。任务 06 可使用冻结的梯度提升树和预留月份做独立对照。当前指标来自合成开发数据，实际同额复核表现还需业务标签验证。[模型冻结记录](../../reports/risk_next/05_dfki_frozen/frozen.json)

后续已用冻结模型完成预留月份的独立比较，记录每月 Top 50 与 Top 20 的精确率、召回和分组漏检。[留出验收结果](06_validation.md)

## 复跑

从 v2 项目根执行。发布 CSV 的 MD5 为 `d7659d06a9bde1c4133ba7caeffe2a4c`，转换工具会在导入前校验。评分继续使用任务 05 的 `score`，用 `--frozen reports/risk_next/05_dfki_frozen` 指定本轮模型。[发布文件](https://zenodo.org/records/22014653/files/journal_entries_4203.csv?download=1) · [复跑入口](../../tools/compare_journal_models.py)

```bash
uv run --frozen --extra journal-models python tools/prepare_dfki_journals.py
uv run --frozen --extra journal-models python tools/compare_journal_models.py develop \
  --input data/processed/risk_next/dfki_4203_development \
  --protocol configs/risk_next/05_dfki_protocol.json \
  --output reports/risk_next/05_dfki_frozen
```
