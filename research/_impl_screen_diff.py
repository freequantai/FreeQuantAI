# Copyright https://aquantai.hongsu.top/

"""对账第四步：那 10 笔"两套实现不一致"的买入，根因各是什么。

`_impl_missing_buys.py` 把 40 笔买入里的 10 笔挑了出来——**账户自己把它们排到了
第 1～6 名并且标了 in_candidates=1**，而 research 的决策日 `eligible` 说它们不该
在池子里。10/40 = 25%，这不是噪声。

两组的可能根因完全不同，必须分开查：

A 组（负债率 > 0.70：002855 / 600319 / 605199 / 002189）
  7.4.3 是**硬性剔除**，账户侧 engine.py 也实现了（`debt > debt_ratio_max`）。
  它没生效只有一种常见原因：**当日的 `debt_ratio` 是空的**，`(NaN > 0.7)` 是 False，
  `fillna(False)` 之后等于"没超标"。财报缺失被当成了"没问题"——这是一条静默的
  规则失效通道，不是口径差异。

B 组（7.2 = False：301502 / 002963 / 603272 / 301656 / 002901）
  research 的 7.2 比账户多两道：**价格盲区**（8,333 元的单笔买不满 100 股时剔除）
  与 60 日跌停次数。账户侧把跌停次数留给了撮合层，盲区则没做。若这些票的股价
  都高于 83.33 元，就说明账户在买"一手就用掉两倍单笔金额"的票。

所以这里直接打两件事：账户库里的财报值、research 当日的收盘价。
"""
import sqlite3
import sys

import pandas as pd

import config
import data
import factors

WARMUP, END = "2025-06-02", "2026-11-13"
DB = "../data_store/replay2026/aquant.db"

# (买入日, 决策日, 代码) —— 直接抄 `_impl_missing_buys.py` 的输出
CASES = [
    ("2026-01-09", "2026-01-08", "002855"),
    ("2026-01-14", "2026-01-13", "600319"),
    ("2026-01-19", "2026-01-16", "605199"),
    ("2026-03-05", "2026-03-04", "002855"),
    ("2026-08-26", "2026-08-25", "002189"),
    ("2026-07-28", "2026-07-27", "301502"),
    ("2026-07-30", "2026-07-29", "002963"),
    ("2026-08-03", "2026-07-31", "603272"),
    ("2026-09-23", "2026-09-22", "301656"),
    ("2026-10-13", "2026-10-12", "603272"),
]
BLIND_ZONE = 8333.0 / 100.0      # 8.1 单笔 8,333 元 / 100 股整手 = 83.33 元

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

config.START, config.END = WARMUP, END
ds = data.load_dataset()
prep = factors.prepare(ds)
feats = factors.build_all(ds, prep=prep)
con = sqlite3.connect(DB)

print(f"价格盲区阈值 = {BLIND_ZONE:.2f} 元（8,333 / 100 股）")
print()
print("| 决策日 | 代码 | 收盘 | 超盲区 | 账户 debt_ratio | 账户 ann_date | 账户 bps | research debt | research bps |")
print("|---|---|---:|---|---:|---|---:|---:|---:|")
for _, d1, code in CASES:
    d = pd.Timestamp(d1)
    px = float(ds.close.at[d, code]) if d in ds.close.index and code in ds.close.columns else float("nan")
    row = con.execute(
        "SELECT debt_ratio, ann_date, bps FROM fundamental_pit"
        " WHERE code = ? AND ann_date <= ? ORDER BY ann_date DESC, stat_date DESC LIMIT 1",
        (code, d1)).fetchone()
    debt_app = "无记录" if row is None else ("NULL" if row[0] is None else f"{row[0]:.4f}")
    ann_app = "—" if row is None else row[1]
    bps_app = "—" if row is None or row[2] is None else f"{row[2]:.3f}"
    debt_r = prep["debt"].at[d, code] if code in prep["debt"].columns else float("nan")
    bps_r = prep["bps"].at[d, code] if code in prep["bps"].columns else float("nan")
    print(f"| {d1} | {code} | {px:.2f} | {'是' if px > BLIND_ZONE else '否'} | {debt_app} | "
          f"{ann_app} | {bps_app} | {debt_r:.4f} | {bps_r:.3f}")

print()
n_no_rec = con.execute("SELECT COUNT(DISTINCT code) FROM fundamental_pit").fetchone()[0]
n_null = con.execute("SELECT COUNT(*) FROM fundamental_pit WHERE debt_ratio IS NULL").fetchone()[0]
n_all = con.execute("SELECT COUNT(*) FROM fundamental_pit").fetchone()[0]
print(f"账户库 fundamental_pit：{n_all} 行 / {n_no_rec} 只，其中 debt_ratio 为空 {n_null} 行")
con.close()
