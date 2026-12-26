# Copyright https://aquantai.hongsu.top/

"""行业中性化该开还是该关：两段样本分别验一次。

第 2 轮报告里 P5 是门 9 的最差项（关→开差 49%），但方向和我预想的相反：

    关（当前）  年化 10.85%  回撤 -66.93%  夏普 0.47
    开          年化 21.24%  回撤 -59.91%  夏普 0.73

第 1 轮（四因子）时同一项的结论是反的：开 2.98% vs 关 4.25%。**符号在两轮之间翻过**，
所以不能拿第 2 轮的全样本数字当依据直接打开——那正是"看着答案改配置"。

唯一的干净做法是套用定方向时那套协议：前段 2010-2017、后段 2018-2025 各跑一次，
两段同号才算数。同号则按 16.5 的 P5 判据（选夏普更高者，不能只看收益）打开；
不同号就保持关闭，并把"这一项在两段上符号相反"写进报告。

用法：python research/_round3_indneutral.py
"""
from __future__ import annotations

import pandas as pd

import config
import data
import evaluate
import factors

SPLIT = pd.Timestamp("2018-01-01")


def _row(rank: pd.DataFrame, px: pd.DataFrame, label: str) -> dict:
    res = evaluate.simulate(rank, px)
    return {
        "样本": label, "年化": res["annual"], "回撤": res["max_dd"],
        "夏普": res["sharpe"], "笔数": res["trades"], "年化成本": res["annual_cost"],
    }


def main() -> int:
    ds = data.load_dataset()
    prep = factors.prepare(ds)

    off = factors.build_all(ds, prep=prep)
    on = factors.build_all(ds, prep=prep, industry_neutral=True)
    r_off = evaluate.rank_matrix(off["score"], off["eligible"])
    r_on = evaluate.rank_matrix(on["score"], on["eligible"])

    rows = []
    for name, mask in [
        ("全样本", pd.Series(True, index=ds.dates)),
        ("前段 2010-2017", ds.dates < SPLIT),
        ("后段 2018-2025", ds.dates >= SPLIT),
    ]:
        idx = ds.dates[mask]
        for label, rank in [("关", r_off), ("开", r_on)]:
            rows.append(_row(rank.loc[idx], ds.close.loc[idx], f"{name} / 中性化{label}"))

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 200, "display.max_columns", 20)
    show = df.copy()
    for c in ("年化", "回撤", "年化成本"):
        show[c] = show[c].map(lambda x: f"{x:+.2%}")
    show["夏普"] = show["夏普"].map(lambda x: f"{x:+.2f}")
    print(show.to_string(index=False))

    # 两段同号才算数
    for name in ("前段 2010-2017", "后段 2018-2025"):
        a = df[(df["样本"] == f"{name} / 中性化关")].iloc[0]
        b = df[(df["样本"] == f"{name} / 中性化开")].iloc[0]
        print(f"{name}：关 {a['年化']:+.2%}（夏普 {a['夏普']:.2f}）"
              f" vs 开 {b['年化']:+.2%}（夏普 {b['夏普']:.2f}）→ "
              f"{'开更好' if b['夏普'] > a['夏普'] else '关更好'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
