# Copyright https://aquantai.hongsu.top/

"""门 8 与门 9 在当前设计下互相冲突吗？——N 与卖出缓冲区的联合预检。

`_round3_nhold.py` 量出的硬事实（MOM+LIQ，其余参数不动）：

    N=4   年化 10.6%  换手 58.4 笔/年  门 9 相邻差 33% / 26% / 45%
    N=6   年化 13.8%  换手 88.6 笔/年  门 9 相邻差 23% /  3% / 20%
    N=8   年化 14.5%  换手 119.7 笔/年 门 9 相邻差  8% / 14% / 27%
    N=12  年化 17.7%  换手 181.9 笔/年 门 9 相邻差  7% /  8% / 19%

两句话：
1. 门 9 的相邻参数差随 N 单调收敛，N≥6 就过。这不是拟合，是"N 越小，年化越由最后
   选中了哪几只决定"的算术后果——N=4 时每只占 25%，任何筛选噪声都直接变成收益差。
2. 换手随 N 近似线性上升（每只每年约 14.6 笔），门 8 的 80 笔在 N=6 就破。

所以**门 8 与门 9 在 N=4、H≈17 日这组参数上不能同时成立**。这跟因子好坏无关，
是两条硬门之间的结构性冲突。

门 8 的补救顺序在 7.6.1 与第十七章里写死了：换手超 80 先加缓冲区倍数（16.5 的 P2），
不许放宽成本假设、缩短样本区间、只报最优参数、提高集中度。降低集中度（N 4→6）
不在禁止项里——19.2 本来就把"提高持仓数"列为 4 只的结构性解药。

本脚本只问一个问题：**N=6 配更大的卖出缓冲区，能不能把换手压回 80 以内，同时守住门 9。**
不优化收益，收益列只作记录；判据写在最后一列，按门 8/门 9 的原文口径各判一次。

用法：python research/_round3_nbuf.py
"""
from __future__ import annotations

import gc
from pathlib import Path

import pandas as pd

import config
import data
import evaluate
import factors

CACHE = Path(__file__).with_name("_round3_nbuf_rows.csv")
P1, P3 = [20, 40, 60], [5, 10, 20]
# (N, 缓冲区倍数, 调仓周期)
# 前四行是主表；后两行只为一件事：换手能不能在不改 N 的前提下压到 80 以内。
# 调仓周期取 20 是有出处的——7.7.2 给平均持仓设的下界就是 20 个交易日。
ROWS = [(4, 3, 5), (4, 5, 5), (6, 3, 5), (6, 5, 5), (6, 5, 10), (8, 5, 5),
        (6, 3, 20), (8, 3, 20)]


def _worst(vals: list[float]) -> float:
    worst = 0.0
    for a, b in zip(vals, vals[1:]):
        base = max(abs(a), abs(b), 0.01)
        worst = max(worst, abs(a - b) / base)
    return worst


def _row(ds, prep, n: int, buf: int, reb: int) -> dict:
    weights = dict(config.FACTOR_WEIGHTS)
    feats = factors.build_all(ds, prep=prep, weights=weights)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])

    buy = config.BUY_RANK
    sell = buy * buf
    sub = max(buy + 1, sell // 2)
    base = evaluate.simulate(rank, ds.close, n_hold=n, sell_rank=sell,
                             sub_rank=sub, rebalance=reb)

    p1 = []
    for w in P1:
        f2 = factors.build_all(ds, prep=prep, weights=weights, mom_window=w)
        p1.append(evaluate.simulate(evaluate.rank_matrix(f2["score"], f2["eligible"]),
                                    ds.close, n_hold=n, sell_rank=sell,
                                    sub_rank=sub, rebalance=reb)["annual"])
        del f2
        gc.collect()
    p3_grid = sorted({*P3, 2 * reb})
    p3 = [evaluate.simulate(rank, ds.close, n_hold=n, sell_rank=sell,
                            sub_rank=sub, rebalance=d)["annual"] for d in p3_grid]

    del feats, rank
    gc.collect()

    years = len(ds.dates) / config.ANNUAL_TRADING_DAYS
    turn = base["trades"] / years
    d1, d3 = _worst(p1), _worst(p3)
    gate8 = turn <= config.GATE_MAX_ANNUAL_TRADES and base["annual_cost"] <= config.GATE_MAX_ANNUAL_COST
    gate9 = max(d1, d3) < config.GATE_PARAM_STABILITY
    return {
        "N": n, "缓冲": buf, "调仓": reb,
        "年化": base["annual"], "回撤": base["max_dd"], "夏普": base["sharpe"],
        "笔数": base["trades"], "年换手": turn, "年化成本": base["annual_cost"],
        "P1差": d1, "P3差": d3,
        **{f"P1-{k}": v for k, v in zip(P1, p1)},
        **{f"P3-{k}": v for k, v in zip(p3_grid, p3)},
        "门8": "过" if gate8 else "不过", "门9": "过" if gate9 else "不过",
    }


def main() -> int:
    ds = data.load_dataset()
    prep = factors.prepare(ds)

    done = pd.read_csv(CACHE) if CACHE.exists() else pd.DataFrame()
    rows = done.to_dict("records") if len(done) else []
    seen = {(r["N"], r["缓冲"], r["调仓"]) for r in rows}

    for n, buf, reb in ROWS:
        key = (n, buf, reb)
        if key in seen:
            print(f"skip N={n} buf={buf} reb={reb}", flush=True)
            continue
        print(f"run  N={n} buf={buf} reb={reb}", flush=True)
        rows.append(_row(ds, prep, n, buf, reb))
        pd.DataFrame(rows).to_csv(CACHE, index=False, encoding="utf-8-sig")

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 250, "display.max_columns", 40)
    show = df.copy()
    for c in ("年化", "回撤", "年化成本", "P1差", "P3差", "P1-20", "P1-40", "P1-60",
              "P3-5", "P3-10", "P3-20", "P3-40"):
        if c in show.columns:
            show[c] = show[c].map(lambda x: f"{x:+.1%}")
    show["夏普"] = show["夏普"].map(lambda x: f"{x:+.3f}")
    show["年换手"] = show["年换手"].map(lambda x: f"{x:.1f}")
    print("\n" + show.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
