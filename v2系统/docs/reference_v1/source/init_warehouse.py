"""构建 MetricPilot 数据仓库：原始层（raw）→ 维度层（dim）→ 指标层（marts）。

设计原则：**把数据先整理成规范星型模型，下游的监控与归因都只依赖 marts 层**。
这样以后从 UCI 换成 Olist，只要重写 raw → dim 的映射，检测和归因代码一行都不用改
（这正是数据运营里"口径治理"的价值）。

用法：
    uv run init_warehouse.py            # 建库
    uv run init_warehouse.py --inspect  # 建库并打印数据质量报告
"""

from __future__ import annotations

import argparse
from pathlib import Path

import duckdb

ROOT = Path(__file__).parent
RAW_DIR = ROOT / "data" / "raw"
DB_PATH = ROOT / "data" / "metricpilot.duckdb"

UCI_CSV = RAW_DIR / "online_retail.csv"


def build_uci(con: duckdb.DuckDBPyConnection, csv_path: Path) -> None:
    """UCI Online Retail → 星型模型。"""

    # ---------- 原始层 ----------
    con.execute(f"""
        CREATE OR REPLACE VIEW raw_transactions AS
        SELECT
            InvoiceNo                            AS invoice_no,
            StockCode                            AS product_key,
            Description                          AS product_desc,
            CAST(Quantity AS BIGINT)             AS quantity,
            InvoiceDate                          AS invoice_ts,
            CAST(InvoiceDate AS DATE)            AS invoice_date,
            CAST(UnitPrice AS DOUBLE)            AS unit_price,
            CAST(CustomerID AS BIGINT)           AS customer_key,
            TRIM(Country)                        AS country
        FROM read_csv_auto('{csv_path.as_posix()}')
    """)

    # ---------- 维度层 ----------
    # 日期维：星期、是否周末、月份 —— 异常检测的基线就靠这几列
    con.execute("""
        CREATE OR REPLACE TABLE dim_date AS
        SELECT DISTINCT
            invoice_date                                   AS date_key,
            EXTRACT(year  FROM invoice_date)               AS year,
            EXTRACT(month FROM invoice_date)               AS month,
            EXTRACT(day   FROM invoice_date)               AS day,
            EXTRACT(dow   FROM invoice_date)               AS day_of_week,   -- 0=周日
            (EXTRACT(dow FROM invoice_date) IN (0, 6))     AS is_weekend,
            DATE_TRUNC('month', invoice_date)              AS month_start,
            DATE_TRUNC('week',  invoice_date)              AS week_start
        FROM raw_transactions
        WHERE invoice_date IS NOT NULL
    """)

    con.execute("""
        CREATE OR REPLACE TABLE dim_country AS
        SELECT
            country                        AS country_key,
            -- 英国占 91% 流水，单独标出：这是最典型的"大盘 vs 长尾"结构
            (country = 'United Kingdom')   AS is_home_market
        FROM (SELECT DISTINCT country FROM raw_transactions WHERE country IS NOT NULL)
    """)

    con.execute("""
        CREATE OR REPLACE TABLE dim_product AS
        SELECT
            product_key,
            ANY_VALUE(product_desc) AS product_desc,
            COUNT(DISTINCT invoice_no) AS invoice_count
        FROM raw_transactions
        WHERE product_key IS NOT NULL
        GROUP BY product_key
    """)

    con.execute("""
        CREATE OR REPLACE TABLE dim_customer AS
        SELECT
            customer_key,
            ANY_VALUE(country)     AS first_country,
            MIN(invoice_date)      AS first_order_date,
            MAX(invoice_date)      AS last_order_date,
            COUNT(DISTINCT invoice_no) AS order_count
        FROM raw_transactions
        WHERE customer_key IS NOT NULL
        GROUP BY customer_key
    """)

    # ---------- 指标层：事实表 ----------
    # 关键口径决策（面试会问）：
    #   revenue_gross = 含退货（保留负数量）
    #   revenue_net   = 剔除退货（仅 Quantity > 0）
    #   两者都要保留，因为"退货率上升"本身就是运营要监控的异动
    con.execute("""
        CREATE OR REPLACE TABLE fact_order_item AS
        SELECT
            invoice_no,
            product_key,
            customer_key,
            country,
            invoice_ts,
            invoice_date,
            CAST(EXTRACT(hour FROM invoice_ts) AS INTEGER) AS hour_of_day,
            quantity,
            unit_price,
            quantity * unit_price                          AS revenue_gross,
            CASE WHEN quantity > 0 THEN quantity * unit_price ELSE 0 END AS revenue_net,
            CASE WHEN quantity > 0 THEN quantity ELSE 0 END              AS units_sold,
            CASE WHEN quantity < 0 THEN -quantity ELSE 0 END             AS units_returned,
            (quantity < 0)                                 AS is_return,
            (customer_key IS NULL)                         AS is_guest,
            (unit_price <= 0)                              AS is_nonpositive_price
        FROM raw_transactions
        WHERE invoice_date IS NOT NULL
    """)

    # ---------- 指标层：日粒度宽表（第一周的核心产物）----------
    con.execute("""
        CREATE OR REPLACE TABLE mart_daily_country AS
        SELECT
            f.invoice_date                                     AS date_key,
            d.year, d.month, d.day_of_week, d.is_weekend, d.week_start, d.month_start,
            f.country,
            c.is_home_market,
            COUNT(DISTINCT f.invoice_no)                       AS orders,
            COUNT(DISTINCT f.customer_key)                     AS buyers,
            SUM(f.units_sold)                                  AS units_sold,
            SUM(f.units_returned)                              AS units_returned,
            SUM(f.revenue_net)                                 AS revenue,
            SUM(f.revenue_gross)                               AS revenue_gross,
            ROUND(SUM(f.revenue_net) / NULLIF(COUNT(DISTINCT f.invoice_no), 0), 2) AS avg_order_value,
            ROUND(SUM(f.units_returned) * 1.0
                  / NULLIF(SUM(f.units_sold) + SUM(f.units_returned), 0), 4)       AS return_rate
        FROM fact_order_item f
        JOIN dim_date    d ON f.invoice_date = d.date_key
        JOIN dim_country c ON f.country      = c.country_key
        GROUP BY 1,2,3,4,5,6,7,8,9
    """)


def inspect(con: duckdb.DuckDBPyConnection) -> None:
    line = "=" * 70

    print(line)
    print("一、数据质量问题（这些就是数据运营每天要处理的口径问题）")
    print(line)
    print(con.sql("""
        SELECT
            COUNT(*)                                                AS 总行数,
            SUM(is_return::INT)                                     AS 退货行,
            ROUND(SUM(is_return::INT) * 100.0 / COUNT(*), 2)         AS 退货占比pct,
            SUM(is_guest::INT)                                      AS 无客户ID行,
            ROUND(SUM(is_guest::INT) * 100.0 / COUNT(*), 2)          AS 无客户占比pct,
            SUM(is_nonpositive_price::INT)                          AS 非正价格行
        FROM fact_order_item
    """).df().to_string(index=False))

    print()
    print(line)
    print("二、各表规模")
    print(line)
    for t in ["raw_transactions", "dim_date", "dim_country", "dim_product",
              "dim_customer", "fact_order_item", "mart_daily_country"]:
        n = con.sql(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:22s} {n:>9,} 行")

    print()
    print(line)
    print("三、mart_daily_country 时间范围（注意末尾是否为不完整月份）")
    print(line)
    print(con.sql("""
        SELECT MIN(date_key) AS 最早, MAX(date_key) AS 最晚, COUNT(*) AS 分组数,
               COUNT(DISTINCT country) AS 国家数
        FROM mart_daily_country
    """).df().to_string(index=False))

    print()
    print("每月天数（用于识别不完整月份）：")
    print(con.sql("""
        SELECT month_start, COUNT(DISTINCT date_key) AS 天数,
               ROUND(SUM(revenue)/1e6, 2) AS 营收_百万
        FROM mart_daily_country
        GROUP BY 1 ORDER BY 1
    """).df().to_string(index=False))

    print()
    print(line)
    print("四、大盘 vs 长尾（英国占比）")
    print(line)
    print(con.sql("""
        SELECT
            is_home_market,
            COUNT(DISTINCT country)                     AS 国家数,
            ROUND(SUM(revenue)/1e6, 2)                  AS 营收_百万,
            ROUND(SUM(revenue) * 100.0 / (SELECT SUM(revenue) FROM mart_daily_country), 2) AS 占比pct
        FROM mart_daily_country GROUP BY 1 ORDER BY 3 DESC
    """).df().to_string(index=False))

    print()
    print(line)
    print("五、第一步成果：英国站日度营收序列（前 12 天）")
    print(line)
    print(con.sql("""
        SELECT date_key, day_of_week, is_weekend, orders, buyers,
               ROUND(revenue, 0) AS revenue, avg_order_value
        FROM mart_daily_country
        WHERE is_home_market
        ORDER BY date_key
        LIMIT 12
    """).df().to_string(index=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 MetricPilot 数据仓库")
    parser.add_argument("--inspect", action="store_true", help="建库后打印数据质量报告")
    args = parser.parse_args()

    if not UCI_CSV.exists():
        print(f"❌ 找不到数据文件：{UCI_CSV}")
        print("   先运行：uv run prepare_data.py")
        return 1

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(DB_PATH))

    print(f"→ 建库：{DB_PATH}")
    print("→ 构建 raw → dim → marts 三层模型")
    build_uci(con, UCI_CSV)

    rows = con.sql("SELECT COUNT(*) FROM fact_order_item").fetchone()[0]
    groups = con.sql("SELECT COUNT(*) FROM mart_daily_country").fetchone()[0]
    print(f"✅ 完成：fact_order_item {rows:,} 行，mart_daily_country {groups:,} 行（日 × 国家）")

    if args.inspect:
        print()
        inspect(con)

    con.close()
    print()
    print("下一步：uv run analyze_daily.py   # 看异动长什么样")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
