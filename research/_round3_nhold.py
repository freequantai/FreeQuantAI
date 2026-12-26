# Copyright https://aquantai.hongsu.top/

"""持仓只数 N 与参数稳定性的关系：4 只的净值，能不能支撑"相邻参数差 <30%"这道门？

起因：`_round2_combo.py` 里五个组合的合成 IC 都在 0.085~0.100，可它们 16 年的年化是
0.63%、1.54%、7.85%、10.62%、11.53%——IC 与净值的排序毫无关系。这说明 4 只组合的
年化主要由"最后选中了哪 4 只"决定，而不是由综合分的排序质量决定。

若这个判断成立，门 9（相邻参数年化差 <30%）在 4 只上就是**结构性不可达**：参数间
几 pp 的差距落在选股噪声里，与拟合与否无关。检验办法很直接——把 N 从 4 抬到 6/8/12，
看相邻参数差是否随 N 单调收敛。

本脚本只回答这一个问题，不改 config、不落盘。用法：python research/_round3_nhold.py
"""
from __future__ import annotations

import gc

import pandas as pd

import config
import data
import evaluate
import factors

H = 15
P1, P2, P3 = [20, 40, 60], [2, 3, 5], [5, 10, 20]
NHOLDS = [4, 6, 8, 12]


def _worst(vals: list[float]) -> float:
    worst = 0.0
    for a, b in zip(vals, vals[1:]):
        base = max(abs(a), abs(b), 0.01)
        worst = max(worst, abs(a - b) / base)
    return worst


def _row(ds, prep, label: str, weights: dict[str, float], skip: int, n: int) -> dict:
    config.MOM_SKIP = skip
    feats = factors.build_all(ds, prep=prep, weights=weights)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])

    base = evaluate.simulate(rank, ds.close, n_hold=n)
    p1 = []
    for w in P1:
        f2 = factors.build_all(ds, prep=prep, weights=weights, mom_window=w)
        p1.append(evaluate.simulate(evaluate.rank_matrix(f2["score"], f2["eligible"]),
                                    ds.close, n_hold=n)["annual"])
        del f2
        gc.collect()
    buy = config.BUY_RANK
    p2 = [evaluate.simulate(rank, ds.close, n_hold=n, sell_rank=buy * m,
                            sub_rank=max(buy + 1, buy * m // 2))["annual"] for m in P2]
    p3 = [evaluate.simulate(rank, ds.close, n_hold=n, rebalance=d)["annual"] for d in P3]

    del feats, rank
    gc.collect()
    return {
        "组合": label, "N": n,
        "年化": base["annual"], "回撤": base["max_dd"], "夏普": base["sharpe"],
        "笔数": base["trades"], "年换手": base["trades"] / (len(ds.dates) / config.ANNUAL_TRADING_DAYS),
        "年化成本": base["annual_cost"], "仓位利用率": base.get("exposure_mean", float("nan")),
        "P1差": _worst(p1), "P2差": _worst(p2), "P3差": _worst(p3),
        **{f"P1-{k}": v for k, v in zip(P1, p1)},
        **{f"P3-{k}": v for k, v in zip(P3, p3)},
    }


def main() -> int:
    ds = data.load_dataset()
    prep = factors.prepare(ds)

    rows = []
    for label, w, skip in [("MOM30+LIQ15", {"MOM": 30, "LIQ": 15}, 1)]:
        for n in NHOLDS:
            print(f"… {label} N={n}", flush=True)
            rows.append(_row(ds, prep, label, w, skip, n))

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 250, "display.max_columns", 40)
    show = df.copy()
    for c in show.columns:
        if c in ("组合", "N"):
            continue
        if c in ("P1差", "P2差", "P3差", "年化成本", "仓位利用率", "多空"):
            show[c] = show[c].map(lambda x: f"{x:.0%}" if c not in ("P1差", "P2差", "P3差") else f"{x:.0%}")
        elif c in ("笔数", "年换手"):
            show[c] = show[c].map(lambda x: f"{x:.0f}" if c == "笔数" else f"{x:.1f}")
        else:
            show[c] = show[c].map(lambda x: f"{x:+.1%}" if c not in ("夏普", "回撤") else f"{x:+.3f}")
    print("\n" + show.to_string(index=False))
    print("\n门 8：年换手≤80 笔、年化成本≤6%。门 9：P1/P2/P3 相邻差<30%。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
