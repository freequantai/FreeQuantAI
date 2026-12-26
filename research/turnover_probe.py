# Copyright https://aquantai.hongsu.top/

"""测"排名阈值几何"决定的年换手率——支撑 7.6.1 / 7.9 那张表的可复现脚本。

要回答的问题
------------
7.6.1 说"每周调仓 + 15 日平均持仓 = 67 笔/年"，而 7.7.2 的优先级 5 写的是
"持有满 20 个交易日且排名未进前 40 名"才卖。20 日下限与 15 日平均持仓
互相矛盾，所以 7.9 的成本表不能只有 67 这一个点，必须有上下界。

为什么用随机排名
----------------
这里测的是**规则几何**（前 40 买入 / 前 120 卖出 / 满 20 日强制换仓）决定的换手，
不是因子有多好。用独立同分布（iid）的随机排名，等于假设"综合得分没有任何持续性"，
得到的换手是上界。真实因子排名有持续性（周度自相关通常 0.8 以上），所以实际值
一定低于这个上界。

实测结果（750 个交易日、每周调仓、3 个随机种子取均值）：

    N=400   年换手 143.7 笔   平均持仓 6.96 日
    N=1500  年换手 184.0 笔   平均持仓 5.44 日
    N=4000  年换手 195.1 笔   平均持仓 5.13 日

池子越宽，换手越高：前 40 名占全池的比例从 10% 降到 1%，一只刚买入的票
在下周跌破前 120 名的概率也就越高。这解释了一件反直觉的事——**缓冲带在
排名无持续性时几乎不起作用**，它只在排名有持续性时才有意义。

对照的另一端：若每个仓位都恰好活到 20 日下限才被强制换仓，年换手 = 4×250÷20 = 50 笔。
所以 50（纯时间止损）到 195（纯随机排名）构成了实测的合理区间，7.9 的验收线
80 笔落在其中，不是拍脑袋定的。

用法：
    python research/turnover_probe.py
"""

from __future__ import annotations

import time

import numpy as np
import pandas as pd

import config
import evaluate


def run(n_codes: int, n_days: int, seed: int) -> dict:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2010-01-04", periods=n_days)
    cols = [f"{600000 + i:06d}" if i % 3 else f"{300000 + i:06d}" for i in range(n_codes)]

    # 随机排名：每个调仓日重排一次，周内不变（对应 7.6.1 的"每周调仓"）
    rank_np = np.full((n_days, n_codes), np.nan)
    for start in range(0, n_days, config.REBALANCE_DAYS):
        end = min(start + config.REBALANCE_DAYS, n_days)
        order = rng.permutation(n_codes) + 1
        rank_np[start:end, :] = order[None, :]
    rank = pd.DataFrame(rank_np, index=idx, columns=cols)

    # 价格只为让净值有意义，不参与笔数统计；成本置 0，避免成本反过来影响成交路径
    ret = rng.normal(0.0003, 0.02, (n_days, n_codes))
    px = pd.DataFrame(10.0 * np.cumprod(1.0 + ret, axis=0), index=idx, columns=cols)

    t0 = time.time()
    res = evaluate.simulate(rank, px, cost=0.0)
    years = n_days / config.ANNUAL_TRADING_DAYS
    return {
        "N": n_codes,
        "笔数": res["trades"],
        "年换手": res["trades"] / years,
        "平均持仓(日)": config.N_HOLD * n_days / res["trades"] if res["trades"] else np.nan,
        "利用率": res["exposure_mean"],
        "秒": time.time() - t0,
    }


def main() -> None:
    rows = []
    for n in (400, 1500, 4000):
        for seed in (1, 2, 3):
            rows.append(run(n, 750, seed))
    df = pd.DataFrame(rows)

    print("iid 随机排名下的换手（年换手与平均持仓取 3 个种子的均值）")
    print(df.groupby("N")[["年换手", "平均持仓(日)", "利用率"]].mean().round(2).to_string())
    print()
    print("同组内的离散度（换手应几乎不随种子变化，否则说明测的是噪声）")
    print(df.groupby("N")[["年换手"]].agg(["min", "max"]).round(2).to_string())
    print()
    print("对照：4 × 250 ÷ 20 = 50 笔（全部走 7.7.2 优先级 5 的 20 日下限）")


if __name__ == "__main__":
    main()
