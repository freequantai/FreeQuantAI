# Copyright https://aquantai.hongsu.top/

"""对账第二步：两套实现的因子值一样吗？

`_impl_reconcile.py` 按月比完，差额在 +7pp 与 -11pp 之间来回摆（2 月账户 +7.41%
而 research +0.22%，8 月账户 +12.08% 而 research +29.31%）。**仓位只能缩放同一条
路径，缩放不出符号相反的两个月**，所以问题在"选到了不同的票"，而选股由两件事
决定：股票池的宽度，和每只票的分数。

账户侧不用猜——`daily_universe` 表把每个交易日的每只票的分数与排名都存下来了。
于是可以逐日期对：
1. 池子宽度：`daily_universe` 的行数 vs research 的 `eligible` 只数；
2. 分数：同一天、同一批代码上，两边分数的 Spearman 相关；以及前 20 名的重合度；
3. 落地：账户实际买入的票，在 research 的排名里排第几。

三种结果对应三种完全不同的结论：
- 池子差得多、分数相关高 → 只差在"哪些票可交易"，是宇宙口径问题；
- 分数相关低 → 因子实现不一样，得逐个因子查；
- 分数相关高、但账户买的不在 research 前 6 → 差在成交与入选规则。
"""
import sqlite3
import sys

import pandas as pd

import config
import data
import evaluate
import factors

WARMUP, END = "2025-06-02", "2026-11-13"
DB = "../data_store/replay2026/aquant.db"
SAMPLE = ("2026-02-02", "2026-05-11", "2026-08-04")

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

config.START, config.END = WARMUP, END
ds = data.load_dataset()
prep = factors.prepare(ds)
feats = factors.build_all(ds, prep=prep)
eligible = feats["eligible"]
score = feats["score"]
rank = evaluate.rank_matrix(score, eligible)
lo = pd.Timestamp("2026-01-05")
rank, score, eligible = rank.loc[rank.index >= lo], score.loc[score.index >= lo], \
    eligible.loc[eligible.index >= lo]

con = sqlite3.connect(DB)
uni = pd.read_sql_query(
    "SELECT trade_date, code, score, rank, in_candidates FROM daily_universe", con)
buys = pd.read_sql_query(
    "SELECT substr(traded_at, 1, 10) AS d, code FROM trades WHERE side = 'BUY'", con)
con.close()
uni["trade_date"] = pd.to_datetime(uni["trade_date"])
buys["d"] = pd.to_datetime(buys["d"])

width = uni.groupby("trade_date").size()
print(f"池子宽度：账户日均 {width.mean():.0f} 只（{width.min()} ~ {width.max()}），"
      f"research 日均 {eligible.sum(axis=1).mean():.0f} 只")
common = width.index.intersection(eligible.index)
print(f"  同为交易日的 {len(common)} 天里，账户比 research 平均多 "
      f"{(width.reindex(common) - eligible.loc[common].sum(axis=1)).mean():.0f} 只")
print()

print("| 交易日 | 账户池 | research 池 | 共有代码 | 分数相关 | 前20重合 | 账户前1 | research 前1 |")
print("|---|---:|---:|---:|---:|---:|---|---|")
for day in [d for d in SAMPLE if pd.Timestamp(d) in uni["trade_date"].values]:
    d = pd.Timestamp(day)
    a = uni[uni["trade_date"] == d].set_index("code")["score"].dropna()
    b = score.loc[d].dropna()
    both = a.index.intersection(b.index)
    corr = a.reindex(both).rank().corr(b.reindex(both).rank())
    top_a = set(a.nlargest(20).index)
    top_b = set(b.nlargest(20).index)
    first_a = uni[uni["trade_date"] == d].sort_values("rank").iloc[0]["code"]
    first_b = rank.loc[d].idxmin()
    print(f"| {day} | {len(a)} | {len(b)} | {len(both)} | {corr:.4f} | "
          f"{len(top_a & top_b)}/20 | {first_a} | {first_b} |")
print()

rows = []
for _, t in buys.iterrows():
    if t["d"] not in rank.index:
        continue
    r = rank.loc[t["d"]].dropna()
    pos = r.get(t["code"])
    if pos is None or pos != pos:
        rows.append((t["d"], t["code"], None, len(r)))
    else:
        rows.append((t["d"], t["code"], float(pos), len(r)))

nums = pd.Series([p for _, _, p, _ in rows if p is not None])
totals = pd.Series([n for _, _, p, n in rows if p is not None])
print(f"账户全部 {len(buys)} 笔买入，其中 {len(nums)} 笔能在 research 当日的池子里找到：")
if len(nums):
    print(f"  research 排名中位 {nums.median():.0f}，最好 {nums.min():.0f}，"
          f"最差 {nums.max():.0f}")
    print(f"  进前 6：{(nums <= 6).sum()} 笔（{(nums <= 6).mean():.0%}）；"
          f"进前 20：{(nums <= 20).sum()} 笔（{(nums <= 20).mean():.0%}）；"
          f"进前 100：{(nums <= 100).sum()} 笔（{(nums <= 100).mean():.0%}）")
    print(f"  排名分位中位（1 = 最前）：{(nums / totals).median():.2%}")
