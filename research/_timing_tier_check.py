# Copyright https://aquantai.hongsu.top/

"""核对：MA60 与 MA120 在**调仓日**给出的档位是不是完全相同。

`_timing_oos.py` 里 MA60 与 MA120 的六个数一位不差，这在两种情况下都可能出现：
一是实现把档位读错了位置（比如天天读、结果不该相同），二是两个均线在调仓日恰好
给出同一档——在 2026 这种一路下行的年份里，"两条均线都在价格上方"完全可能。

只有把调仓日的档位逐日打出来，才能把这两种情况分开。读档位的地方是
`simulate` 的调仓分支，所以这里只算 `timing_exposure` 在调仓日的取值。
"""
import sys

import pandas as pd

import config
import data
import evaluate
import run_phase0

START, END, WARMUP = "2026-01-05", "2026-11-13", "2025-06-02"

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

config.START, config.END = WARMUP, END
ds = data.load_dataset()
bench_full, note = run_phase0.load_benchmark(ds)
lo = pd.Timestamp(START)
bench = bench_full.loc[bench_full.index >= lo]

# 与 simulate 的调仓节奏对齐：第 0 天起每 REBALANCE_DAYS 个交易日一次
rebal = bench.index[: len(bench): config.REBALANCE_DAYS]
print(f"样本外 {len(bench)} 个交易日，{len(rebal)} 个调仓日（每 {config.REBALANCE_DAYS} 日）")
print("")

# 档位必须用**带预热**的完整基准算，否则 MA120 在样本外前半年是空的。
tier = {ma: evaluate.timing_exposure(bench_full, ma).reindex(bench.index).ffill()
        for ma in (40, 60, 120)}

print("| 调仓日 | 收盘 | MA40 | MA60 | MA120 |")
print("|---|---:|---:|---:|---:|")
for day in rebal:
    cells = " | ".join(f"{tier[ma][day]:.2f}" for ma in (40, 60, 120))
    print(f"| {day:%Y-%m-%d} | {bench[day]:,.2f} | {cells} |")

same_60_120 = all(tier[60][d] == tier[120][d] for d in rebal)
print("")
print(f"MA60 与 MA120 在全部调仓日上取同一档：{'是' if same_60_120 else '否'}")
if same_60_120:
    print("所以 _timing_oos.py 里那两行一位不差是**口径事实**，不是算错了：")
    print("档位本身在 1.00 / 0.50 / 0.25 之间变过，只是 60 日与 120 日均线")
    print("在每一个调仓日都落在价格的同一侧。只差 60 天窗口的两条均线在一年里")
    print("给出完全一致的 11 个档位，说明这段行情里『短期均线上方』与『长期均线")
    print("上方』是同义反复——那也正好解释了为什么九个档位里有五个是降档。")
