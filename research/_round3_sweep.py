# Copyright https://aquantai.hongsu.top/

"""第 3 轮可行性：改 N 与调仓周期之后，门 9 的另外四项还守得住吗？

`_round3_nhold.py` 与 `_round3_nbuf.py` 只测了 P1（动量窗口）与 P3（调仓周期）。但门 9
的真实口径是 **P1~P6 六项扫描取最差**（run_phase0.stability → judge 第 9 条）：

    第 1 轮 stability.csv：P1 162%、P2 38%、P3 92%、P4 12%、P5 62%、P6 16%
    最差项是 P1，但 P2/P3/P5 也都不合格。

也就是说，"N=6 就过门 9"这句话在下结论前必须补上 P2/P4/P5/P6——**P5 行业中性化开/关
在第 1 轮是 62%**，它跟持仓只数几乎无关，很可能才是真门槛。

本脚本直接用流水线的 `sweep_params` 与 `stability` 跑一遍完整六项，只是把
`evaluate.simulate` 的默认 `n_hold` / `rebalance` 临时换成待评估的组合。
不改 config，不落盘。

用法：python research/_round3_sweep.py 6 20
"""
from __future__ import annotations

import sys

import pandas as pd

import config
import data
import evaluate
import factors
import run_phase0


def main(argv: list[str]) -> int:
    n = int(argv[0]) if argv else 6
    reb = int(argv[1]) if len(argv) > 1 else 20

    ds = data.load_dataset()
    prep = factors.prepare(ds)
    bench, bench_note = run_phase0.load_benchmark(ds)
    if bench is None:
        bench = evaluate.proxy_benchmark(ds.close, factors.build_all(ds, prep=prep)["eligible"])
    print(f"N={n} 调仓={reb} 基准={bench_note}", flush=True)

    # 只替换默认值：sweep_params 里 P3/P4 显式传参的仍以它自己传的为准，
    # 其余（P1/P2/P5/P6 以及基准组合）走这里的默认。
    orig = evaluate.simulate

    def patched(rank, px, **kw):
        kw.setdefault("n_hold", n)
        kw.setdefault("rebalance", reb)
        return orig(rank, px, **kw)

    feats = factors.build_all(ds, prep=prep)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])

    base = orig(rank, ds.close, n_hold=n, rebalance=reb)
    years = len(ds.dates) / config.ANNUAL_TRADING_DAYS
    print(f"基准组合：年化 {base['annual']:.2%} 回撤 {base['max_dd']:.2%} "
          f"夏普 {base['sharpe']:.3f} 笔数 {base['trades']} "
          f"年换手 {base['trades'] / years:.1f} 年化成本 {base['annual_cost']:.2%}", flush=True)

    evaluate.simulate = patched
    try:
        sweep = run_phase0.sweep_params(ds, prep, feats, rank, bench)
    finally:
        evaluate.simulate = orig

    pd.set_option("display.width", 220, "display.max_columns", 20)
    show = sweep.copy()
    show["年化"] = show["年化"].map(lambda x: f"{x:+.1%}")
    show["最大回撤"] = show["最大回撤"].map(lambda x: f"{x:+.1%}")
    show["夏普"] = show["夏普"].map(lambda x: f"{x:+.2f}")
    show["年化成本"] = show["年化成本"].map(lambda x: f"{x:.1%}")
    print(show.to_string(index=False), flush=True)

    stab = run_phase0.stability(sweep)
    word = stab.copy()
    word["最大相邻差"] = word["最大相邻差"].map(lambda x: f"{x:.0%}")
    print(word.to_string(index=False), flush=True)

    worst = stab.loc[stab["最大相邻差"].idxmax()]
    print(f"\n门 9 最差项：{worst['参数']} {worst['最大相邻差']:.0%}"
          f"（{worst['发生位置']}）→ {'过' if worst['最大相邻差'] < config.GATE_PARAM_STABILITY else '不过'}",
          flush=True)
    turn = base["trades"] / years
    gate8 = turn <= config.GATE_MAX_ANNUAL_TRADES and base["annual_cost"] <= config.GATE_MAX_ANNUAL_COST
    print(f"门 8：{turn:.1f} 笔/年、成本 {base['annual_cost']:.2%} → {'过' if gate8 else '不过'}",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
