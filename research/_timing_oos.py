# Copyright https://aquantai.hongsu.top/

"""择时（7.8）的样本外一次：2026 年，预声明的三格，只报结果不改参数。

7.8.1 在 2010-2025 那段上把 MA60 判了死刑（夏普 0.53 < 0.58），并把 MA120 记成
"将来真有样本外数据时的**预声明候选**"，明确不许因为那一格好看就写进 config。
现在 2026 有了数据、而且从未参与过任何选择，所以这是规格自己要求的那个检验。

**协议写在跑之前，不许事后改：**
- MA 长度只取 P6 原有的三格（40 / 60 / 120），不新增取值、不试第四格；
- 档位表、极端跌幅阈值、单笔恒为 total/n_hold 全部照 7.8 与 7.8.1 的现行实现；
- 判定沿用 16.5：夏普不改善即删除；夏普与回撤同时改善才算保留；
- 仓位从 2026-01-05 空仓开始，与账户侧的 2026 回放同一个起点。

一个必须写明的口径：因子在样本外第一天的 20 日动量要用 2025 年的价格，所以
`config.START` 会前移到 2025-06（预热），**但 rank 与 px 都切到 2026-01-05 之后**
才交给 `simulate`。不切的话 2025 后半年的收益会混进"2026 年化"里。
"""

import sys

import pandas as pd

import config
import data
import evaluate
import factors
import run_phase0

START, END = "2026-01-05", "2026-11-13"
WARMUP = "2025-06-02"          # MA120 与 VOL60 都需要前置历史
MA_GRID = (40, 60, 120)        # P6 的原格，与 7.8.1 完全一致


def tier_share(exp: pd.Series) -> dict[float, float]:
    v = pd.Series(exp).dropna()
    return {float(t): float((v == t).mean()) for t in config.TIMING_TIERS}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    config.START, config.END = WARMUP, END
    ds = data.load_dataset()
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
    bench, note = run_phase0.load_benchmark(ds)

    lo = pd.Timestamp(START)
    rank = rank.loc[rank.index >= lo]
    px = ds.close.loc[ds.close.index >= lo]

    print(f"择时样本外检验（7.8）：{START} ~ {END}")
    print(f"基准：{note}")
    print(f"预热从 {WARMUP} 开始读，只把 {START} 之后的日子交给 simulate："
          f"{len(rank)} 个交易日 × {rank.shape[1]} 只，"
          f"日均可交易 {feats['eligible'].loc[rank.index].sum(axis=1).mean():.0f} 只")
    print()

    base = evaluate.simulate(rank, px)
    rows = [("无择时", base, None)]
    for ma in MA_GRID:
        exp = evaluate.timing_exposure(bench, int(ma)).reindex(rank.index).ffill()
        rows.append((f"MA{int(ma)}", evaluate.simulate(rank, px, exposure=exp),
                     tier_share(exp)))

    print("| 择时 | 年化 | 最大回撤 | 夏普 | 笔数 | 实测利用率 | 满仓/半仓/一档 | 对参照的夏普增量 | 判定 |")
    print("|---|---:|---:|---:|---:|---:|---|---:|---|")
    for name, r, share in rows:
        tiers = "—" if share is None else " / ".join(f"{v:.1%}" for v in share.values())
        d_sharpe = r["sharpe"] - base["sharpe"]
        if share is None:
            verdict = "参照"
        elif r["sharpe"] <= base["sharpe"]:
            verdict = "删除（夏普未改善，16.5）"
        elif r["max_dd"] > base["max_dd"]:
            verdict = "保留（夏普与回撤同时改善）"
        else:
            verdict = "观察（夏普升但回撤恶化）"
        print(f"| {name} | {r['annual']:.2%} | {r['max_dd']:.2%} | {r['sharpe']:.2f} | "
              f"{r['trades']} | {r['exposure_mean']:.1%} | {tiers} | "
              f"{d_sharpe:+.2f} | {verdict} |")

    print()
    print("读法：")
    print("1. 「无择时」这一行是**同一套实现**的参照，它不能拿去跟账户侧的 -1.58% 比大小。")
    print("   两者差的不是几个点，是两件不同的事：账户侧只降不补（日均仓位 69%），")
    print("   研究侧每次建仓都按 total/n_hold 补齐（97.6%）；而且账户侧那一年的隔离库里")
    print("   fundamental_pit 是 0 行，7.4.3/7.4.4 没执行。要判择时就只看本表内部的三行")
    print("   加减法——外面那个绝对水平没有可比性，对账过程见 11.x 的『两套实现对账』。")
    print("2. 只有 208 个交易日，一年的夏普差分不出统计显著。MA 之间差 0.05 以内的")
    print("   夏普差**不能**当成「哪个更好」的证据，只能当成「没有证据」。")
    print("3. 这一段只跑一次。若结果不达标，就地记下，不许换 MA、换档位表再跑一遍。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
