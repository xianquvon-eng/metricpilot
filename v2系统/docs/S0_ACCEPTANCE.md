# S0 数据与验收登记

日级监测在回放前登记来源、时间切分、可用时间假设、异常标签范围及工程门槛。S7 使用 Online Retail 历史回顾与两个共享单车来源。S8 使用三个独立来源及合成场景确认发布候选。[数据登记册](../configs/datasets/registry.json) · [预登记门槛](../configs/s0_protocol.json) · [S8 确认](S8_CONFIRMATION.md)

## 零售回放输入

Online Retail 用于历史回放及交易指标聚合验证。原表含 541,909 行，覆盖 2010-12-01 至 2011-12-09。数据缺少完整异常标签，回放报告可评分覆盖率和首报负担。[公开数据与署名](https://doi.org/10.24432/C5BW33) · [输入审计记录](S0_DATA_AUDIT.json)

从 `v2系统/` 运行以下命令，从公开档案恢复验收所用的 CSV。目标路径和 SHA-256 与 [S8 冻结清单](S8_CONFIRMATION_FREEZE.json) 一致。

```bash
mkdir -p .cache/retail
curl --fail --location \
  https://archive.ics.uci.edu/static/public/352/online+retail.zip \
  --output .cache/retail/online_retail.zip
uv run --frozen --with pandas==3.0.6 --with openpyxl==3.1.5 python - <<'PY'
from hashlib import file_digest
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile
import pandas as pd

target = Path("data/raw/reference_v1/data/raw/online_retail.csv")
freeze = json.loads(Path("docs/S8_CONFIRMATION_FREEZE.json").read_text())
expected = freeze["files"][target.as_posix()]
with ZipFile(".cache/retail/online_retail.zip") as archive:
    data = pd.read_excel(BytesIO(archive.read("Online Retail.xlsx")))
temporary = Path(".cache/retail/online_retail.csv")
data.to_csv(temporary, index=False)
with temporary.open("rb") as stream:
    if file_digest(stream, "sha256").hexdigest() != expected:
        raise ValueError("CSV digest differs from the confirmation input")
target.parent.mkdir(parents=True, exist_ok=True)
temporary.replace(target)
PY
```
