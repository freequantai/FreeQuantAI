# Copyright https://aquantai.hongsu.top/

"""撮合摩擦探针：把"跌停卖不掉"（7.7.4）与"涨停买不到"（7.7.2）真正打开。

第零阶段到现在为止的所有数字（14.33% / -54.34% / 0.58）都建立在两个假设上：
调仓日想卖就一定卖得掉、想买就一定买得到。7.7.4 明令禁止把前者当成事实，而
7.7.2 对后者的处置（放弃涨停候选、顺延下一位）一直只写在规格里。这个探针把
两项逐项打开再合起来，回答四个问题：

1. 有多少笔离场信号恰好落在跌停日、多少个买点恰好撞上涨停？——潜在规模。
2. 打开之后年化掉多少、回撤变好还是变差？
3. 顺延期的损益符号是什么？——负号表示跌停之后继续跌，顺延确实在亏钱。
4. 两项同时打开还剩多少？——这是能拿去对外的保守口径。

不是参数扫描：只有两个开关（开/关），没有任何取值可挑。
"""

from __future__ import annotations

import sys

import data
import evaluate
import factors


def pct(x: float, nd: int = 2) -> str:
    return "—" if x != x else f"{x * 100:.{nd}f}%"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    print("撮合摩擦探针：跌停卖不掉（7.7.4）与涨停买不到（7.7.2）的实际代价")
    print()

    ds = data.load_dataset()
    print(f"样本 {len(ds.dates)} 个交易日 × {len(ds.codes)} 只")
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
    print(f"日均可交易 {float(feats['eligible'].sum(axis=1).mean()):.0f} 只")
    print()

    ld = data.limit_down_flags(ds.close_raw, ds.prev_close_raw)
    lu = data.limit_up_flags(ds.close_raw, ds.prev_close_raw)
    ld_any = ld.to_numpy()
    lu_any = lu.to_numpy()
    tradable = ds.close.notna().to_numpy()
    print("涨跌停标记的规模（只统计有价格的股票日）：")
    print(f"  跌停股票日 {int(ld_any.sum()):,} / 可交易股票日 {int(tradable.sum()):,}"
          f" = {ld_any.sum() / max(tradable.sum(), 1) * 100:.3f}%")
    print(f"  涨停股票日 {int(lu_any.sum()):,}"
          f" = {lu_any.sum() / max(tradable.sum(), 1) * 100:.3f}%")
    for name, flag in (("跌停", ld), ("涨停", lu)):
        per_day = flag.sum(axis=1)
        print(f"  单日{name}家数：中位 {float(per_day.median()):.0f}、"
              f"95 分位 {float(per_day.quantile(0.95)):.0f}、最大 {int(per_day.max())}")
    print()

    base = evaluate.simulate(rank, ds.close, record_trades=True)
    real = evaluate.simulate(rank, ds.close, record_trades=True, limit_down=ld)
    up = evaluate.simulate(rank, ds.close, record_trades=True, limit_up=lu)
    both = evaluate.simulate(rank, ds.close, record_trades=True,
                             limit_down=ld, limit_up=lu)

    # 潜在规模：参照组的 698 笔离场里，有多少笔的离场日本身就是跌停日
    cols = list(ds.close.columns)
    pos_of = {c: k for k, c in enumerate(cols)}
    ld_np = ld.reindex(index=ds.dates, columns=ds.close.columns).fillna(False).to_numpy()
    hit = 0
    for t in base["trade_log"]:
        k = pos_of.get(t["code"])
        if k is not None and ld_np[t["exit"], k]:
            hit += 1
    n_log = len(base["trade_log"])
    print("1) 潜在失效规模")
    print(f"   参照组已平仓 {n_log} 笔，其中 {hit} 笔的离场日当天跌停"
          f"（{hit / max(n_log, 1) * 100:.2f}%）——这些在旧回测里被当成"
          "「按收盘价卖掉了」。")
    print()

    print("2) 打开撮合之后")
    print()
    print("| 口径 | 年化 | 最大回撤 | 夏普 | 笔数 | 利用率 | 失效事件 | 顺延日 | 顺延损益 | 涨停跳过的买点 |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for name, r in (("基准（无涨跌停撮合）", base), ("仅跌停（7.7.4）", real),
                    ("仅涨停（7.7.2）", up), ("两者都开", both)):
        print(f"| {name} | {pct(r['annual'])} | {pct(r['max_dd'])} | {r['sharpe']:.2f} "
              f"| {r['trades']} | {pct(r['exposure_mean'], 1)} "
              f"| {r['limit_blocked']} | {r['limit_extra_days']} "
              f"| {pct(r['limit_pnl_delta'], 3)} | {r['limit_up_skipped']} |")
    print()

    d_ann = both["annual"] - base["annual"]
    d_dd = both["max_dd"] - base["max_dd"]
    d_sh = both["sharpe"] - base["sharpe"]
    print("3) 读法")
    print(f"   两者都开：年化 {pct(d_ann, 2)}（{'少' if d_ann < 0 else '多'}赚 "
          f"{abs(d_ann) * 100:.2f}pp）；最大回撤 {pct(d_dd, 2)}（"
          f"{'改善' if d_dd > 0 else '恶化'} {abs(d_dd) * 100:.2f}pp）；"
          f"夏普 {d_sh:+.2f}。")
    print(f"   跌停侧：失效事件 {real['limit_blocked']} 次、被动多持有 "
          f"{real['limit_extra_days']} 个交易日、20 日禁买令 {real['limit_bans']} 次、"
          f"顺延损益 {pct(real['limit_pnl_delta'], 3)}"
          f"（{'负=跌停后继续跌' if real['limit_pnl_delta'] < 0 else '正=跌停后反弹'}）。")
    print(f"   涨停侧：跳过的买入机会 {up['limit_up_skipped']} 次，年化 {pct(up['annual'] - base['annual'], 2)}。")
    print()
    print("   **不要把这里的差额当成摩擦的因果代价。** 被挡下的那笔买不到/卖不掉，钱会去")
    print("   买下一位候选或晚一天卖掉，之后每个调仓日的持仓都可能不同——单次运行的差额")
    print("   里混着路径分叉。能读的只有两件事：被挡的那只确实没买进/没卖掉（事件计数），")
    print("   以及**同时打开两项之后年化还剩多少**（这才是保守口径）。")
    print()
    print("   注意本探针仍有两项没做：停牌复牌顺延、除权强制卖出（以及 ST 的 5% 涨跌")
    print("   停会因缓存缺 is_st 而被漏标）。所以这里给出的年化仍是**上界**，不是实盘")
    print("   预期；它的用途是判断 14.33% 里有多少是「假设成交得了」撑起来的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
