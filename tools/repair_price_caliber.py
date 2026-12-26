# Copyright https://aquantai.hongsu.top/

"""把 prices.parquet 的 open / high 补齐成"四列同口径"（6.1.1 第 5 条）。

背景（2026-11-14 发现，见规格 9.2 末段）：
  · `close` / `low` 一直是后复权；`close_raw` / `prev_close_raw` 是不复权；
  · `open` / `high` 在 2010-2025 段**停在不复权**（`fetch_prices` 早期只换了两列），
    2026 段则是后复权（重取之后修对了）。
  后果：16 年回放里"用 open 比 prev_close_raw"恰好两边都是原始价，歪打正着能跑；
  2026 段 open 变成后复权，同一个比较就变成"19.94 ≥ 10.08"，**228 张买单被误判成
  开盘涨停**（占全部买单的 86%），现金常年 30%。

修法：不改任何原始价，只把仍是原始价的那两列乘上同一根 bar 的复权因子
（= close ÷ close_raw），让 open / high / low / close 四列同口径。

判据用"日期分界 + 因子 ≠ 1"，**不用**"high < low"。第一版用的是后者，结果只抓到
了 87.4%：因子大到能把 low 顶到 high 之上的行才命中，而"因子 1.09 + 当天跌 9%"
这种行 high_raw(641) 仍然高于 low_adj(633)，被静默跳过——1,112,736 行半修不修，
库里同时存在两种口径的 bar，比全不修更危险。

因此有备份时一律 `--source backup` 从备份重算：修复变成幂等的，不存在"再乘一遍"。
写回前先验四条不变量（high ≥ max(open, close)、low ≤ min(open, close)），过不了
就不写。

  python tools/repair_price_caliber.py                          # 只报，不写
  python tools/repair_price_caliber.py --source backup --apply   # 从备份重算并写回
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from data.cache import ParquetStore  # noqa: E402


def _stats(frame: pd.DataFrame, label: str) -> None:
    """口径混用的两个硬指纹：high 低于收盘/开盘、low 高于收盘/开盘。

    这两条在同一天里不可能同时成立，跟因子大小无关——因子 1.09 的漏修行也逃不过
    "high 641 < close 634"之外的那一条（这里 641 > 634 但 641 仍低于 open_adj 700）。
    """
    frame = frame.assign(ratio=frame["open"] / frame["close"])
    amp = (frame["high"] / frame["low"] - 1.0).replace([float("inf"), float("-inf")], pd.NA).dropna()
    top = frame[["open", "close"]].max(axis=1)
    bottom = frame[["open", "close"]].min(axis=1)
    high_bad = int((frame["high"] < top * 0.999).sum())
    low_bad = int((frame["low"] > bottom * 1.001).sum())
    print(f"  {label}: open/close 中位 {frame['ratio'].median():6.3f}   "
          f"振幅中位 {amp.median():7.4f}   "
          f"high 低于开/收 {high_bad:>7}   low 高于开/收 {low_bad:>7}   / {len(frame)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="prices 的 open/high 口径归一")
    parser.add_argument("--cache", default=str(ROOT / "research" / "cache"))
    parser.add_argument("--before", default="2026-01-01", help="这段日期之前的 open/high 仍是原始价")
    parser.add_argument("--source", choices=("cache", "backup"), default="cache",
                        help="从哪个文件读入：cache=当前库，backup=校准前的备份（幂等重算）")
    parser.add_argument("--apply", action="store_true", help="写回（不加就只检查）")
    args = parser.parse_args()

    store = ParquetStore(args.cache)
    backup = Path(args.cache) / "prices.parquet.bak-caliber"
    source = store.table_path("prices") if args.source == "cache" else backup
    if not Path(source).exists():
        raise SystemExit(f"找不到 {source}")
    prices = pd.read_parquet(source)
    print(f"读入 {Path(source).name}: {len(prices):,} 行 / {prices['code'].nunique():,} 只 "
          f"/ {prices['date'].min()} ~ {prices['date'].max()}")
    prices["date"] = pd.to_datetime(prices["date"])

    print("修之前：")
    _stats(prices[prices["date"] < args.before], "旧段")
    _stats(prices[prices["date"] >= args.before], "新段")

    factor = (prices["close"] / prices["close_raw"]).where(prices["close_raw"] > 0)
    # 旧段是 `fetch_prices` 早期版本落盘的，那版只换了 close / low 两列，所以旧段里
    # 因子 ≠ 1 的每一行 open/high 都是原始价。新段（重取过）四列同口径，一行不动。
    old = prices["date"] < args.before
    mask = old & factor.notna() & ((factor - 1.0).abs() > 1e-6)
    print(f"\n旧段 {int(old.sum()):,} 行，其中因子 ≠ 1 需要乘的 {int(mask.sum()):,}"
          f"（占旧段 {mask.sum() / max(1, old.sum()):.2%}）")

    # 就地改，不复制：1,390 万行 × 10 列再复制一份要多占 1 GB 以上。只留一列原件
    # （float32 ≈ 55 MB）用于事后核对"乘上去的那一步没丢精度"。
    original_open = prices["open"].to_numpy(dtype="float64", copy=True)
    for column in ("open", "high"):
        prices.loc[mask, column] = (prices.loc[mask, column] * factor[mask]).astype("float32")

    print("修之后：")
    _stats(prices[prices["date"] < args.before], "旧段")
    _stats(prices[prices["date"] >= args.before], "新段")

    top = prices[["open", "close"]].max(axis=1)
    bottom = prices[["open", "close"]].min(axis=1)
    high_bad = int((prices["high"] < top * 0.999).sum())
    low_bad = int((prices["low"] > bottom * 1.001).sum())
    if high_bad or low_bad:
        raise SystemExit(f"不变量不成立：high 低于开/收 {high_bad} 行，"
                         f"low 高于开/收 {low_bad} 行，拒绝写回")

    # 乘完再除回去必须回到原件：float32 落盘会吃掉几个末位，相对误差应在 1e-6 以内。
    back = prices["open"].to_numpy(dtype="float64") / factor.to_numpy(dtype="float64")
    rel = abs(back[mask] - original_open[mask]) / abs(original_open[mask])
    print(f"\n乘完再除回原件：最大相对误差 {rel.max():.2e}（float32 末位噪声量级）")
    if not (rel.max() < 1e-5):
        raise SystemExit("乘法不守恒，拒绝写回")

    if not args.apply:
        print("\n（只检查，没有写盘）")
        return

    if not backup.exists():
        shutil.copy2(store.table_path("prices"), backup)
        print(f"备份：{backup}")
    store.replace("prices", prices)
    print(f"已写回 {store.table_path('prices')}")


if __name__ == "__main__":
    main()
