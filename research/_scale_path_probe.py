# Copyright https://aquantai.hongsu.top/

"""20.3.5 规模升级探针：本金从 5 万加到 10 万，究竟能换回多少年化？

20.3.5 写着"规模升级时第一件事是把持仓数提上去，而不是提高单票金额"，并给出
一张表（5 万/6 只、10 万/8 只）。那张表一直是**说法**，不是数字——因为回测里
"钱"只通过一条链子起作用：

    本金 ÷ 持仓数 = 单票金额 → 100 股整手 → 能买得起的最高价 → 股票池

5 万 / 6 只时单票 8,333 元，一手最多 9,000 元，所以 90 元以上整段不可交易；10 万
/ 8 只时单票 12,500，上限抬到 135 元。这个探针把这条链子逐档打开，回答四件事：

1. 池子到底宽了多少？（日均可交易只数）
2. 年化、回撤、夏普各变多少？
3. 年化笔数会不会破门 8 的 80 笔硬线？（N=8 的换手本来就更高）
4. **"先加只数、后加金额"这条原则成立吗？**——四个格子的分解能直接回答它，
   而且可能推翻它。若"只加钱、不加只数"（10 万/6 只）反而更好，那 20.3.5 的
   原则就该改写，不该继续印在规格里。

四个格子是 2×2 设计，不是参数扫描：

| 格子 | 本金 | 只数 | 单票 | 价格上限 | 相对基准变了什么 |
|---|---:|---:|---:|---:|---|
| A 基准 | 5 万 | 6 | 8,333 | ~90 | — |
| B 只加只数 | 5 万 | 8 | 6,250 | ~67.5 | 分散↑、池子↓ |
| C 20.3.5 的 10 万行 | 10 万 | 8 | 12,500 | ~135 | 两者都↑ |
| D 只加钱 | 10 万 | 6 | 16,667 | ~180 | 池子↑ |

一处口径要提前说清：回测对所有格子都用同一个 0.30% 的平摊费率，而真实佣金在
8,333 元上是双向 0.332%、在 12,500 元上是 0.292%。也就是说**回测给 5 万那一档
少算了成本、给 10 万那一档多算了成本**，方向对我们不利——所以凡是从大规模格子
里读出来的改善，都是偏保守的下限。
"""

from __future__ import annotations

import sys

import data
import evaluate
import factors


def pct(x: float, nd: int = 2) -> str:
    return "—" if x != x else f"{x * 100:.{nd}f}%"


# 单票金额的三档配套：min/max 与 target 同比例（config 里 8,333 : 5,333 : 9,000
# 就是 1 : 0.64 : 1.08），这样"换本金"不会顺手改掉出价规则。
CASES = [
    # 名称, 本金, 只数, 单票目标, 下限, 上限
    ("A 基准 5 万 / 6 只", 50_000, 6, 8_333, 5_333, 9_000),
    ("B 只加只数 5 万 / 8 只", 50_000, 8, 6_250, 4_000, 6_750),
    ("C 20.3.5 10 万 / 8 只", 100_000, 8, 12_500, 8_000, 13_500),
    ("D 只加钱 10 万 / 6 只", 100_000, 6, 16_667, 10_667, 18_000),
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    print("20.3.5 规模升级探针：本金 → 单票金额 → 价格上限 → 股票池 → 年化")
    print()

    ds = data.load_dataset()
    if ds.universe is None:
        print("缓存缺 universe 表，无法重算股票池——本探针的全部内容就是重算池子。")
        return 2
    print(f"样本 {len(ds.dates)} 个交易日 × {len(ds.codes)} 只")
    prep = factors.prepare(ds)
    # 因子与综合分只算一次：换本金改的是池子，不是因子。综合分不含池子信息
    # （combine_ranks 只按缺失档位打折），所以四个格子可以共用同一张 score。
    feats = factors.build_all(ds, prep=prep)
    score = feats["score"]
    print(f"基准池（config 现行金额）日均可交易 "
          f"{float(feats['eligible'].to_numpy().sum() / len(ds.dates)):.0f} 只")
    print()

    rows = []
    for name, capital, n_hold, target, amin, amax in CASES:
        eligible = data.build_eligible(
            ds.dates, ds.codes, ds.close, ds.close_raw, ds.prev_close_raw,
            ds.amount, ds.universe,
            amount_target=target, amount_min=amin, amount_max=amax,
        )
        pool = factors.eligible_from(ds, prep, score, base=eligible)
        daily = float(pool.to_numpy().sum() / len(ds.dates))
        rank = evaluate.rank_matrix(score, pool)
        r = evaluate.simulate(rank, ds.close, n_hold=n_hold, record_trades=True)
        ceiling = amax / 100.0
        rows.append((name, capital, n_hold, target, ceiling, daily, r))
        print(f"  {name}：单票 {target:,} 元、一手上限约 {ceiling:.0f} 元、"
              f"日均池 {daily:.0f} 只 —— 算完")
    print()

    print("| 格子 | 本金 | 只数 | 单票 | 价格上限 | 日均池 | 年化 | 最大回撤 | 夏普 | 年化笔数 | 利用率 |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for name, capital, n_hold, target, ceiling, daily, r in rows:
        print(f"| {name} | {capital // 10000} 万 | {n_hold} | {target:,} | {ceiling:.0f} 元 "
              f"| {daily:.0f} | {pct(r['annual'])} | {pct(r['max_dd'])} | {r['sharpe']:.2f} "
              f"| {r['annual_trades']:.1f} | {pct(r['exposure_mean'], 1)} |")
    print()

    base = rows[0][6]
    print("读法：")
    print()
    for name, _, n_hold, _, _, daily, r in rows[1:]:
        d_ann = r["annual"] - base["annual"]
        d_dd = r["max_dd"] - base["max_dd"]
        d_pool = daily - rows[0][5]
        print(f"- {name}：年化 {pct(d_ann)}（{d_ann * 100:+.2f}pp）、"
              f"回撤 {d_dd * 100:+.2f}pp、夏普 {r['sharpe'] - base['sharpe']:+.2f}、"
              f"池子 {d_pool:+.0f} 只、年化笔数 {r['annual_trades']:.1f}"
              f"（门 8 硬线 {80}）。")
    print()
    print("    **这几格不是「规模升级的收益」，是「同一套因子换一个交易半径」的对照。**")
    print("    本金翻倍本身不产生 alpha；它只把 90～180 元那一段高价股放回候选池。")
    print("    所以正确的读法是：C 相对 A 的差额 = 20.3.5 那张表的真实标价，")
    print("    而 B 与 D 是它的两个偏旁——一个只加只数（池子反而更窄），")
    print("    一个只加钱（只数不变）。三者放在一起才能判断规格里那句")
    print("    「先把只数提上去、不要先提单票金额」到底成立不成立。")
    print()
    print("    还有两条限制必须同时读：")
    print("    1) 本金翻倍意味着**最大回撤的绝对金额也翻倍**（-54% 对 10 万就是 -5.4 万），")
    print("       而 8.5 的 15% 熔断阈值在任何一个格子里都没被解决——规模升级不改善回撤，")
    print("       它只放大可用池子。")
    print("    2) 佣金口径按 0.30% 平摊，对 5 万那一档偏低（真实 0.332%）、对 10 万那一档")
    print("       偏高（真实 0.292%）。所以从 C/D 读出的改善是**下限**，不是上限。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
