# Copyright https://aquantai.hongsu.top/

"""两套实现同一个 2026，为什么一个 -12.66%、一个 -1.58%？

`_timing_oos.py` 的参照行（research 的 `simulate`）给 -12.66%，账户侧 2026 回放给
-1.58%。这两个数差 11pp，不能说"量级相近"。**但先别急着判"哪边算错了"**：
两者的仓位不是常数，而"平均值"会把时点信息抹平。

我先前用"年均利用率"做过一次除法（97.6% vs 69.47%），得到的每单位暴露收益
（-12.97% vs -2.27%）仍然差 5.7 倍，于是把这件事记成"无法用暴露解释"。那个
算法本身是错的：**在下跌行情里，回撤那几个月暴露低才有意义，年均暴露低没有
意义。** 用均值去除一条路径，等于假设暴露与收益无关。

所以这里换成逐月对照：
- research 侧：逐月净值涨跌；
- 账户侧：逐月净值涨跌、逐月平均仓位（market_value / total_value）、日均持股数。

若某个月的账户收益 ≈ 该月平均仓位 × research 同月收益，差额就由仓位解释；
不能解释的那些月才是真的"选到了不同的票"。
"""
import sqlite3
import sys

import pandas as pd

import config
import data
import evaluate
import factors
import run_phase0

START, END, WARMUP = "2026-01-05", "2026-11-13", "2025-06-02"
DB = "../data_store/replay2026/aquant.db"

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

config.START, config.END = WARMUP, END
ds = data.load_dataset()
prep = factors.prepare(ds)
feats = factors.build_all(ds, prep=prep)
rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
lo = pd.Timestamp(START)
rank = rank.loc[rank.index >= lo]
px = ds.close.loc[ds.close.index >= lo]
bench, _ = run_phase0.load_benchmark(ds)

res = evaluate.simulate(rank, px)
eq = (res["equity"] / res["equity"].iloc[0])

con = sqlite3.connect(DB)
app = pd.read_sql_query(
    "SELECT trade_date, cash, market_value, total_value FROM daily_equity"
    " ORDER BY trade_date", con)
con.close()
app["trade_date"] = pd.to_datetime(app["trade_date"])
app = app.set_index("trade_date")
app["exposure"] = app["market_value"] / app["total_value"].replace(0, pd.NA)

# 账户侧期末总资产是 49,211.27；索引化到 1.0 才能与 research 的净值直接比。
app_eq = app["total_value"] / app["total_value"].iloc[0]

# 第一个月没有"上月末"，pct_change 给 NaN，所以单独按"首日到月末"算。
# 三个序列用同一套规则，不然首月差会全落进"差额"那一列。
def monthly(series: pd.Series) -> pd.Series:
    end = series.resample("ME").last()
    first = series.iloc[0]
    out = end.pct_change()
    out.iloc[0] = end.iloc[0] / first - 1.0
    return out


m_res = monthly(eq)
m_app = monthly(app_eq)
m_bench = monthly(bench.reindex(eq.index))
m_exp = app["exposure"].astype(float).resample("ME").mean()

print(f"research 侧：{START} ~ {END}，{len(eq)} 个交易日")
print(f"  total={res['total']:.2%}  annual={res['annual']:.2%}  dd={res['max_dd']:.2%}"
      f"  sharpe={res['sharpe']:.2f}  trades={res['trades']}  exposure={res['exposure_mean']:.1%}")
print(f"账户侧：total={app_eq.iloc[-1] - 1:.2%}  期末 {app['total_value'].iloc[-1]:,.2f}"
      f"  日均仓位={app['exposure'].astype(float).mean():.2%}")
print()
print("| 月份 | research | 账户 | 中证500 | 账户月均仓位 | 仓位×research | 差额(账户-仓位×research) |")
print("|---|---:|---:|---:|---:|---:|---:|")
for i, month in enumerate(m_res.index):
    r = m_res.iloc[i]
    a = m_app.iloc[i] if i < len(m_app) else float("nan")
    b = m_bench.iloc[i] if i < len(m_bench) else float("nan")
    x = m_exp.iloc[i] if i < len(m_exp) else float("nan")
    pred = x * r
    print(f"| {month:%Y-%m} | {r:+.2%} | {a:+.2%} | {b:+.2%} | {x:.2%} | {pred:+.2%} | {a - pred:+.2%} |")
print()
print(f"累计：research {eq.iloc[-1] - 1:+.2%}，账户 {app_eq.iloc[-1] - 1:+.2%}，"
      f"差 {(app_eq.iloc[-1] - 1) - (eq.iloc[-1] - 1):+.2%}")
