# Copyright https://aquantai.hongsu.top/

"""因子计算与截面合成（7.4 / 7.5）。

全部函数输入输出都是「交易日 × 股票」宽表，纯数值、无状态、无 IO。
复权口径统一：价格用后复权 close，涨跌停与手数用未复权 close_raw。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

import config
from data import Dataset, asof_column


# ====================================================================== 收益与前瞻
def daily_return(close: pd.DataFrame) -> pd.DataFrame:
    """日收益率。不用 pct_change，避免 pandas 版本间 fill_method 语义差异。"""
    return close / close.shift(1) - 1.0


def forward_return(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """未来 horizon 个交易日的收益率，用于 IC 与分位数组合。"""
    return close.shift(-horizon) / close - 1.0


def _nanmean2(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """两个宽表逐元素平均，任一为 NaN 时取另一个（不把缺失当 0）。"""
    cnt = a.notna().astype(np.int8) + b.notna().astype(np.int8)
    s = a.fillna(0.0) + b.fillna(0.0)
    return (s / cnt.where(cnt > 0)).where(cnt > 0)


# ====================================================================== 因子
def factor_mom(close: pd.DataFrame, window: int | None = None, skip: int | None = None) -> pd.DataFrame:
    """MOM = P(t-skip) / P(t-skip-window) - 1，默认跳过最近 3 个交易日（7.4.1）。

    跳过 3 日是为了剥离 A 股 1~5 日短期反转，否则两个方向相反的效应互相抵消。
    window 可传参是为了 P1 单参数扫描（16.5），默认值不接受"试出来的结果"。
    """
    window = window or config.MOM_WINDOW
    skip = config.MOM_SKIP if skip is None else skip
    return close.shift(skip) / close.shift(skip + window) - 1.0


def factor_vol(close: pd.DataFrame) -> pd.DataFrame:
    """VOL = -std(日收益, 60)，负向因子取相反数，使「越大越好」统一（7.4.2）。"""
    ret = daily_return(close)
    min_p = int(config.VOL_WINDOW * config.VOL_MIN_PERIODS_RATIO)
    return -ret.rolling(config.VOL_WINDOW, min_periods=min_p).std()


def factor_qlt(roe_ttm: pd.DataFrame, debt_ratio: pd.DataFrame) -> pd.DataFrame:
    """QLT = rank(ROE_TTM) 与 rank(1/资产负债率) 的均值（7.4.3）。"""
    roe_rank = roe_ttm.rank(axis=1, pct=True)
    lev_rank = (1.0 / debt_ratio.where(debt_ratio > 0)).rank(axis=1, pct=True)
    return _nanmean2(roe_rank, lev_rank)


def factor_val(
    eps_ttm: pd.DataFrame,
    bps: pd.DataFrame,
    close_raw: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """VAL = rank(EP) 与 rank(BP) 的均值（7.4.4）。

    EP = EPS_TTM / 价格，BP = BPS / 价格。
    额外返回 ep，用于对 PE<=0 的标的应用「取最差档」。
    """
    px = close_raw.where(close_raw > 0)
    ep = eps_ttm / px
    bp = bps / px
    val = _nanmean2(ep.rank(axis=1, pct=True), bp.rank(axis=1, pct=True))
    return val, ep


def factor_liq(amount: pd.DataFrame) -> pd.DataFrame:
    """LIQ = log(20 日均成交额)，95 分位以上统一压到 95 分位（7.4.5）。"""
    amt20 = amount.rolling(config.LIQ_WINDOW, min_periods=config.LIQ_WINDOW // 2).mean()
    log_amt = np.log1p(amt20)
    cap = log_amt.quantile(config.LIQ_CAP_QUANTILE, axis=1)
    return log_amt.clip(upper=cap, axis=0)


# ====================================================================== 截面排名与合成
def cross_section_rank(panel: pd.DataFrame) -> pd.DataFrame:
    """横截面百分位排名 → [0,1] → winsorize（7.5.2 第 1、2 步）。

    用排名而不是 z-score：A 股截面尾部极重，z-score 会被极端值主导。
    """
    r = panel.rank(axis=1, pct=True)
    return r.clip(config.WINSOR[0], config.WINSOR[1])


def apply_sign(ranks: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """按 config.FACTOR_SIGN 统一方向：标了 -1 的因子取 1-rank（百分位排名取反）。

    为什么在排名之后取反，而不是取反原始值再排名：WINSOR 区间（0.02~0.98）对称，
    两种写法结果完全一致，但改排名不碰原始面板，P1 扫描里"动量窗口"和"因子方向"
    就是互不干扰的两件事。
    """
    return {name: (1.0 - r if config.FACTOR_SIGN.get(name, 1) < 0 else r)
            for name, r in ranks.items()}


def combine_ranks(
    ranks: dict[str, pd.DataFrame],
    weights: dict[str, float] | None = None,
    missing: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """按权重加权求和。缺失值按 7.5.3 处理：单因子缺失取 0.5，两个及以上当日剔除。"""
    weights = weights or config.FACTOR_WEIGHTS
    total = float(sum(weights.values()))
    score = None
    for name, w in weights.items():
        part = ranks[name].fillna(config.NEUTRAL_RANK) * (w / total)
        score = part if score is None else score + part
    if missing is not None:
        score = score.where(missing < config.MAX_MISSING_FACTORS + 1)
    return score


# ====================================================================== 一次算全
def eligible_from(
    ds: Dataset,
    prep: dict,
    score: pd.DataFrame,
    base: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """7.2 的股票池 × 7.4.3 / 7.4.4 的硬性剔除（负债率、净资产、缺因子）。

    base 用来替换"7.2 的过滤结果"。这条出口是为 20.3.5 开的：规模升级要换的只是
    `data.build_eligible` 里由本金与持仓数决定的价格盲区，后面三条硬性剔除一格
    不动。抽成函数而不是让探针自己抄三行，是因为抄出来的版本迟早和这里漂开——
    那时看到的"规模升级没效果"可能是抄错了，而不是规模没用。
    """
    base = ds.eligible if base is None else base
    keep = base & ~(prep["debt"] > 0.70) & ~(prep["bps"] <= 0.0)
    return keep & score.notna()


def prepare(ds: Dataset) -> dict:
    """把 as-of 财务面板一次算好。

    单独拆出来的原因：P1（动量窗口）与 P5（行业中性化）的扫描只改排名与合成，
    不改财务对齐。若每个候选值都重跑 asof_column，纯属浪费——而参数扫描本来
    就容易让人想多试几组，先把单次成本降下来。
    """
    return {
        "roe": asof_column(ds.fundamentals, ds.dates, ds.codes, "roe_ttm"),
        "debt": asof_column(ds.fundamentals, ds.dates, ds.codes, "debt_ratio"),
        "eps": asof_column(ds.fundamentals, ds.dates, ds.codes, "eps_ttm"),
        "bps": asof_column(ds.fundamentals, ds.dates, ds.codes, "bps"),
    }


def neutralize(rank: pd.DataFrame, industry: pd.Series) -> pd.DataFrame:
    """行业内中性化（P5）：减去同行业均值后再统一截面排名。

    只对排名面板操作，原始因子不上报——上报一个被处理过的"原始值"会让人
    误以为它可复用。
    """
    out = rank.astype("float64").copy()
    ind = industry.reindex(rank.columns).fillna("未知")
    for _, cols in ind.groupby(ind).groups.items():
        block = out.loc[:, list(cols)]
        out.loc[:, list(cols)] = block.sub(block.mean(axis=1), axis=0)
    return out.rank(axis=1, pct=True).clip(config.WINSOR[0], config.WINSOR[1])


def build_all(
    ds: Dataset,
    prep: dict | None = None,
    mom_window: int | None = None,
    weights: dict[str, float] | None = None,
    industry_neutral: bool = False,
) -> dict:
    """把因子、排名、前瞻收益、股票池一次算齐。

    内存提示：3900 交易日 × 4000 股票的 float64 宽表约 125MB，
    这里同时驻留十余张，峰值 1.5GB 量级，属于一次性脚本可接受的成本。
    """
    prep = prep or prepare(ds)
    close = ds.close
    close_raw = ds.close_raw
    roe, debt, eps, bps = prep["roe"], prep["debt"], prep["eps"], prep["bps"]  # noqa: F841
    # roe 目前没有消费者（QLT 已移出合成，见下）；prepare() 仍然算它，是为了让
    # "把 QLT 加回来"只需要改 dict 一行，不必再牵动财务对齐的入参。

    val_raw, ep = factor_val(eps, bps, close_raw)

    # 只算进合成的因子。第 1 轮移出 QLT、第 2 轮移出 VOL 与 VAL（理由与数据写在
    # config.FACTOR_WEIGHTS 上面），但三个函数都还在——把名字加回权重表就重新参与，
    # 不需要动这里。反过来，算了却不进合成同样是坑：面板多一列"看起来被用上了"的
    # 因子，报告里的因子表就会和综合分对不上。
    use = weights or config.FACTOR_WEIGHTS
    raw = {
        "MOM": factor_mom(close, window=mom_window),
        "LIQ": factor_liq(ds.amount),
    }
    if "VOL" in use:
        raw["VOL"] = factor_vol(close)
    if "VAL" in use:
        raw["VAL"] = val_raw

    ranks = {
        name: (neutralize(cross_section_rank(panel), ds.industry) if industry_neutral
               else cross_section_rank(panel))
        for name, panel in raw.items()
    }

    # 方向统一（config.FACTOR_SIGN）：百分位排名取 1-rank，等价于对取反后的因子重新
    # 排名——WINSOR 区间对称，两种写法结果一致，但这一步不碰原始值，参数扫描里
    # "改窗口"和"改方向"就是两件互不干扰的事。
    ranks = apply_sign(ranks)

    missing = sum(r.isna().astype(np.int16) for r in ranks.values())

    # PE<=0 的标的价值因子取最差档（7.4.4），它只影响 VAL 这一项；VAL 不在合成里时跳过
    if "VAL" in ranks:
        worst_pe = ep.le(0) & ep.notna()
        ranks["VAL"] = ranks["VAL"].mask(worst_pe, 0.0)

    score = combine_ranks(ranks, weights=weights, missing=missing)

    # 股票池 = 7.2 的过滤 + 7.4.3 / 7.4.4 的硬性剔除
    base = ds.eligible.copy()
    drop_debt = base & (debt > 0.70)     # 资产负债率 > 70% 剔除
    drop_bps = base & ~(debt > 0.70) & (bps <= 0)   # 净资产为负剔除（退市风险）
    drop_score = base & ~(debt > 0.70) & ~(bps <= 0) & score.isna()
    eligible = eligible_from(ds, prep, score, base=base)

    # 逐级还剩多少——用"日均只数"，因为总量被年限放大后没有直觉。
    # 没有这张漏斗，"平均每日可交易 7 只"就是一个无法解释的数字：
    # 它既可能是 7.2 的过滤太紧，也可能是财务数据没抓全。两者的处置完全相反。
    n_days = max(len(ds.dates), 1)
    funnel = {
        "7.2 过滤": float(base.to_numpy().sum()) / n_days,
        "负债率>70%": float(drop_debt.to_numpy().sum()) / n_days,
        "净资产≤0": float(drop_bps.to_numpy().sum()) / n_days,
        "缺因子": float(drop_score.to_numpy().sum()) / n_days,
        "最终": float(eligible.to_numpy().sum()) / n_days,
    }

    horizons = sorted({1, 5, 15, 20, 60, *config.HALF_LIFE_HORIZONS})
    fwd = {h: forward_return(close, h) for h in horizons}

    return {
        "raw": raw,
        "rank": ranks,
        "score": score,
        "missing": missing,
        "eligible": eligible,
        "funnel": funnel,
        "fwd": fwd,
        "ep": ep,
    }
