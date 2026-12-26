# Copyright https://aquantai.hongsu.top/

"""对账第三步：账户买了、research 排名里找不到的那几笔，差在哪一格？

`_impl_holdings.py` 的结论是"分数几乎一模一样（同日同代码 Spearman >= 0.9926），
但账户 40 笔买入里有 12 笔在 research 的排名里根本没有位置"。12/40 = 30%，这个
比例足以决定一年 9 个点的差额，所以必须查清楚这 12 笔是被哪一格筛掉的。

research 的 `eligible` 是四步交集：7.2 的 `ds.eligible`、`debt > 0.70` 剔除、
`bps <= 0` 剔除、`score.notna()`。四种可能各有不同处置：
- 卡在 7.2（停牌/上市天数/价格带/20 日均额）→ 账户侧漏了 7.2 的某条；
- 卡在负债率或净资产 → 两边的财报 as-of 对齐不一样；
- 卡在 score 缺失 → 一边做了"缺因子就沿用其余"，另一边要求全齐。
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

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

config.START, config.END = WARMUP, END
ds = data.load_dataset()
prep = factors.prepare(ds)
feats = factors.build_all(ds, prep=prep)
eligible, score = feats["eligible"], feats["score"]
lo = pd.Timestamp("2026-01-05")
base = ds.eligible.loc[ds.eligible.index >= lo]
debt = prep["debt"].loc[prep["debt"].index >= lo]
bps = prep["bps"].loc[prep["bps"].index >= lo]
score = score.loc[score.index >= lo]

con = sqlite3.connect(DB)
buys = pd.read_sql_query(
    "SELECT substr(traded_at, 1, 10) AS d, code FROM trades WHERE side = 'BUY'", con)
uni = pd.read_sql_query(
    "SELECT trade_date, code, score, rank, in_candidates FROM daily_universe", con)
con.close()
buys["d"] = pd.to_datetime(buys["d"])
uni["trade_date"] = pd.to_datetime(uni["trade_date"])

prev = dict(zip(base.index[1:], base.index[:-1]))     # 交易日 -> 前一个交易日


def app_row(d, code):
    """账户侧当日的 (rank, in_candidates)；表里没有就返回 (None, None)。"""
    hit = uni[(uni["trade_date"] == d) & (uni["code"] == code)]
    if hit.empty:
        return None, None
    return hit.iloc[0]["rank"], int(hit.iloc[0]["in_candidates"])

def cell(mat: pd.DataFrame, d, code):
    """取一格；不在表里或不是数，返回 None。"""
    if d not in mat.index or code not in mat.columns:
        return None
    v = mat.at[d, code]
    return None if v is None or v != v else float(v)


rows = []
for _, t in buys.iterrows():
    d, code = t["d"], t["code"]
    if d not in base.index:
        continue
    # 决策日：账户在 d 按 d-1 的排名下单（7.8"次日生效"）。
    d1 = prev.get(d, d)
    if not pd.isna(score.at[d1, code]) and bool(eligible.at[d1, code]):
        continue                      # research 在决策日也认它，不是这次要找的人
    dv, bv = cell(debt, d1, code), cell(bps, d1, code)
    app_rank, cand = app_row(d1, code)
    rows.append({
        "买入日": d.strftime("%Y-%m-%d"),
        "决策日": d1.strftime("%Y-%m-%d"),
        "代码": code,
        "账户排名": "—" if app_rank is None or pd.isna(app_rank) else int(app_rank),
        "账户候选": "—" if cand is None else cand,
        "7.2": bool(base.at[d1, code]),
        "负债率": "—" if dv is None else round(dv, 4),
        "bps": "—" if bv is None else round(bv, 3),
        "score": "有" if not pd.isna(score.at[d1, code]) else "缺",
    })

if not rows:
    print("没有差异样本：账户的每一笔买入 research 都认。")
    raise SystemExit(0)

df = pd.DataFrame(rows)
print(f"账户 {len(buys)} 笔买入中有 {len(df)} 笔在 research 的决策日不达标：")
print()
print(df.to_string(index=False))
print()
print("归因（决策日口径）：")
print(f"  没通过 7.2：{int((~df['7.2']).sum())} 笔")
print(f"  负债率 > 0.70：{int(sum(1 for v in df['负债率'] if isinstance(v, float) and v > 0.70))} 笔")
print(f"  bps <= 0：{int(sum(1 for v in df['bps'] if isinstance(v, float) and v <= 0))} 笔")
print(f"  score 缺失：{int((df['score'] == '缺').sum())} 笔")
print(f"  负债率缺失：{int((df['负债率'] == '—').sum())} 笔")
