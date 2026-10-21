"""下载并准备第一周所需的原始数据。

主数据源：UCI Online Retail（2010-12 至 2011-12，英国在线零售商真实交易流水，约 54 万行）
可选升级：Olist 巴西电商（多表、品类维度更丰富，需自行从 Kaggle 下载）

用法：
    uv run prepare_data.py            # 下载 UCI 数据集
    uv run prepare_data.py --check    # 只检查数据是否就位
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
import zipfile
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
RAW_DIR = DATA_DIR / "raw"

UCI_ZIP_URL = "https://archive.ics.uci.edu/static/public/352/online+retail.zip"
EXPECTED_CSV = "online_retail.csv"

OLIST_REQUIRED = [
    "olist_orders_dataset.csv",
    "olist_order_items_dataset.csv",
    "olist_customers_dataset.csv",
    "olist_products_dataset.csv",
    "olist_order_payments_dataset.csv",
    "product_category_name_translation.csv",
]


def _progress(count: int, block_size: int, total: int) -> None:
    if total <= 0:
        return
    done = count * block_size
    pct = min(100.0, done * 100 / total)
    mb_done, mb_total = done / 1e6, total / 1e6
    sys.stdout.write(f"\r    下载中 {pct:5.1f}%  ({mb_done:.1f}/{mb_total:.1f} MB)")
    sys.stdout.flush()


def download_uci(overwrite: bool = False) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = RAW_DIR / "online_retail.zip"
    csv_path = RAW_DIR / EXPECTED_CSV

    if csv_path.exists() and not overwrite:
        print(f"✅ 已存在，跳过下载：{csv_path}")
        return csv_path

    print(f"→ 下载 UCI Online Retail：{UCI_ZIP_URL}")
    urllib.request.urlretrieve(UCI_ZIP_URL, zip_path, reporthook=_progress)
    print()

    print(f"→ 解压到 {RAW_DIR}")
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        print(f"    压缩包内容：{names}")
        zf.extractall(RAW_DIR)

    # UCI 压缩包内文件名历史上变过几次，这里统一重命名成 online_retail.csv
    if not csv_path.exists():
        candidates = [
            p for p in RAW_DIR.iterdir()
            if p.suffix.lower() in {".csv", ".xlsx"} and p.stem.lower() != "online_retail"
        ]
        if not candidates:
            raise FileNotFoundError(f"解压后没找到数据文件，请检查 {RAW_DIR} 的内容")
        src = candidates[0]
        if src.suffix.lower() == ".xlsx":
            print("→ 检测到 xlsx，转换为 csv（需要 pandas/openpyxl）")
            import pandas as pd

            df = pd.read_excel(src)
            df.to_csv(csv_path, index=False)
            src.unlink()
        else:
            src.rename(csv_path)

    size_mb = csv_path.stat().st_size / 1e6
    print(f"✅ 完成：{csv_path}  ({size_mb:.1f} MB)")
    return csv_path


def check_olist() -> list[str]:
    return [f for f in OLIST_REQUIRED if not (RAW_DIR / f).exists()]


def report() -> int:
    print("=" * 68)
    print("数据就位情况")
    print("=" * 68)

    uci = RAW_DIR / EXPECTED_CSV
    print(f"{'✅' if uci.exists() else '❌'} UCI Online Retail：{uci.name}")
    if not uci.exists():
        print("      → 运行 uv run prepare_data.py 下载")

    missing = check_olist()
    if not missing:
        print("✅ Olist 全部 6 张表就位（可切换到多表模型）")
    else:
        print(f"⬜ Olist（可选）：缺 {len(missing)} 个文件")
        print("      手动下载：https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce")
        print(f"      解压后把 csv 放到：{RAW_DIR}/")

    print("=" * 68)
    if not uci.exists() and missing:
        print("⚠️  没有任何可用数据，先下载 UCI 数据集。")
        return 1
    print("🎉 可以开始建表了：uv run init_warehouse.py")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="准备 MetricPilot 第一周数据")
    parser.add_argument("--check", action="store_true", help="只检查数据是否就位，不下载")
    parser.add_argument("--overwrite", action="store_true", help="强制重新下载")
    args = parser.parse_args()

    if not args.check:
        download_uci(overwrite=args.overwrite)
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
