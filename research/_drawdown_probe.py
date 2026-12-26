# Copyright https://aquantai.hongsu.top/

"""8.5 回撤降档探针：那五档阈值第一次进回测，结论是它不能当回撤方案用。

第零阶段对外数字（14.33% / -54.34% / 0.58）都是**不设回撤熔断**的结果。8.5 的
五档表一直只是规格：15% 降为 3 只、20% 降为 1 只并停止新开仓、≥30% Kill Switch。
而 -54.34% 已经把 15% 那道线甩开三倍多，8.5.1 又预测"约六成年份触发一次"——
这两件事都没被检验过。这个探针把它们逐格量出来，并回答一个更要紧的问题：
**装上 8.5 之后，回撤真的会变小吗？**

答案是**不会**，而且原因值得写进规格：

1. **照字面自动化 = 吸收态**（B 格）。用本组合自己的净值当回撤判据时，降档把
   九成资金变成现金，净值再没有能力涨回峰值，于是判据永远停在阈值之上、永远
   解不开。实测年化 0.19%、利用率 2.3%、15.5 年里只掉进去一次就从没出来。
2. **换成影子净值判据也只是"慢慢锁死"**（C 格）。判据不再依赖自己的 P&L，可是
   8.5 的阈值是**相对历史最高净值**：基准自己的峰值在 2015 年，直到 2025 年才
   重新收复，这十年里熔断组一直被压在 3 只以下，于是它也涨不回自己的峰值。
   结果是年化 3.81%、最大回撤 **-67.31%（比不装熔断的 -54.34% 更深）**。
3. 所以 **-67.31% 不是"亏得更多"，而是"起点之后再没回到峰值"**——最大回撤这个
   指标在降档组上失真：它奖励"敢满仓熬到反弹"，惩罚"降了仓熬不到"。用最大
   回撤给熔断方案打分，方向会反。
4. 8.5.1 的**频率**预测基本对得上（15% 预测约 9 次、实测 12 次），但它只算了
   "触发几次"，没算"每次持续多久"：实测 194 个调仓日里有 132 个落在 ≥15% 档内
   （68%）。**一次 15% 的回撤在这个策略里不是几周，是两三年。** 这才是 8.5 在
   这段样本上失效的真正原因，而不是阈值偏了一两个点。
5. 唯一不锁死的是"只用首档、不禁买"（D 格）：年化 11.78%（-2.55pp）、回撤
   -51.72%（+2.62pp）、夏普 0.62。它是一个干净的"少赚换波动"的交易，但**不是
   收益改善**，而且"只保留第几档"本身就是同一段样本上的选择，不能采纳。
6. 门 8（年化笔数 ≤ 80）在每一格都没破——降档减少持仓，反而降低了换手。

**这不是参数扫描。** 15/20/25/30 是 8.5 在测量之前就写死的，C 格是规格的原文。
B/D/E 三格是诊断：它们存在的目的是说明"为什么更好的那一格仍然不能采纳"
（在同一段样本上挑阈值＝20.4 禁止的那件事），而不是拿来当新参数。
"""

from __future__ import annotations

import sys

import data
import evaluate
import factors
from config import ANNUAL_TRADING_DAYS, REBALANCE_DAYS

SHADOW = "shadow"     # 用影子账户净值判回撤（近似 8.5.2 的健康度恢复）
OWN = "own"           # 用本组合自己的净值（照字面自动化）


def pct(x: float, nd: int = 2) -> str:
    return "—" if x != x else f"{x * 100:.{nd}f}%"


# 2.0 表示"这一档永不触发"（回撤不可能 ≥200%），用来做"仅首档"的对照。
CASES = [
    # 名称, 是否启用, 四档阈值, 回撤判据
    ("A 基准（不设熔断）", False, evaluate.DD_TIERS, OWN),
    ("B 8.5 全档 · 自有净值", True, (0.15, 0.20, 0.25, 0.30), OWN),
    ("C 8.5 全档 · 影子净值", True, (0.15, 0.20, 0.25, 0.30), SHADOW),
    ("D 仅首档 15% · 自有净值", True, (0.15, 2.0, 2.0, 2.0), OWN),
    ("E 首档 20% · 影子净值", True, (0.20, 0.25, 0.30, 2.0), SHADOW),
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    print("8.5 回撤降档探针：五档阈值进回测之后，收益与回撤各付出什么")
    print()

    ds = data.load_dataset()
    print(f"样本 {len(ds.dates)} 个交易日 × {len(ds.codes)} 只"
          f"（{ds.dates[0].date()} ～ {ds.dates[-1].date()}）")
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
    years = len(ds.dates) / ANNUAL_TRADING_DAYS
    n_rebal = -(-len(ds.dates) // REBALANCE_DAYS)
    print(f"日均可交易 {float(feats['eligible'].sum(axis=1).mean()):.0f} 只、"
          f"样本 {years:.2f} 年、调仓日 {n_rebal} 个")
    print()

    base = evaluate.simulate(rank, ds.close)
    shadow = base["equity"]      # 影子账户：不设熔断那一次走出来的净值
    print(f"  A 基准（不设熔断）：年化 {pct(base['annual'])}、回撤 {pct(base['max_dd'])} —— 算完")
    print()

    rows = [("A 基准（不设熔断）", False, evaluate.DD_TIERS, OWN, base)]
    for name, on, tiers, src in CASES[1:]:
        r = evaluate.simulate(
            rank, ds.close,
            dd_control=on,
            dd_tiers=tiers,
            dd_equity=shadow if src == SHADOW else None,
        )
        rows.append((name, on, tiers, src, r))
        print(f"  {name}：年化 {pct(r['annual'])}、回撤 {pct(r['max_dd'])} —— 算完")
    print()

    print("| 口径 | 年化 | 最大回撤 | 夏普 | 年化笔数 | 利用率 | 掉进熔断 | 首档/次档/三档/四档 | ≥15% 的调仓日 |")
    print("|---|---:|---:|---:|---:|---:|---:|---|---:|")
    for name, on, tiers, src, r in rows:
        print(f"| {name} | {pct(r['annual'])} | {pct(r['max_dd'])} | {r['sharpe']:.2f} "
              f"| {r['annual_trades']:.1f} | {pct(r['exposure_mean'], 1)} "
              f"| {r['dd_episodes'] if on else '—'} "
              f"| {'/'.join(str(x) for x in r['dd_entries']) if on else '—'} "
              f"| {r['dd_rebal'][0] if on else '—'} |")
    print()

    own = rows[1][4]
    sh = rows[2][4]
    print("1) 照字面自动化 8.5 = 吸收态（B 格）")
    print(f"   年化 {pct(own['annual'])}、利用率 {pct(own['exposure_mean'], 1)}、"
          f"年化笔数 {own['annual_trades']:.1f}、只掉进去 {own['dd_episodes']} 次，"
          f"此后 {own['dd_rebal'][0]} / {n_rebal} 个调仓日全在 ≥15% 档内。")
    print("   掉进去之后就再没出来：降档把九成资金变成现金，净值涨不回峰值，于是回撤判据")
    print("   永远停在阈值之上。**这一格不是 8.5 的效果，是「把 8.5.2 交给程序执行」的")
    print("   后果**——8.5.2 写「恢复必须人工确认」不是纪律要求，是这个机制能不能自己解开。")
    print()

    print("2) 换成影子净值判据也只是慢慢锁死（C 格）")
    d_ann = sh["annual"] - base["annual"]
    d_dd = sh["max_dd"] - base["max_dd"]
    print(f"   年化 {pct(sh['annual'])}（{d_ann * 100:+.2f}pp）、"
          f"最大回撤 {pct(sh['max_dd'])}（{d_dd * 100:+.2f}pp）、"
          f"夏普 {sh['sharpe']:.2f}（{sh['sharpe'] - base['sharpe']:+.2f}）、"
          f"利用率 {pct(sh['exposure_mean'], 1)}、年化笔数 {sh['annual_trades']:.1f}。")
    print(f"   回撤反而**更深** {abs(d_dd) * 100:.2f}pp。原因不是「亏得更多」，是「起点之后")
    print("   再没回到峰值」：8.5 的阈值是相对历史最高净值，而基准自己的峰值（2015）直到")
    print("   2025 年才重新收复——这十年里熔断组一直被压在 3 只以下，于是它也涨不回自己的")
    print("   峰值。**最大回撤这个指标在降档组上失真：它奖励「敢满仓熬到反弹」，惩罚「降了")
    print("   仓熬不到」。用最大回撤给熔断方案打分，方向会反。**")
    print()

    print("3) 8.5.1 的频率对账：频率对得上，持续时间完全没有")
    for name, on, tiers, src, r in rows[1:]:
        if not on:
            continue
        if r["dd_episodes"] == 0:
            print(f"   {name}：样本内一次都没触发。")
            continue
        per = r["dd_episodes"] / years
        kept = r["dd_rebal"][0] / n_rebal
        print(f"   {name}：掉进去 {r['dd_episodes']} 次 / {years:.2f} 年 = "
              f"{per:.2f} 次/年（约 {1 / per:.1f} 年一次）；"
              f"占掉 {r['dd_rebal'][0]} / {n_rebal} 个调仓日（{kept * 100:.0f}%）")
    print(f"   8.5.1 的预测：15% 约六成年份一次（≈ {years * 0.6:.0f} 次）、"
          f"20% 约三成年份一次（≈ {years * 0.3:.0f} 次）——**次数上大致对得上**。")
    print("   但 8.5.1 只算「多久触发一次」，没算「每次持续多久」：一次 15% 的回撤在这个")
    print("   策略里不是几周，是两三年。这才是 8.5 在 20 日调仓粒度上失效的真正原因，")
    print("   而不是阈值偏了一两个点。")
    print()

    print("4) 深档里发生了什么：C 格逐年（结尾四舍五入到三位）")
    eq = sh["equity"]
    base_eq = base["equity"]
    dd_c = eq / eq.cummax() - 1.0
    year = eq.index.year
    print("   | 年份 | C 年末净值 | C 年内最深 | A 年末净值 |")
    print("   |---|---:|---:|---:|")
    for y in sorted(set(year)):
        m = year == y
        print(f"   | {y} | {eq[m].iloc[-1]:.3f} | {pct(float(dd_c[m].min()))} "
              f"| {base_eq[m].iloc[-1]:.3f} |")
    print()
    print("   2015 年 C 到 2.320 之后，2016～2024 是一条 1.79 → 1.04 的单边下行，而同期")
    print("   基准从 4.84 走到 4.53（中间 2021 才见底）。**降档组不是「少赚一点」，是")
    print("   「在被套住的那十年里一直少赚」**——这正是「低卖、不买回」的完整形态。")
    print()

    print("5) 诊断：为什么更好的那一格也不能采纳")
    for name, on, tiers, src, r in rows[3:]:
        print(f"   {name}：年化 {pct(r['annual'])}（{(r['annual'] - base['annual']) * 100:+.2f}pp）、"
              f"回撤 {pct(r['max_dd'])}（{(r['max_dd'] - base['max_dd']) * 100:+.2f}pp）、"
              f"夏普 {r['sharpe']:.2f}、笔数 {r['annual_trades']:.1f}、"
              f"掉进去 {r['dd_episodes']} 次。")
    print("   D 格（只用首档、不禁买）是唯一不锁死的一格：年化 -2.55pp 换回撤 +2.62pp、")
    print("   夏普 0.58 → 0.62。它是一个干净的「少赚换波动」的交易，**但不是收益改善**；")
    print("   而且「只保留第几档」本身就是同一段样本上的选择（20.4 禁止），所以不采纳。")
    print("   **8.5 的 15/20/25/30 一个字都不改**，改的是它的定位——见下面第 6 节。")
    print()

    print("6) 这条测量改变了 8.5 的定位，三件事必须一起写进规格")
    print("   1) **8.5 是暴露开关，不是回撤方案。** 它能让「未来的风险敞口」变小（利用率")
    print("      98.2% → 40.0%），但装上去之后最大回撤从 -54.34% 变成 -67.31%。所以")
    print("      「任何实盘化之前必须先解决回撤」这句话不能靠 8.5 兑现。")
    print("   2) **它的恢复判据必须是外生的。** 用自有净值 → 永久锁定（0.19%）；用影子")
    print("      净值 → 十年锁定（3.81%）。8.5.2 已经写了「恢复必须人工确认」，这里补上")
    print("      原因：不是纪律，是这个机制自己解不开。")
    print("   3) **回测里保持默认关闭。** 打开它得到的不是一个「更保守的收益率」，而是")
    print("      一条被锁死的路径，它和基准不可比。要报就报整张表，不要单独报 3.81%。")
    print()
    print("   还有两处口径：≥30% 的 Kill Switch 只计数、不终止（8.4 规定它不自动清仓，")
    print("   终止等于把净值曲线冻在那一天）；强制卖出按收盘价成交、不计跌停卖不掉，")
    print("   而降档恰好发生在跌停最密集的时候，所以 C 格的年化仍是上界。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
