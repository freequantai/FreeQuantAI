# Copyright https://aquantai.hongsu.top/

"""择时（7.8）的真实效果：把"半仓"还原成"少买几只、钱留现金"之后再测一次。

背景。`simulate` 原先按 `total / active` 定单笔金额，降档时把仓位合并到少数几只，
暴露仍是 100%——那是集中，不是防御。P6 扫描因此给出 21～22% 的年化，同时最大
回撤从 -54.34% 恶化到 -56.55%，与 7.8 开头"目标是控制回撤，不是提高收益"相反。
7.8 的档位表自己写明了正确口径：50% 档 = 3 只、25% 档 = 1 只且"实际暴露 16.7%"，
即单笔恒为 total / 6。修完再测，才知道择时到底有没有用。

本探针不引入任何新参数：只跑 7.8 已经写死的档位表，MA 长度取 P6 原有的三个格。
"""
import sys

import pandas as pd

import config
import data
import evaluate
import factors
import run_phase0


def tier_share(exp: pd.Series) -> dict[float, float]:
    """各档位占样本的比例：用来判断"择时有没有真的降过档"。"""
    v = pd.Series(exp).dropna()
    return {float(t): float((v == t).mean()) for t in config.TIMING_TIERS}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    ds = data.load_dataset()
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
    bench, note = run_phase0.load_benchmark(ds)
    print("择时探针（7.8）：有择时 vs 无择时，单笔恒为 total / n_hold")
    print(f"基准：{note}")
    print(f"样本 {len(ds.dates)} 个交易日 × {len(ds.codes)} 只，"
          f"日均可交易 {feats['eligible'].sum(axis=1).mean():.0f} 只")
    print()

    base = evaluate.simulate(rank, ds.close)
    rows = [("无择时", base, None)]

    for ma in config.PARAM_GRIDS["P6 择时均线长度"]:
        exp = evaluate.timing_exposure(bench, int(ma))
        rows.append((f"MA{int(ma)}", evaluate.simulate(rank, ds.close, exposure=exp),
                     tier_share(exp)))

    head = ("| 择时 | 年化 | 最大回撤 | 夏普 | 笔数 | 实测利用率 | 满仓/半仓/一档 | "
            "对基准的夏普增量 | 判定 |")
    print(head)
    print("|---|---:|---:|---:|---:|---:|---|---:|---|")
    for name, r, share in rows:
        tiers = "—" if share is None else " / ".join(f"{v:.1%}" for v in share.values())
        d_sharpe = r["sharpe"] - base["sharpe"]
        if share is None:
            verdict = "参照"
        else:
            # max_dd 是负值，越接近 0 回撤越小；「改善」是 >，不是 <。
            better_sharpe = r["sharpe"] > base["sharpe"]
            better_dd = r["max_dd"] > base["max_dd"]
            if not better_sharpe:
                verdict = "删除（夏普未改善，16.5）"
            elif better_dd:
                verdict = "保留（夏普与回撤同时改善）"
            else:
                verdict = "观察（夏普升但回撤恶化）"
        print(f"| {name} | {r['annual']:.2%} | {r['max_dd']:.2%} | {r['sharpe']:.2f} | "
              f"{r['trades']} | {r['exposure_mean']:.1%} | {tiers} | "
              f"{d_sharpe:+.2f} | {verdict} |")

    print()
    print("读法：")
    print("1. 「实测利用率」是 (持仓市值 ÷ 总资产) 的逐日平均。无择时应接近 100%，")
    print("   降档时应明显低于 100% —— 若仍接近 100%，说明降档又变成了合并仓位。")
    print("2. 7.8 的目标是压回撤。夏普升但回撤恶化，说明它靠的是集中，不是防御，")
    print("   这种结果不能拿来说「择时有效」；夏普与回撤同时改善才算达标。")
    print("3. 作为对照：按修正前的 total / active 口径，MA40/60/120 会给出 "
          "21.24% / 22.07% / 21.19%，同时最大回撤恶化到 -57.66% / -56.55% / -58.91%")
    print("   —— 那一组数字是「把仓位合并到 3 只甚至 2 只」，不是择时。")
    print(f"4. 三个 MA 长度是 P6 的原格（{config.PARAM_GRIDS['P6 择时均线长度']}），"
          "本探针没有新增任何取值。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
