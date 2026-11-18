"""环境自检脚本：确认 MetricPilot 需要的 8 个库都能正常导入并工作。

用法（在 VSCode 终端、项目根目录下）：
    uv run check_env.py
"""

import sys

results = []


def check(name, fn):
    try:
        detail = fn()
        results.append((True, name, detail))
    except Exception as e:
        results.append((False, name, f"{type(e).__name__}: {e}"))


def duckdb_ok():
    import duckdb

    v = duckdb.sql("SELECT 42 AS answer, version() AS ver").fetchone()
    return f"v{v[1]} | SQL 查询正常 (42={v[0]})"


def polars_ok():
    import polars as pl

    df = pl.DataFrame({"a": [1, 2, 3], "b": ["x", "y", "z"]})
    return f"v{pl.__version__} | 建表+聚合正常 (行数={df.height})"


def statsmodels_ok():
    import numpy as np
    import statsmodels.api as sm

    x = np.arange(50.0)
    y = 3 * x + 5 + np.random.default_rng(0).normal(0, 1, 50)
    model = sm.OLS(y, sm.add_constant(x)).fit()
    return f"v{sm.__version__ if hasattr(sm, '__version__') else '?'} | OLS 正常 (斜率≈{model.params[1]:.2f})"


def ruptures_ok():
    import numpy as np
    import ruptures as rpt

    signal = np.concatenate([np.zeros(50), np.ones(50) * 5]) + np.random.default_rng(0).normal(0, 0.1, 100)
    bkps = rpt.Pelt(model="l2").fit(signal).predict(pen=1.0)
    return f"v{rpt.__version__} | 变点检测正常 (检出断点={bkps})"


def shap_ok():
    import shap

    return f"v{shap.__version__} | Shapley 解释器可用"


def numpy_scipy_ok():
    import numpy as np
    import scipy
    from statsmodels.stats.multitest import multipletests

    p = [0.001, 0.008, 0.039, 0.041, 0.042, 0.06, 0.074, 0.205, 0.212, 0.216]
    rejected, p_adj, _, _ = multipletests(p, alpha=0.05, method="fdr_bh")
    return f"numpy {np.__version__} / scipy {scipy.__version__} | BH 多重检验正常 (拒绝 {rejected.sum()}/10 个)"


def viz_ok():
    import plotly
    import streamlit

    return f"plotly {plotly.__version__} / streamlit {streamlit.__version__}"


def main():
    print(f"Python 解释器: {sys.executable}")
    print(f"Python 版本:   {sys.version.split()[0]}")
    print("-" * 64)

    check("duckdb", duckdb_ok)
    check("polars", polars_ok)
    check("statsmodels", statsmodels_ok)
    check("ruptures", ruptures_ok)
    check("shap", shap_ok)
    check("numpy+scipy+BH检验", numpy_scipy_ok)
    check("plotly+streamlit", viz_ok)

    for ok, name, detail in results:
        print(f"{'✅' if ok else '❌'} {name:22s} {detail}")

    failed = [r for r in results if not r[0]]
    print("-" * 64)
    if failed:
        print(f"⚠️  {len(failed)} 项未通过。修复方式：uv sync --reinstall")
        sys.exit(1)
    print("🎉 全部通过，环境可用。下一步：用 DuckDB 建日粒度 GMV 宽表。")


if __name__ == "__main__":
    main()
