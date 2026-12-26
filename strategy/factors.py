# Copyright https://aquantai.hongsu.top/

"""五个因子的原始值（7.4），纯函数。

这里的函数全部是「交易日 × 股票」宽表进、宽表出：不读文件、不连库、不看配置，
数值参数由调用方传进来（`core.settings.StrategyConfig`）。理由很实际——因子定义是
整个系统唯一需要被逐值复核的东西，它一旦自己会读数据，复核就得连带复现数据环境。

**改写自 `research/factors.py`，不是照抄。** 第零阶段的验证代码留着不动（它是
"结果可复现"的指纹），这份是它进正式结构的移植版。两边唯一的差别是参数来源：
那里读 `research/config.py` 的模块常量，这里由调用方注入。数值必须一致，
`tools/check_config_drift.py` 负责核对。

方向不在这里处理。7.4.1 / 7.4.5 的实测结论是 MOM 与 LIQ 的原始值方向相反，
统一方向在 `strategy/composite.apply_sign()` 里做（百分位排名取 1-rank），
这样"改窗口"和"改方向"是两件互不干扰的事。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

__all__ = [
    "FACTOR_NAMES",
    "FACTOR_COLUMNS",
    "VOL_MIN_PERIODS_RATIO",
    "LIQ_MIN_PERIODS_RATIO",
    "LIQ_CAP_QUANTILE",
    "to_wide",
    "row_frame",
    "daily_return",
    "factor_mom",
    "factor_vol",
    "factor_liq",
    "factor_qlt",
    "factor_val",
]

# 五个候选因子。只有进合成的才会被写进 `daily_universe` 的 score，其余四个
# 照样算、照样落库——第零阶段删的是它们的**权重**，不是它们的定义（7.4.6）。
FACTOR_NAMES = ("MOM", "LIQ", "VOL", "VAL", "QLT")

# 因子名 → (原始值列, 分位列)。11.11 要求两个都存：原始值回答"当时是多少"，
# 分位回答"在截面里排第几"。只存分位就无法复算，只存原始值就无法跨因子比较。
FACTOR_COLUMNS = {
    "MOM": ("mom_raw", "mom_pct"),
    "LIQ": ("liq_raw", "liq_pct"),
    "VOL": ("vol_raw", "vol_pct"),
    "VAL": ("val_raw", "val_pct"),
    "QLT": ("qlt_raw", "qlt_pct"),
}

# 三个"定义里的常数"。它们没有进 config.yaml，因为 config.yaml 的 strategy 节
# 是**可调参数**表：写进去就等于承认它们是调参自由度，而 16.5 限制参数个数。
# 这三个数是 7.4.2 / 7.4.5 的定义本身（低波用 60 日、流动性 95 分位封顶）与
# 工程容差（窗口不满时用多少行），照抄 `research/config.py` 的取值。
VOL_MIN_PERIODS_RATIO = 0.8    # 60 日窗口至少 48 行，`research/config.py` 同值
LIQ_MIN_PERIODS_RATIO = 0.5    # 20 日窗口至少 10 行
LIQ_CAP_QUANTILE = 0.95        # 7.4.5：95 分位以上统一压到 95 分位


# ====================================================================== 形状
def to_wide(long: pd.DataFrame, column: str, *, date: str = "date",
            code: str = "code") -> pd.DataFrame:
    """长表 → 宽表（index=交易日，columns=股票代码）。

    停牌日**不补前值**：宽表里就是一个空洞。补前值等于把停牌当成"当天价格没变"，
    而价格没变和没有成交是两件事——前者可以挂单成交，后者挂单也白挂（10.3）。
    """
    if column not in long.columns:
        raise ValueError(f"行情里没有列 {column!r}；现有 {list(long.columns)}")
    wide = long.pivot(index=date, columns=code, values=column)
    wide.index = pd.DatetimeIndex(wide.index)
    wide.columns = wide.columns.astype(str)
    return wide.sort_index()


def row_frame(series: pd.Series, day) -> pd.DataFrame:
    """一列截面值 → 单行宽表。给 QLT / VAL 这种"只做横截面"的定义用。

    它们的定义里没有时间维度（rank(ROE) 与 rank(1/负债率) 的均值），
    但为了和 7.4 的宽表口径保持一致，仍然从单行宽表进来、单行宽表出去。
    """
    return pd.DataFrame(series.to_numpy().reshape(1, -1), index=[pd.Timestamp(day)],
                        columns=series.index)


def _nanmean2(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """逐元素平均，任一为 NaN 时取另一个（不把缺失当 0）。

    用 `.mean(axis=1)` 会把 NaN 传染成 NaN，用 `fillna(0)` 会把"没数据"当成
    "最差"——两者都不对：ROE 缺失不代表公司不赚钱。
    """
    cnt = a.notna().astype(np.int8) + b.notna().astype(np.int8)
    s = a.fillna(0.0) + b.fillna(0.0)
    return (s / cnt.where(cnt > 0)).where(cnt > 0)


# ====================================================================== 收益
def daily_return(close: pd.DataFrame) -> pd.DataFrame:
    """日收益率。不用 `pct_change`，避免 pandas 版本间 `fill_method` 语义差异。"""
    return close / close.shift(1) - 1.0


# ====================================================================== 因子
def factor_mom(close: pd.DataFrame, window: int = 20, skip: int = 1) -> pd.DataFrame:
    """MOM = P(t-skip) / P(t-skip-window) - 1（7.4.1）。

    跳过 1 日而不是 3 日，也不是 0 日：跳过 3 日会把想赚的那层反转效应也剥掉
    （第 2 轮实测前段 0.0439 vs 0.0405）；跳过 0 日则会把执行日那根 bar 算进信号，
    等于"用当天收盘算完再按当天收盘成交"，实盘做不到。这条理由与数字好坏无关。

    `window` / `skip` 必须传进来而不是在这里读配置：P1 单参数扫描要改的就是
    window，函数内部再读一次配置会让扫描变成"改了不生效"。
    """
    if window < 1:
        raise ValueError(f"window 至少为 1，收到 {window}")
    if skip < 0:
        raise ValueError(f"skip 不能为负，收到 {skip}（负数等于偷看未来）")
    denom = close.shift(skip + window)
    # 除数必须为正：0 或负的价格是数据错误，让它变成 inf 会污染整个截面排名。
    return close.shift(skip) / denom.where(denom > 0) - 1.0


def factor_vol(close: pd.DataFrame, window: int = 60,
               min_periods: int | None = None) -> pd.DataFrame:
    """VOL = -1 × std(日收益率, 60 日)（7.4.2）。

    取负号是为了让五个因子的原始值统一成"越大越好"，排名逻辑就不用为每个因子
    各写一份。注意方向统一（`apply_sign`）是另一件事：VOL 原始值已经是负向的，
    它的 sign 是 +1。两者混起来会算两次。
    """
    ret = daily_return(close)
    floor = max(2, int(round(window * VOL_MIN_PERIODS_RATIO)))
    return -ret.rolling(window, min_periods=min_periods or floor).std()


def factor_liq(amount: pd.DataFrame, window: int = 20,
               cap_quantile: float = LIQ_CAP_QUANTILE) -> pd.DataFrame:
    """LIQ = log(20 日均成交额)，`cap_quantile` 以上统一压到该分位（7.4.5）。

    封顶的理由：极高换手的标的多是炒作或事件驱动，未来 15 日回归概率高，
    不能因为"容易成交"就给高分。封顶之后它在反转方向下排在末尾，排名也更稳。

    分位是**逐行**算的（每个交易日一个阈值），不是整表一个阈值——成交额的
    绝对水平随年份变化，2010 年的 95 分位与 2025 年差一个量级。
    """
    floor = max(1, int(round(window * LIQ_MIN_PERIODS_RATIO)))
    amt = amount.rolling(window, min_periods=floor).mean()
    log_amt = np.log1p(amt.where(amt > 0))
    cap = log_amt.quantile(cap_quantile, axis=1)
    return log_amt.clip(upper=cap, axis=0)


def factor_qlt(roe_ttm: pd.DataFrame, debt_ratio: pd.DataFrame) -> pd.DataFrame:
    """QLT = rank(ROE_TTM) 与 rank(1/资产负债率) 的均值（7.4.3）。

    输出已经是 [0,1] 的排名均值——7.4.3 的定义本身就用 rank 写的。所以
    `daily_universe.qlt_raw` 存的也是排名，不是 ROE 原值。
    """
    roe_rank = roe_ttm.rank(axis=1, pct=True)
    lev_rank = (1.0 / debt_ratio.where(debt_ratio > 0)).rank(axis=1, pct=True)
    return _nanmean2(roe_rank, lev_rank)


def factor_val(
    eps_ttm: pd.DataFrame,
    bps: pd.DataFrame,
    close_raw: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """VAL = rank(EP) 与 rank(BP) 的均值（7.4.4）。返回 `(val, ep)`。

    价格用**原始价** `close_raw`，不用后复权价：EP 与 BP 是"按今天的市价折算"，
    后复权价的历史行是折算过的，拿它算 PE 会在每个除权日跳一下。

    额外返回 ep，因为 7.4.4 要求"PE ≤ 0 取最差档"，而判据是 EP ≤ 0；
    这事发生在排名之后（`composite.apply_sign` 之后），所以 ep 必须带出去。
    """
    px = close_raw.where(close_raw > 0)
    ep = eps_ttm / px
    bp = bps / px
    return _nanmean2(ep.rank(axis=1, pct=True), bp.rank(axis=1, pct=True)), ep
