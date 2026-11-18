# MetricPilotX 系统运作流程

本文说明 MetricPilotX 如何从当前的电商指标监控项目，演进为可配置的多数据集业务时间序列监控 Web App。

**阅读方式：**先看目标系统总图，再看单次检测与离线评估流程，最后对照当前代码确认实现边界。所有 Mermaid 代码块均可在 GitHub Markdown 中渲染。

> **状态说明：**目标架构图中的绿色表示有现有能力可复用，蓝色表示需要新增或重构，灰色表示需要用户或业务人员确认。目标架构的连线表示拟建设的数据流，不代表当前已自动串联。当前看板读取本地 DuckDB 与分析报告；通用上传、自动选型、通用任务管理尚未实现。

## 1. 目标系统总图

[查看或下载总览 SVG](figures/metricpilot-target.svg)

```mermaid
flowchart LR
    USER["用户上传业务数据<br/>第一阶段支持 CSV 与 Excel"]

    subgraph INGEST["01 · 数据接入与统一口径"]
        direction TB
        MAP["字段映射<br/>时间 / 实体 / 指标 / 维度"]
        QUALITY{"数据是否可分析？<br/>检查时间、重复、缺失与完整性"}
        FIX["返回质量报告<br/>修正映射或数据后重新提交"]
        SEMANTIC["确认指标语义<br/>聚合方式、单位、分子分母、营业日历"]
        SERIES["统一时间序列<br/>timestamp / entity / metric / value<br/>保留质量标记及可选维度"]
        MAP --> QUALITY
        QUALITY -->|需要修正| FIX
        FIX --> MAP
        QUALITY -->|可以分析| SEMANTIC
        SEMANTIC --> SERIES
    end

    subgraph ENGINE["02 · 历史适配与异常检测"]
        direction TB
        PROFILE["分析历史特征<br/>频率 / 周期 / 趋势<br/>稀疏度 / 历史长度"]
        ROUTE["选择候选检测方案<br/>保留默认方案与人工覆盖入口"]
        ROBUST["稳健基线检测<br/>日历匹配中位数 + MAD"]
        OTHER["扩展检测器<br/>趋势预测 / 稀疏序列 / 多变量关系"]
        CALIBRATE["使用历史前缀适配与校准<br/>固定版本后处理后续时间点"]
        SCORE["统一检测结果结构<br/>异常分数 / 基线 / 偏差 / 有效性"]
        POLICY["告警策略<br/>业务量级、方向、阈值与级别<br/>有效 p 值条件下使用多重检验校正"]
        DRIFT["持续偏移观察<br/>CUSUM 附加通道"]
        PROFILE --> ROUTE
        ROUTE --> ROBUST
        ROUTE --> OTHER
        ROBUST --> CALIBRATE
        OTHER --> CALIBRATE
        CALIBRATE --> SCORE
        SCORE --> POLICY
        SCORE --> DRIFT
    end

    subgraph EXPLAIN["03 · 告警组织与解释"]
        direction TB
        EVENTS["整理待查事件与观察项<br/>控制重复通知，保留原始告警"]
        DIMCHECK{"是否具备归因所需信息？<br/>维度覆盖与指标可加性检查"}
        ATTR["维度分解与明细下钻<br/>比率指标单独拆分子分母"]
        BASIC["基础异常解释<br/>实际值、基线、方向、持续时间"]
        VIEW["Web App 展示与导出<br/>总览 / 告警 / 归因 / 评估"]
        REVIEW["业务复核<br/>确认是否可行动、补充原因与标签"]
        EVENTS --> DIMCHECK
        DIMCHECK -->|满足条件| ATTR
        DIMCHECK -->|信息不足| BASIC
        ATTR --> VIEW
        BASIC --> VIEW
        VIEW --> REVIEW
    end

    USER --> INGEST
    INGEST -->|统一序列与业务配置| ENGINE
    ENGINE -->|告警与漂移观察结果| EXPLAIN
    EXPLAIN -.->|复核标签进入离线评估，审核后发布新版本| ENGINE

    classDef reusable fill:#ecfdf5,stroke:#15803d,color:#14532d,stroke-width:1.5px
    classDef planned fill:#eff6ff,stroke:#2563eb,color:#1e3a8a,stroke-width:1.5px
    classDef human fill:#f3f4f6,stroke:#6b7280,color:#1f2937,stroke-width:1.5px
    class ROBUST,DRIFT,ATTR,BASIC,VIEW reusable
    class USER,MAP,QUALITY,FIX,SERIES,PROFILE,ROUTE,OTHER,CALIBRATE,SCORE,POLICY,EVENTS,DIMCHECK planned
    class SEMANTIC,REVIEW human
```

### 各阶段输入与输出

| 阶段 | 输入 | 主要处理 | 输出 |
|---|---|---|---|
| 数据接入 | 用户文件、字段含义 | 识别字段、解析时间与时区、检查重复和缺失 | 映射配置、质量报告 |
| 语义配置 | 指标定义、日历、业务规则 | 确认聚合方式、分母、零值与缺失含义 | 带版本的指标配置 |
| 序列准备 | 明细或已聚合指标 | 按确认的规则聚合、建立时间轴、保留质量标记 | 统一时间序列与可选维度数据 |
| 历史适配 | 可用历史区间 | 提出周期与方法候选，完成历史拟合及阈值校准 | 检测器、参数与校准版本 |
| 异常检测 | 当前值与此前可见历史 | 计算基线、分数、方向和偏差 | 逐时间点检测结果 |
| 告警策略 | 检测结果、业务门槛 | 分级、限制重复通知、组织观察项 | 待查事件与观察列表 |
| 解释归因 | 告警、维度与明细 | 检查可加性、拆贡献、核对分子分母、下钻 | 可复核的证据与排查入口 |
| 展示复核 | 检测及解释结果 | 筛选、展示、导出、业务确认 | 报告、标签与人工复核记录 |

**统一输入的边界：**已聚合时间序列可以直接用于检测；原始交易数据还需要明细适配器。只有实体汇总数据时，可以提供异常解释；维度贡献和客户/SKU 下钻需要相应数据支持。

## 2. 单个时间点如何触发告警

下图是拟通用化的检测决策流程。现有实现提供其中的稳健基线、量级门槛、FDR、告警分级与 CUSUM 组件。

[查看或下载检测流程 SVG](figures/metricpilot-detection.svg)

```mermaid
flowchart TB
    START["取某实体、某指标、某时间点的数据"]
    Q{"是否为应检测且完整的观测？"}
    SKIP["记录排除原因<br/>未到数 / 非营业 / 数据错误"]
    HISTORY{"历史长度与业务量级是否足够？"}
    WAIT["标记暂不可评分<br/>预热不足 / 分母过小 / 基线无效"]
    BASE["使用此前可见历史计算基线与尺度<br/>当前稳健方案：中位数与 MAD，加尺度下限"]
    S["输出分数与偏差<br/>z = 实际值减基线，再除以尺度"]
    P{"是否有适用且校准有效的 p 值？"}
    BH["按同一时间点的检验族执行 BH-FDR"]
    TH["采用已校准阈值<br/>记录分数和超阈状态"]
    TIER["结合方向、量级和偏差分级<br/>P0 / P1 / P2 / 无告警"]
    C["在适用分数上计算双侧 CUSUM<br/>单独记录持续偏移观察项"]
    SAVE["保存检测、告警与观察结果<br/>保留数据与配置版本"]
    END["页面读取结果<br/>支持筛选、解释、下钻与导出"]

    START --> Q
    Q -->|否| SKIP
    Q -->|是| HISTORY
    HISTORY -->|否| WAIT
    HISTORY -->|是| BASE
    BASE --> S
    S --> P
    P -->|是| BH
    P -->|否| TH
    BH --> TIER
    TH --> TIER
    S --> C
    TIER --> SAVE
    C --> SAVE
    SKIP --> SAVE
    WAIT --> SAVE
    SAVE --> END
```

### 关键规则

1. **时间边界明确。**在线检测只读取当时可见历史；拟合、标准化和阈值校准也遵守该边界。回顾性分析可另设模式并标明。
2. **缺失含义明确。**真实零值、非营业、尚未到数与采集失败分别处理；填零需要业务依据。
3. **比率口径明确。**客单价、转化率先分别聚合分子分母，再计算比率。去重人数需保留去重能力；库存、余额等快照指标使用明确的时间聚合规则。
4. **分数含义明确。**统一输出字段不代表不同算法分数天然可比。当前稳健 Z 的 p 值来自正态近似；拓展数据源后需要验证该近似。BH-FDR 还依赖有效 p 值及相应检验假设，不直接接收任意归一化分数。
5. **业务影响明确。**统计异动与业务受损分别表达。已知促销、真实大单和采集错误可能都产生高分，处置方式由监控目标与业务复核决定。
6. **证据不足可退出。**历史不足、基线无效或数据不完整时，返回具体原因，保留可用范围。

## 3. 如何证明系统适用于更多数据集

这是独立的离线验证流程。图中的 F1、延迟、salience、跨数据集留出与反馈审核属于拟补充能力；当前已有事实层注入、事件召回与归因 top-1 评估。

[查看或下载评估流程 SVG](figures/metricpilot-evaluation.svg)

```mermaid
flowchart TB
    DATA["建立异质数据集集合<br/>覆盖周期、趋势、稀疏度与异常类型"]
    SPLIT["先按数据集留出最终测试集<br/>各序列内部再按时间划分历史与测试区间"]
    DEV["开发与验证数据<br/>设计方法、选择参数与校准阈值"]
    FREEZE["冻结检测流程和版本<br/>预先规定新数据可使用的历史前缀"]
    GT{"测试标签是否充分？"}
    LAB["真实异常与正常标注<br/>定义时间点或事件匹配规则"]
    INJ["受控注入与配对对照<br/>保留事件、日期、类型、幅度与影响维度"]
    RUN["所有候选方案执行同一协议<br/>相同输入、适配预算与判定规则"]
    METRICS{"按任务的标签条件选择评价"}
    FULL["标签充分：计算 Precision / Recall / F1<br/>事件延迟、计算耗时与告警负担"]
    PART["标签有限：报告注入事件召回与延迟<br/>非注入背景告警量；可选注入标签 salience"]
    ANALYZE["分数据集、分异常类型分析<br/>报告平均、分布、失败场景与适用边界"]
    ACCEPT{"是否达到预设验收标准？"}
    RELEASE["发布已验证的检测流程版本<br/>保存数据清单、参数与评估报告"]
    REVISE["返回开发集修改方法<br/>已查看的测试结果作为反馈，另留新确认集"]

    DATA --> SPLIT
    SPLIT --> DEV
    DEV --> FREEZE
    FREEZE --> GT
    GT -->|充分| LAB
    GT -->|缺少完整真值| INJ
    LAB --> RUN
    INJ --> RUN
    RUN --> METRICS
    METRICS -->|标签充分| FULL
    METRICS -->|标签有限| PART
    FULL --> ANALYZE
    PART --> ANALYZE
    ANALYZE --> ACCEPT
    ACCEPT -->|通过| RELEASE
    ACCEPT -->|未通过| REVISE
    REVISE -.-> DEV
```

- **统一协议：**提前约定什么算目标异常、按点还是按事件评价、允许多大延迟，以及重复告警如何计数。
- **F1 的前提：**需要可靠的真实标签。非注入时段仍可能包含真实异动，其告警量不能全部直接称为误报。
- **延迟与漏检：**报告已检出事件延迟时，同时报告漏检数量；可增加“1 天内召回”等有时间限制的事件召回。
- **Salience 的定位：**带标签的辅助诊断，用于观察分数突出程度。注入标签计算的结果反映注入信号与背景的差异。
- **训练污染与实验真实性：**注入设计应检查是否改变非营业日、后续基线或实体划分；核对渐变代码是否与声明的增长方式一致。
- **推广证据：**同一数据集内切分能验证时间外推；完整留出新数据集，才能进一步检验跨数据集适应能力。
- **复现信息：**保存源数据标识、代码版本、配置版本、时间切分、注入清单、随机种子、硬件和计时范围。

## 4. 当前项目实际如何运行

以下为现有本地流程。脚本依次执行，Web 看板读取分析产物并按需调用归因内核；看板的刷新按钮清理读取缓存，不会重新执行分析脚本。

[查看或下载当前链路 SVG](figures/metricpilot-current.svg)

```mermaid
flowchart TB
    RAW["prepare_data.py<br/>下载并准备 UCI 交易 CSV"]
    WAREHOUSE["init_warehouse.py<br/>raw 视图、日期/国家/商品/客户维表<br/>交易事实表、日度国家指标表"]
    DB[("data/metricpilot.duckdb")]
    CFG["metrics.yml<br/>日历、实体、基线、量级门槛与告警配置"]
    MON["analyze_country.py + core.py<br/>实体聚合、滚动基线、稳健打分<br/>逐日 FDR、分级、CUSUM 与慢性标注"]
    REP["reports/<br/>告警 CSV、漂移 CSV、监控摘要与日报"]
    ATTR["analyze_attribution.py + attribution.py<br/>建归因指标表、份额分解、窗口归因<br/>客户/SKU 下钻与客单价拆分"]
    AR["归因演示报告"]
    EVAL["inject_eval.py<br/>复制事实层到评估库、注入事件<br/>重建指标表并复用检测与归因内核"]
    ER["评估库与注入评估报告<br/>事件召回、CUSUM 命中与归因 top-1"]
    APP["app.py + app_pages<br/>监控总览 / 告警中心 / 归因下钻 / 注入评估"]

    RAW --> WAREHOUSE --> DB
    DB --> MON
    CFG --> MON
    MON --> REP
    DB --> ATTR
    CFG --> ATTR
    ATTR -->|在主库建立归因指标表| DB
    ATTR --> AR
    DB --> EVAL
    CFG --> EVAL
    EVAL --> ER
    REP --> APP
    ER --> APP
    DB -->|按需读取指标、维度和明细| APP
    CFG --> APP
```

### 当前实现的边界

| 项目 | 当前状态 | 通用化需补充 |
|---|---|---|
| 接入 | UCI 电商 CSV 与固定建库脚本 | 文件上传、字段映射、多种数据适配器 |
| 指标语义 | YAML 配置与代码共同定义，部分字段和聚合逻辑固定 | 通用 MetricSpec、配置校验、可替换聚合器 |
| 基线 | 最近 8 个同星期历史观测，中位数与 MAD | 数据集日历、不同周期与方法适配 |
| 告警 | 逐日 BH-FDR、P0/P1/P2、长尾封顶、慢性标注 | 校准验证、通用分级策略与事件匹配 |
| 漂移 | CUSUM 写入独立观察报告，保留既有告警级别 | 与通用结果结构和页面统一集成 |
| 事件归并 | P0/P1 按日期归并，降低展示负载 | 基于实体、时间和业务证据的事件组织；同日不保证同源 |
| 归因 | 国家、客户类型、商品份额法及明细下钻 | 维度发现、覆盖与可加性检查 |
| 评估 | 单市场、单 SKU 的 14 个注入事件 | 独立数据集留出、延迟、基线对比与标签充分时的 F1 |
| Web | 本地 Streamlit 四页看板，读取已有产物 | 用户数据隔离、后台任务状态与结果版本管理 |
| LLM | 规划中的功能 | 如引入，基于已计算证据生成解释，并保留来源 |

**需要注意的实现细节：**当前滚动窗口按最近同星期观测数量截取，遇到缺失周会超过名义 56 天；常规评分主要排除配置的非营业星期和显式排除日期，YAML 中其他日历说明未全部成为通用执行规则。订单数的商品层贡献会因跨 SKU 重复计数而失去可加性，当前看板已限制该组合。不同维度分别解释同一个总偏差，跨维度贡献不能再相加；份额法提供结构分解，业务原因需要进一步复核。

## 5. 建议建设顺序

1. **接入与语义：**统一时间序列输入、MetricSpec、配置校验，保留当前数据源适配器。
2. **通用检测接口：**统一检测结果字段、历史边界、质量状态与版本；默认复用当前稳健方法。
3. **离线评估：**增加检出延迟与基线对比，引入不同来源的数据集，冻结最终测试协议。
4. **Web 任务流程：**实现上传、映射、规则确认、任务执行、结果读取与导出。
5. **能力扩展：**根据已发现的失败场景增加检测器；用留出数据验证后，再扩大产品支持范围。

## 6. 代码与流程对应

| 模块 | 当前文件 |
|---|---|
| 数据准备与建库 | [prepare_data.py](../prepare_data.py)、[init_warehouse.py](../init_warehouse.py) |
| 业务与监控配置 | [metrics.yml](../metrics.yml) |
| 检测内核 | [core.py](../src/metricpilot/core.py) |
| 告警、观察报告与日报 | [analyze_country.py](../analyze_country.py) |
| 归因内核与演示 | [attribution.py](../src/metricpilot/attribution.py)、[analyze_attribution.py](../analyze_attribution.py) |
| 注入评估 | [inject_eval.py](../inject_eval.py) |
| 看板入口与页面 | [app.py](../app.py)、[app_pages](../app_pages) |
| 看板视图与读取缓存 | [dashboard.py](../src/metricpilot/dashboard.py)、[dashboard_data.py](../src/metricpilot/dashboard_data.py) |
| 页面操作与统计边界 | [FRONTEND.md](FRONTEND.md) |

流程图源文件位于 `docs/figures/metricpilot-*.mmd`，SVG 为对应的静态预览。编辑时以本文 Mermaid 代码块为准，同步更新源文件与预览。
