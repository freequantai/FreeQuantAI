# Copyright https://aquantai.hongsu.top/

"""第 2 轮组合候选：删掉不达标的因子之后，合成与策略会变差吗，参数会不会更稳？

背景：`_round2_probe.py` 的结论是，15 日尺度上只有 MOM 与 LIQ 能过 16.6 的门槛
（VOL 最好 0.0269、VAL 最好 0.0190，怎么换定义都到不了 0.03）。按 16.6 第一步，不达标
的因子应该删。但"该删"与"删了之后更好"是两件事，所以要实测：

    1. 删因子之后，合成 RankIC / 分位单调性 / 多空收益是变好还是变差；
    2. 策略年化、回撤、笔数怎么变；
    3. **P1/P2/P3 的相邻差有没有改善**——第 1 轮门 9 挂在 P1（40→60 差 162%），
       如果删因子只是把年化摊薄、把噪声放大，那门 9 只会更难看。

同时验证 MOM 的定义微调：跳过 20 日时 0 日还是 1 日（skip=3 是为"动量"设计的，
方向翻了之后，跳过越少保留的反转越多）。

用法：python research/_round2_combo.py
只读 cache，不改 config（`config.MOM_SKIP` 在进程内临时改），输出到屏幕。
"""
from __future__ import annotations

import gc
import time
from pathlib import Path

import pandas as pd

import config
import data
import evaluate
import factors

H = 15
P1 = [20, 40, 60]
P2 = [2, 3, 5]
P3 = [5, 10, 20]


def _combo(ds, prep, label: str, weights: dict[str, float], skip: int) -> dict:
    config.MOM_SKIP = skip
    t0 = time.time()

    feats = factors.build_all(ds, prep=prep, weights=weights)
    score = feats["score"].where(feats["eligible"])
    fwd = feats["fwd"][H]

    s_r = evaluate.ic_summary(evaluate.ic_series(score, fwd, method="spearman"))
    s_p = evaluate.ic_summary(evaluate.ic_series(score, fwd, method="pearson"))
    _, ann = evaluate.quantile_portfolios(score, fwd, feats["eligible"])

    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
    base = evaluate.simulate(rank, ds.close)

    p1 = {w: evaluate.simulate(
        evaluate.rank_matrix(f2["score"], f2["eligible"]), ds.close)["annual"]
        for w, f2 in ((w, factors.build_all(ds, prep=prep, weights=weights, mom_window=w))
                      for w in P1)}

    buy = config.BUY_RANK
    p2 = {m: evaluate.simulate(rank, ds.close, sell_rank=buy * m,
                               sub_rank=max(buy + 1, buy * m // 2))["annual"] for m in P2}
    p3 = {d: evaluate.simulate(rank, ds.close, rebalance=d)["annual"] for d in P3}

    row = {
        "组合": label,
        "MOM跳过": skip,
        "合成RankIC": s_r["mean"],
        "合成IC": s_p["mean"],
        "合成IC_IR": s_p["ir"],
        "单调性": evaluate.monotonicity(ann),
        "多空": evaluate.long_short(ann),
        "年化": base["annual"],
        "回撤": base["max_dd"],
        "夏普": base["sharpe"],
        "笔数": base["trades"],
        "年化成本": base["annual_cost"],
        **{f"P1-{w}": v for w, v in p1.items()},
        **{f"P2-{m}": v for m, v in p2.items()},
        **{f"P3-{d}": v for d, v in p3.items()},
    }
    del feats, score, fwd, rank
    gc.collect()
    row["耗时"] = time.time() - t0
    return row


def _worst(row: dict, prefix: str) -> float:
    # df.apply(axis=1) 传进来的是 Series，直接迭代拿到的是**值**不是键
    row = row.to_dict() if hasattr(row, "to_dict") else row
    keys = [k for k in row if k.startswith(prefix + "-")]
    vals = [row[k] for k in keys]
    worst = 0.0
    for a, b in zip(vals, vals[1:]):
        base = max(abs(a), abs(b), 0.01)
        worst = max(worst, abs(a - b) / base)
    return worst


CACHE = Path(__file__).with_name("_round2_combo_rows.csv")


def main() -> int:
    ds = data.load_dataset()
    prep = factors.prepare(ds)

    cands = [
        ("现状 30/25/15/15", {"MOM": 30, "VOL": 25, "VAL": 15, "LIQ": 15}, 3),
        ("同权重，跳过改 1", {"MOM": 30, "VOL": 25, "VAL": 15, "LIQ": 15}, 1),
        ("MOM30+LIQ15，跳过 1", {"MOM": 30, "LIQ": 15}, 1),
        ("MOM30+VOL25+LIQ15，跳过 1", {"MOM": 30, "VOL": 25, "LIQ": 15}, 1),
        ("MOM30+VAL15+LIQ15，跳过 1", {"MOM": 30, "VAL": 15, "LIQ": 15}, 1),
    ]

    # 每个组合约 5 分钟，一次跑完要半小时。先落盘再打印：上一版把结果全放在内存里，
    # 终端超时被杀，29 分钟的计算一行没留下。断点续跑比"这次运气好"可靠。
    done = pd.read_csv(CACHE) if CACHE.exists() else pd.DataFrame()
    rows = done.to_dict("records")
    have = set(done["组合"]) if not done.empty else set()
    for label, w, skip in cands:
        if label in have:
            print(f"… {label}（已算过，跳过）", flush=True)
            continue
        print(f"… {label}", flush=True)
        rows.append(_combo(ds, prep, label, w, skip))
        pd.DataFrame(rows).to_csv(CACHE, index=False)

    df = pd.DataFrame(rows)
    df["P1相邻差"] = df.apply(lambda r: _worst(r, "P1"), axis=1)
    df["P2相邻差"] = df.apply(lambda r: _worst(r, "P2"), axis=1)
    df["P3相邻差"] = df.apply(lambda r: _worst(r, "P3"), axis=1)

    pd.set_option("display.width", 250, "display.max_columns", 60)
    show = df.copy()
    for c in show.columns:
        if c in ("组合", "MOM跳过", "笔数"):
            continue
        if c in ("P1相邻差", "P2相邻差", "P3相邻差"):
            show[c] = show[c].map(lambda x: f"{x:.0%}")
        elif c == "耗时":
            show[c] = show[c].map(lambda x: f"{x:.0f}s")
        else:
            show[c] = show[c].map(lambda x: f"{x:+.2%}" if c in ("年化", "多空", "年化成本")
                                  else f"{x:+.3f}")
    print("\n" + show.to_string(index=False))
    print("\n门槛：合成 RankIC 看方向与强弱，门 1 要单调性≥0.8 且多空>10%，"
          "门 9 要 P1/P2/P3 相邻差<30%。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
