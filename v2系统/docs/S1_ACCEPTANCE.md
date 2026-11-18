# S1 验收记录：独立工程、契约与配置

**结论：S1 已完成。** 记录日期：2026-11-13。现在可以独立安装、校验配置并把最小样例转换成标准对象；检测器、评价器和生产数据适配器尚未实现。

## 交付文件

| 文件 | 内容 |
|---|---|
| [pyproject.toml](../pyproject.toml)、[uv.lock](../uv.lock)、[uv.toml](../uv.toml)、[.python-version](../.python-version) | 独立包、依赖锁、项目内缓存和 Python 3.12 选择 |
| [包入口](../src/metricpilot_v2/__init__.py) | 版本 0.1.0，导入不触发数据读取或分析 |
| [contracts.py](../src/metricpilot_v2/contracts.py) | 六类核心对象、Versions、质量/方向枚举、批次唯一性与指标数值校验 |
| [errors.py](../src/metricpilot_v2/errors.py) | 稳定错误码与携带对象键和原因的 ContractError |
| [config.py](../src/metricpilot_v2/config.py) | 安全 YAML 加载、配置与引用校验、路径边界及配置版本摘要 |
| [demo.yml](../configs/demo.yml) | 一个可加指标、一个比率指标、两个实体的完整配置 |
| [四行样例](../tests/fixtures/minimal_observations.csv) | 保留业务时间、可用时间、质量状态及比率分量 |
| [check_demo.py](../tools/check_demo.py) | 可运行的小样例校验及 JSON 输出，非生产适配器 |
| [test_contracts.py](../tests/test_contracts.py)、[test_config.py](../tests/test_config.py) | 正常输入、口径、时间、错误配置、隔离和路径的验证 |

具体字段和调用方法见 [S1 契约说明](S1_CONTRACTS.md)。

## 实际验证结果

- 本目录独立 `.venv` 安装成功，Python **3.12.14**；运行依赖 PyYAML **6.0.3**，开发测试 pytest **9.2.0**。S1 只声明当前实际需要的依赖，Polars/DuckDB 在后续使用时加入。
- 包导入指向 `v2系统/src/metricpilot_v2/__init__.py`；本环境中旧 `metricpilot` 包不可导入。`uv sync --frozen` 成功。
- S1 的 **56 项**参数化测试与 S0 的 **13 项**回归测试全部通过，合计 **69 passed**。
- 四行 fixture 转换成功，实体、指标与组件均保持完整；可人工核对总量 180、比率 180/14。改实体名、指标名和物理列名后继续使用相同代码通过。
- wheel 构建成功；检查包内容未包含缓存、数据或 S0 参照快照。在额外干净环境安装该 wheel 后，从项目外的 `/private/tmp` 成功导入包、定位项目根并加载 demo 配置。
- S0 的 **35 个**冻结对象完整性校验通过；本步没有修改 S0 冻结文件、预登记协议或旧版代码。

demo 的规范化配置标识：`187174b3755424ab82fb457c15fba5c40c32b6471891160f8b560071e9ade740`。这是配置版本，不是数据摘要或模型版本。

## 现在可复现的命令

从仓库根进入独立项目：

```bash
cd "v2系统"
uv sync --frozen
uv run python -c "import metricpilot_v2; print(metricpilot_v2.__file__)"
uv run python tools/check_demo.py
uv run pytest tests -q
python3 tools/freeze_reference.py --verify
uv build --wheel --out-dir dist
```

当前日志和检查结果保存在 `.cache/s1/`：`tests.log`、`sync.log`、`demo.json`、`environment.json`、`wheel_contents.json`、`wheel_installation.json`。这些为本地验证产物，不提交版本库；wheel 在 `dist/`。

## 尚未实现及下一步

S1 校验对象及声明，不生成基线或异常分数，不执行事件状态转移或归因。修订可见性选择、日历补齐、完整日到数及行级错误转质量报告在 S3 实现；评分与归因算法分别在 S4、S6 实现。输出路径访问会重查边界，但实际结果写入器尚未建立。

下一步是 **S2：生成确定性正常序列与注入真值，实现手工可核对的点级/事件级评价器**。在这一步完成前继续保持不接检测器的顺序。
