# Copyright https://aquantai.hongsu.top/

"""第四阶段：滚动 walk-forward（16.3「样本外与滚动验证」）。

规格原文三条：**训练 3 年 → 验证 1 年 → 前移 1 年**；**每个样本外分段都要单独报**；
**报告必须给出参数在 16 年中的稳定性（年度最优值序列）**。这个脚本就做这三件事，
而且只做这三件事——它不选参数、不改权重表、不把结果写回配置。

## 为什么"训练"只能是因子权重

系统里能被"训练"的东西只有两样：因子方向和因子权重。方向按 7.4.1 的协议是
**前段定、后段验**，定完就写死在 `research/config.py`，不属于逐窗可变的量；
能每窗重算的只剩权重。所以这里训练的是权重，规则只有一条、不留自由度：

    权重 ∝ max(训练窗 RankIC, 0)，两个因子都 ≤ 0 时退回等权

这条规则自带一个方向检验：某个因子在训练窗里 IC 转负，它的权重就是 0，等于
被暂时踢出合成。**不允许**用"试几组权重看哪组好"来代替它——那就是 20.4 明令
禁止的同区间反复优化，做出来的分段结果就不再是样本外的。

## 三个口径必须写清楚，否则"walk-forward 通过"和"walk-forward 没用"可以互相冒充

1. **每段独立起跑。** 检验年从空仓开始、第 20 个交易日建仓，不继承上一年的持仓。
   规格要的是"这一段样本外能不能赚钱"，不是"把 13 段连起来能不能赚钱"——连起来
   就把样本外变成了另一条回测曲线，而它头一年仍然要用到 2010～2012 的数据。
2. **股票池不随窗口变。** `eligible` 由 7.2 的过滤与 7.4.3/7.4.4 的硬性剔除决定，
   全是"当天可知道的截面信息"，没有一个是训练出来的。让它跟着窗口变，等于把
   训练窗的生存偏差引进检验年。
3. **对照组是"固定权重"。** 同一段行情、同一套撮合，只把权重换成 `config.py` 里
   写死的那一组。walk-forward 的价值不在于它赚多少，而在于**它和固定权重的差**
   能不能被"多看了三年数据"解释掉；如果样本外反而常年更差，那说明重算是噪声。

用法：
    python tools/walk_forward.py --out reports/walk_forward.md
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT, ROOT / "research"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import config                                                  # noqa: E402
import data                                                    # noqa: E402
import evaluate                                                # noqa: E402
import factors                                                 # noqa: E402

TRAIN_YEARS = 3
FIRST_TEST_YEAR = 2013          # 2010～2012 是训练窗，没有更早的数据可以训练它
LAST_TEST_YEAR = 2025


def pct(value: float | None, nd: int = 2) -> str:
    if value is None or not float(value) == float(value):       # NaN
        return "—"
    return f"{float(value) * 100:+.{nd}f}%"


def _share(weights: dict[str, float]) -> dict[str, float]:
    """把权重折成占比再打印。`combine_ranks` 除以权重和，所以**只有占比有意义**；
    直接印原始 IC 会得到 0.07:0.08 这种"看起来像没定权重"的列。"""
    total = float(sum(weights.values())) or 1.0
    return {name: value / total for name, value in weights.items()}


def _mask(index: pd.DatetimeIndex, start: int, end: int) -> pd.Series:
    years = index.year
    return (years >= start) & (years <= end)


def training_weights(ranks: dict[str, pd.DataFrame], fwd: pd.DataFrame,
                     eligible: pd.DataFrame, start: int, end: int) -> tuple[dict, dict]:
    """训练窗里每个因子的 RankIC，以及由它派生的权重。

    IC 用 `evaluate.ic_series` 的横截面 spearman：它按**当天截面**算相关性再取均值，
    正是 16.6 的口径。这里不引入任何"最优窗口"之类的搜索。
    """
    mask = _mask(ranks["MOM"].index, start, end)
    ics: dict[str, float] = {}
    for name, panel in ranks.items():
        series = evaluate.ic_series(panel.where(eligible)[mask], fwd[mask], method="spearman")
        ics[name] = float(series.mean())
    positive = {name: max(0.0, value) for name, value in ics.items()}
    total = sum(positive.values())
    if total <= 0:
        # 训练窗里两个因子都失效。退回等权不是"选了个更好的"，是不许在这里做选择：
        # 一个都挑不出来时，硬挑一个就是把噪声当信号。
        weights = {name: 1.0 for name in ics}
    else:
        weights = positive
    return ics, weights


def _slice(frame: pd.DataFrame, year: int) -> pd.DataFrame:
    return frame[frame.index.year == year]


def run_window(feats: dict, weights: dict, year: int) -> dict:
    """在检验年上用给定权重跑一段，返回这一段的指标。"""
    score = factors.combine_ranks(feats["rank"], weights=weights, missing=feats["missing"])
    rank = evaluate.rank_matrix(score, feats["eligible"])
    px = _slice(feats["_close"], year)
    result = evaluate.simulate(
        _slice(rank, year), px,
        limit_down=_slice(feats["_limit_down"], year),
        limit_up=_slice(feats["_limit_up"], year),
    )
    return {"annual": result["annual"], "total": result["total"], "trades": result["trades"],
            "cost": result["annual_cost"], "max_dd": result["max_dd"],
            "equity": result["equity"]}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:                                   # noqa: BLE001 - 老终端
            pass

    parser = argparse.ArgumentParser(description="滚动 walk-forward：训练 3 年 → 验证 1 年")
    parser.add_argument("--out", default=None, help="结果另存一份 Markdown（UTF-8）")
    parser.add_argument("--synthetic", action="store_true", help="用合成数据自检流水线")
    args = parser.parse_args(argv)

    lines: list[str] = []

    def emit(text: str = "") -> None:
        lines.append(text)
        print(text, flush=True)

    started = time.monotonic()
    emit(f"载入数据（{'合成' if args.synthetic else '缓存'}）…")
    ds = data.load_dataset(synthetic=args.synthetic)
    emit(f"  {len(ds.dates)} 个交易日 × {len(ds.codes)} 只股票，来源 {ds.source}")

    emit("计算因子与综合得分（一次算全，逐窗只重算权重）…")
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    # 逐窗要用的三样东西挂在 feats 上，避免每个窗口重算下标
    feats["_close"] = ds.close
    feats["_limit_down"] = data.limit_down_flags(ds.close_raw, ds.prev_close_raw)
    feats["_limit_up"] = data.limit_up_flags(ds.close_raw, ds.prev_close_raw)
    emit(f"  用时 {time.monotonic() - started:.0f} 秒")

    horizon = config.REBALANCE_DAYS if config.REBALANCE_DAYS in feats["fwd"] \
        else config.HOLDING_DAYS
    fwd = feats["fwd"][horizon]
    emit(f"  IC 的前瞻期取 {horizon} 个交易日（等于调仓周期；规格 16.6 的门槛用"
         f" {config.HOLDING_DAYS} 日，那是判因子、不是定权重）")
    emit()

    rows: list[dict] = []
    for year in range(FIRST_TEST_YEAR, LAST_TEST_YEAR + 1):
        train = (year - TRAIN_YEARS, year - 1)
        ics, weights = training_weights(feats["rank"], fwd, feats["eligible"], *train)
        wf = run_window(feats, weights, year)
        fixed = run_window(feats, dict(config.FACTOR_WEIGHTS), year)
        rows.append({"year": year, "train": train, "ics": ics, "weights": weights,
                     "wf": wf, "fixed": fixed})
        share = _share(weights)
        emit(f"  {year}（训练 {train[0]}～{train[1]}）："
             f"MOM IC {ics['MOM']:+.3f} / LIQ IC {ics['LIQ']:+.3f} → "
             f"权重 {share['MOM'] * 100:.0f}%:{share['LIQ'] * 100:.0f}%   "
             f"样本外 {pct(wf['total'])}（固定权重 {pct(fixed['total'])}）")

    emit()
    emit(f"## 一、逐段样本外结果（训练 {TRAIN_YEARS} 年 → 验证 1 年，逐段独立起跑）")
    emit()
    emit("| 检验年 | 训练窗 | MOM RankIC | LIQ RankIC | 权重 MOM:LIQ | 样本外收益 | "
         "最大回撤 | 笔数 | 年化成本 | 固定权重同期 | 差 |")
    emit("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in rows:
        ic, w, wf, fixed = row["ics"], _share(row["weights"]), row["wf"], row["fixed"]
        emit(f"| {row['year']} | {row['train'][0]}～{row['train'][1]} | "
             f"{ic['MOM']:+.3f} | {ic['LIQ']:+.3f} | "
             f"{w['MOM'] * 100:.0f}%:{w['LIQ'] * 100:.0f}% | {pct(wf['total'])} | "
             f"{pct(wf['max_dd'])} | "
             f"{wf['trades']} | {pct(wf['cost'])} | {pct(fixed['total'])} | "
             f"{pct(wf['total'] - fixed['total'])} |")
    emit()

    def summary(label: str, key: str) -> None:
        values = [row[key]["total"] for row in rows]
        ordered = sorted(values)
        win = sum(1 for value in values if value > 0)
        emit(f"- {label}：{len(values)} 段里 **{win} 段为正**，平均 {pct(sum(values) / len(values))}、"
             f"中位 {pct(ordered[len(ordered) // 2])}、最差 {pct(ordered[0])}、"
             f"最好 {pct(ordered[-1])}")

    emit("**汇总**（只用来定位，不用来代替上面那张表——16.3 明确禁止只报平均）：")
    emit()
    summary("walk-forward（样本外）", "wf")
    summary("固定权重（对照）", "fixed")
    beats = sum(1 for row in rows if row["wf"]["total"] > row["fixed"]["total"])
    emit(f"- 样本外跑赢固定权重的有 {beats}/{len(rows)} 段。")
    emit()

    emit("## 二、参数在 16 年中的稳定性（16.3 要求逐年给序列）")
    emit()
    emit("| 检验年 | 训练窗 MOM RankIC | 训练窗 LIQ RankIC | MOM 权重 | LIQ 权重 |")
    emit("|---:|---:|---:|---:|---:|")
    for row in rows:
        share = _share(row["weights"])
        emit(f"| {row['year']} | {row['ics']['MOM']:+.3f} | {row['ics']['LIQ']:+.3f} | "
             f"{share['MOM'] * 100:.0f}% | {share['LIQ'] * 100:.0f}% |")
    emit()
    emit("**怎么读这张表。** 权重序列抖动不代表「在拟合噪声」——它本来就是逐窗重算的，"
         "**不动**才说明训练窗没起作用。要看的是两件事：")
    emit()
    emit("1. RankIC 的符号有没有翻过。翻了说明这个因子在那三年里不起作用，"
         "权重自动归零是规则在做它该做的事，不是灾难。")
    emit("2. 权重长期贴着一端（比如长期 30:15 里只用到 MOM）。那说明另一个因子的"
         "IC 长期接近 0，它在这个合成里只是陪跑——这是一条可以拿去做设计决策的"
         "结论，而不是 walk-forward 的失败。")
    emit()
    emit("## 三、这张表**不能**证明什么")
    emit()
    emit("1. **不能证明策略样本外有效。** 因子方向、股票池规则、持仓数、调仓周期"
         "都是 2010～2025 全样本上定的，这里只把权重留成样本外。要连方向也样本外，"
         "训练窗至少要从 2010 起、检验年从 2014 起，那样只剩 12 段。")
    emit("2. **不能替代框架版回放。** 这里用的是向量化的 `evaluate.simulate()`"
         "（第零阶段那套：收盘价成交、分数股、0.30% 来回成本），不是 `trading/` 的"
         "撮合链。它比框架版乐观，两边差多少见 `tools/align_phase0.py`。")
    emit("3. **不能当成「多试几次挑最好」的工具。** 每改一次规则再跑一遍，那张表就"
         "不再是样本外——20.4 管的就是这件事。")

    text = "\n".join(lines) + "\n"
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"\n已写入 {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
