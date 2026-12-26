# Copyright https://aquantai.hongsu.top/

"""第 1 轮方向研究：因子符号该不该反过来，用前半段定、后半段验。

背景（2026-11-09 全量报告）：五个因子的 IC 里 MOM 是 -0.0385（t=-17.7）、LIQ 是
-0.0537（t=-29.7），都显著为负，而组合里它们是按"越大越好"加进去的；VOL/VAL 虽弱
但方向为正。合成分 RankIC 只有 -0.0040，等于正负抵消成了噪声。

符号不能看全样本 IC 反着写——那是拿结果定定义，属于 16.5 禁止的"样本内调参"。
这里的协议是：
    前段 2010-2017  用来**定**方向（只看这一段决定翻不翻）
    后段 2018-2025  用来**验**方向（翻完之后在后段是否仍然同向）
后段不一致的因子不进第 1 轮，宁可删掉。

输出三张表：单因子两段 IC/RankIC（15 日与 5 日）、三种权重组合的两段表现。
运行：python research/_round1_dir_probe.py
"""
import sys

sys.stdout.reconfigure(encoding="utf-8")

import pandas as pd

import config
import data
import evaluate
import factors

SPLIT = pd.Timestamp("2018-01-01")
FRONT = "2010-2017（定方向）"
BACK = "2018-2025（验方向）"


def seg_stats(panel: pd.DataFrame, fwd: pd.DataFrame, elig: pd.DataFrame,
              lo, hi) -> dict:
    dates = panel.index[(panel.index >= lo) & (panel.index < hi)]
    p = panel.loc[dates].where(elig.loc[dates])
    f = fwd.loc[dates]
    out = {}
    for method in ("pearson", "spearman"):
        s = evaluate.ic_summary(evaluate.ic_series(p, f, method=method))
        out[method] = s
    return out


def fmt(s: dict) -> str:
    return f"{s['mean']:+.4f} (IR {s['ir']:+.3f}, t {s['t']:+.1f}, n {s['n']})"


def main() -> None:
    ds = data.load_dataset()
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    elig = feats["eligible"]
    rank = feats["rank"]

    windows = [(FRONT, "2010-01-01", "2018-01-01"),
               (BACK, "2018-01-01", "2026-01-01")]

    for h in (15, 5):
        print(f"\n===== 单因子（前瞻 {h} 日）")
        fwd = feats["fwd"][h]
        for name in ("MOM", "VOL", "QLT", "VAL", "LIQ"):
            print(f"  {name}")
            for label, lo, hi in windows:
                st = seg_stats(rank[name], fwd, elig, lo, hi)
                print(f"    {label}  IC {fmt(st['pearson'])}")
                print(f"    {label}  RankIC {fmt(st['spearman'])}")

    # 三种组合：现状 / 翻转 MOM+LIQ / 翻转并删掉 QLT（权重重归一）
    combos = {
        "现状 MOM30/VOL25/QLT15/VAL15/LIQ15": None,
        "翻转 MOM+LIQ，其余不变": {"MOM": -1, "LIQ": -1},
        "翻转 MOM+LIQ，删 QLT": {"MOM": -1, "LIQ": -1, "_drop": ["QLT"]},
    }
    print("\n===== 组合（前瞻 15 日）")
    for label, spec in combos.items():
        sign = {k: v for k, v in (spec or {}).items() if k != "_drop"}
        drop = (spec or {}).get("_drop", [])
        ranks = {n: r for n, r in rank.items() if n not in drop}
        for n in sign:
            # 百分位排名取反 == 对取反后的因子重新排名（winsor 区间对称，结果一致）
            ranks[n] = 1.0 - ranks[n]
        weights = {n: w for n, w in config.FACTOR_WEIGHTS.items() if n not in drop}
        missing = sum(r.isna().astype("int16") for r in ranks.values())
        score = factors.combine_ranks(ranks, weights=weights, missing=missing)
        print(f"  {label}")
        for h in (15, 5):
            for lbl, lo, hi in windows:
                st = seg_stats(score, feats["fwd"][h], elig, lo, hi)
                print(f"    {h}日 {lbl}  IC {fmt(st['pearson'])}   "
                      f"RankIC {fmt(st['spearman'])}")


if __name__ == "__main__":
    main()
