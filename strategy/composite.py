# Copyright https://aquantai.hongsu.top/

"""横截面排名与加权合成（7.5）。

一条横截面的流水线，五步，顺序不能换：

    原始值 → 百分位排名 → winsorize → 方向统一 → 加权求和 → 名次

为什么用排名而不是 z-score：A 股截面尾部极重，PE 可能 500 倍也可能 -30 倍，
z-score 会被极端值主导（一只 500 倍 PE 足以把整个价值因子的截面均值拉偏）。
排名把任意分布压成均匀分布，天然去量纲、天然抗极值。代价是丢掉"差距有多大"——
对 10～20 日持有期的选股，只要排在前面的确实更好，好多少不影响组合（7.5.1）。

这里的函数都按**单日截面**（`pd.Series`，index=股票代码）设计，不是宽表。
理由：`daily_universe` 是按日落的，逐日调用需要一个"只算这一天"的入口；
宽表版本会让每一天都去碰整块面板，参数扫描时成本翻倍。
"""

from __future__ import annotations

from typing import Mapping

import pandas as pd

__all__ = [
    "DIAGNOSTIC_SIGNS",
    "cross_section_rank",
    "apply_sign",
    "missing_count",
    "combine_ranks",
    "neutralize",
    "rank_order",
]

# 不进合成、但 11.11 要求落库的三个因子的方向。它们不能写进 `config.yaml` 的
# `factor_sign`——`core.settings` 会拒绝"有方向但不进合成"的条目（那是防
# "改了权重忘了改方向"的保护）。所以它们在这里，只作用于 `*_pct` 列，永不进 score。
#
# 取值依据 7.4.2 / 7.4.4 / 7.4.3：VOL 的定义已经取了负号（波动越低值越大），
# VAL 与 QLT 都是"越大越好"，所以三个都是 +1。
DIAGNOSTIC_SIGNS: Mapping[str, int] = {"VOL": 1, "VAL": 1, "QLT": 1}


def cross_section_rank(values: pd.Series, winsor: tuple[float, float] = (0.02, 0.98)) -> pd.Series:
    """7.5.2 第 1、2 步：百分位排名 → [0,1] → winsorize。

    winsorize 到 [0.02, 0.98] 而不是 [0, 1]：排名法里第 1 名与第 2 名可能只差
    0.0003，但第 1 名与最后一名差 1.0。两端各压掉 2% 是为了让"极值"不再享有
    额外的权重——它已经是第一名了，不需要再被当成"第一名中的第一名"。
    """
    low, high = float(winsor[0]), float(winsor[1])
    if not 0.0 <= low < high <= 1.0:
        raise ValueError(f"winsor 必须是 (低, 高) 且 0 ≤ 低 < 高 ≤ 1，收到 {winsor!r}")
    # 全 NaN 的截面 `rank` 返回全 NaN，`clip` 不会把它变成 0——这点必须保持，
    # 否则"没数据"会被算成"中性"。
    return values.rank(pct=True).clip(low, high)


def apply_sign(ranks: Mapping[str, pd.Series],
               signs: Mapping[str, int]) -> dict[str, pd.Series]:
    """7.5.2 第 3 步之前的方向统一：sign = -1 的因子取 1-rank。

    为什么在排名之后取反，而不是取反原始值再排名：winsorize 区间（0.02~0.98）
    对称，两种写法结果完全一致，但改排名不碰原始值——"动量窗口"和"因子方向"
    在参数扫描里就是两件互不干扰的事（7.4.1 的实测就是这么逐值比的）。
    """
    out: dict[str, pd.Series] = {}
    for name, rank in ranks.items():
        sign = int(signs.get(name, 1))
        if sign not in (-1, 1):
            raise ValueError(f"因子 {name} 的方向只能是 +1/-1，收到 {sign}")
        out[name] = (1.0 - rank) if sign < 0 else rank
    return out


def missing_count(ranks: Mapping[str, pd.Series]) -> pd.Series:
    """每个股票缺了几个因子。7.5.3 的判定依据。

    注意是"缺"不是"为 0"：分价为 0 是"排在最后一名"，是真实结论；
    缺失是"不知道"。两者混起来，缺数据的股票会冒充最差的一档。
    """
    total: pd.Series | None = None
    for rank in ranks.values():
        bad = rank.isna().astype("int16")
        total = bad if total is None else total + bad
    if total is None:
        raise ValueError("ranks 不能为空")
    return total


def combine_ranks(
    ranks: Mapping[str, pd.Series],
    weights: Mapping[str, float],
    *,
    neutral_rank: float = 0.5,
    max_missing: int | None = None,
) -> pd.Series:
    """7.5.2 第 4 步：按权重加权求和 → 综合得分 ∈ [0, 1]。

    缺失按 7.5.3 处理：单因子缺失取 `neutral_rank`（中性分位），
    缺 `max_missing` 个以上该股当日剔除（值为 NaN，不参与排名）。

    **不做权重重归一化**：两只股票一只全有、一只缺一个因子，若按"已有因子的权重
    重新归一"，缺因子的那只反而可能因为剩下那个因子排名高而得满分。取中性分位
    才是"不知道就当中等"，而不是"不知道就奖励"。
    """
    if not weights:
        raise ValueError("weights 不能为空")
    total = float(sum(weights.values()))
    if total <= 0:
        raise ValueError(f"weights 之和必须为正，收到 {weights!r}")

    score: pd.Series | None = None
    for name, weight in weights.items():
        if name not in ranks:
            raise KeyError(f"合成的权重里有 {name}，但 ranks 里没有这个因子")
        part = ranks[name].fillna(neutral_rank) * (float(weight) / total)
        score = part if score is None else score + part
    assert score is not None

    if max_missing is not None:
        missing = missing_count({name: ranks[name] for name in weights})
        score = score.where(missing <= max_missing)
    return score


def neutralize(values: pd.Series, industry: pd.Series,
               winsor: tuple[float, float] = (0.02, 0.98)) -> pd.Series:
    """行业内中性化（7.5.2 第 3 步，**默认关闭**）。

    不做严格中性化的理由写在 7.5.2：A 股行业动量效应很强，全部中性化等于放弃
    一部分收益；折中方案是在 8.3.2 施加行业集中度上限（6 只最多 2 只同行业）。
    这个开关必须在回测里开/关各跑一遍，结果记进 16.5 的参数表——所以它在这里
    存在，但默认不被调用。

    缺失行业的股票不并进"未知"一起比，而是保持 NaN：把一堆互不相关的股票
    归成"未知行业"再内部排名，等于凭空造了一个行业。
    """
    frame = values.astype("float64").to_frame("v")
    frame["industry"] = industry.reindex(values.index)
    known = frame["industry"].notna()
    out = values.copy().astype("float64")
    grouped = frame[known].groupby("industry")["v"]
    # 行业内减去均值：组内只有一只时减完必是 0，排名无意义 → 保留 NaN。
    if len(grouped) > 0:
        demeaned = frame.loc[known, "v"] - grouped.transform("mean")
        counts = grouped.transform("size")
        demeaned = demeaned.where(counts > 1)
        out.loc[demeaned.index] = demeaned
    return cross_section_rank(out, winsor)


def rank_order(score: pd.Series) -> pd.Series:
    """7.5.2 第 5 步：综合得分降序 → 全市场名次，从 1 开始。

    缺失得分的股票没有名次（NaN），不是排在最后一名——"无法评分"和"评分最低"
    在复盘时是完全不同的两件事。

    并列取 `first`：同一得分按出现顺序分配名次，保证名次唯一且可复现。
    用 `min`/`dense` 会让"第 40 名"这种按名次取数的规则出现一只都取不到或多取的情况。
    """
    order = score.rank(ascending=False, method="first", na_option="keep")
    return order.astype("Float64")


def top_n(score: pd.Series, n: int) -> pd.Index:
    """得分最高的 n 只（按名次规则，缺失不入选）。给"Top 40 候选名单"用。"""
    if n <= 0:
        return pd.Index([], dtype=object)
    return rank_order(score).nsmallest(n).index
