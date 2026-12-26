# Copyright https://aquantai.hongsu.top/

"""按日生成股票池（11.9）。

这一层只做**事实与硬条件**：上市/退市区间、停牌、价格带、20 日均额、上市天数、
60 日跌停次数、行业归属。它不排序、不打分、不决定买谁——那是 7.5 与 7.6 的事。

7.2 里"60 日跌停次数 ≤ 2"这条原先被留到撮合层，理由是"判定涨跌停要按原始价对前收盘，
放两处会分叉"。**那个理由站不住**：撮合层要回答的是"今天这笔能不能成交"（单日、窄容差
0.0015），筛选要回答的是"过去 60 天里跌停过几次"（滚动计数、宽容差 0.005），
两个问题本来就不该共用一份实现。留白的结果是这条规则**从来没执行过**：`config.yaml`
里 `max_limitdown_60d: 2` 读进了 `Settings`，`ScreenRules` 却没映射，2026 年整年回放里
research 剔掉的 4 只票照样被买了进来（见附录第九节）。

`debt_ratio_max`（资产负债率 > 70% 剔除）仍然在因子引擎里做，因为按 as-of 取财务的
第一处调用必须是 11.13 的对齐逻辑，这里没有财报。

`is_st` 恒为 0：源端没有历史 ST 标记。用**现在的名字**去回填十年前的 ST 标记，
比留空更糟——那是把今天的信息塞进历史，而且错得看不出来。

**留空只约束历史池子，不约束今天的买入（2026-12-06 补记）。** "ST 一律不买"这条
规则改在买入链路上实时拦：`is_st_name()` 判当日简称，`trading.engine._plan_buys`
在排名循环里跳过并记一条 `ST禁买` 拒绝（7.2.7）。那边用的是**当日快照**，不需要
历史标记，所以两件事可以并存：历史仍然是"不知道"，今天是"明确禁买"。

**但"没有 ST 标记"不等于"判不出 ST 的涨跌幅"（2026-11-14 补记）。** 原先这里写着
"主板 ST 的 5% 跌停会被当成 10% 处理，于是漏计，方向是漏排除"，把它当成一条只能
记录、不能修的缺陷。那个判断是错的：交易所的限价是 `round(前收 × (1 ± r), 2)`，
**价格自己会说出它在哪个带上**——收盘停在 5% 的限价上就是 5% 带，停在 10% 上就是
10% 带，不需要知道它叫什么名字。代码前缀只能把候选收窄到"板块允许的那几档"。

代价是实测出来的：口径修好之后 2026 年回放第一次真的买进了排名第 4 的 `000638`，
它买入前 60 个交易日里有 **12 次** 5% 跌停，而按 10% 的前缀判据只有 **0 次**，
`max_limitdown_60d = 2` 一次都没拦住；随后连续 25 根 −5% 跌停卖不掉，单只亏掉
本金的 9.53%，另一只 `600355`（5 次跌停、同样 0 次被计）亏 7.62%——两只合计
−17.15pp，那一年其余十几只合计 +14.9%。这是"漏排除"最终要付的账。

为什么输入是整张行情表而不是逐日 `portal.bars()`：1,294 万行的表，逐日筛 3,886 次
是几十分钟；一次读完再按 `(code, date)` 做因果滚动，是几秒。代价是内存里要放
一个窗口的行情，所以 `build_universe_history()` 按块调用。
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Callable, Iterable, Sequence

import numpy as np
import pandas as pd

from core.data_portal import AsOfUnavailable, DataPortal
from database.repository import Repository

__all__ = ["ScreenRules", "compute_universe_history", "build_universe_history",
           "limit_ratio_of", "limit_ratio_candidates", "is_st_name", "ST_MARKS", "COLUMNS"]

COLUMNS = ("trade_date", "code", "is_listed", "is_st", "is_suspended",
           "sw1", "sw2", "in_universe")

# `prices.amount` 是元，7.2 的 20 日均额阈值是万元。这个 10,000 倍的换算必须显式，
# 藏在两个模块各写一遍最容易只改一处（research/data.py 也有一份）。
AMOUNT_TO_WAN = 1e-4

# 跌停判定的容差，单位是**最小变动单位**（0.5 = 半个 tick）。
#
# 7.2 原先用"前收的 0.5%"做容差，那是比例判据的必然产物：用比例写不等式
# （`ret <= -(ratio - 0.005)`），容差也只好是比例。改成价格判据之后容差也换成价格：
# 限价本身按 0.01 元取整，多给半个 tick 只为吸收浮点。同一句话在高低价股上不再是
# 两件事——0.5% 的容差在 3 元股上是 1.5 分（一个半 tick），在 60 元股上是 3 毛（30 tick）。
LIMITDOWN_TOL_TICK = 0.5
TICK = 0.01

# 2020-08-24：创业板注册制首批上市，涨跌幅由 10% 变 20%，ST 一并适用 20%。
# 与 `trading/rules.py::CHINEXT_REFORM`、`research/data.py::CHINEXT_REFORM` 是同一天。
CHINEXT_REFORM = pd.Timestamp("2020-08-24")


def _limit_tick(prev, ratio: float, *, up: bool):
    """限价 = 前收 × (1 ± r)，按 0.01 元**四舍五入**，在**整数分**上算。

    与 `trading/rules.py::_limit_price` 同一口径，三处（建池、筛股、撮合）必须一致。
    先做 float 乘再补 +0.5 是错的：14.95 × 1.1 在 double 里是 16.444999999999999，
    四舍五入得 16.44，交易所给 16.45。这一分钱在 60 日跌停筛子里直接决定
    "这天算不算跌停"，而筛子的容差只有半个 tick（`LIMITDOWN_TOL_TICK`）。
    """
    values = np.asarray(prev, dtype=float)
    valid = np.isfinite(values) & (values > 0)
    cents = np.where(valid, np.rint(np.nan_to_num(values, nan=0.0) * 100), 0).astype(np.int64)
    frac = Fraction(float(ratio)).limit_denominator(1000)
    factor = frac.denominator + (frac.numerator if up else -frac.numerator)
    steps = (2 * cents * factor + frac.denominator) // (2 * frac.denominator)
    out = np.where(valid, steps / 100.0, np.nan)
    index = getattr(prev, "index", None)
    return pd.Series(out, index=index)


def limit_ratio_candidates(code: str, when=None) -> tuple[float, ...]:
    """该代码在 `when` 这一天**可能**的涨跌幅比例（7.2 / 9.1）。前缀只能定板块，定不了 ST。

    ST 是交易所事后贴的标签，源端没有历史值（见模块注释），所以主板有两个候选：
    非 ST 的 10% 与 ST 的 5%。

    **时代也是一条分界。** 2020-08-24 创业板注册制之后涨跌幅由 10% 变 20%，ST 一并
    适用 20%：改革前 300 是 (10%, 5%)，改革后是 (20%,)——改革后还留着 5% 那档，就会把
    创业板任何恰好跌 5% 的普通日子算成跌停（17 年全样本实测 6,432 行）。科创板自开设
    就是 20%（ST 也是 20%），北交所 30%。

    候选只能收窄范围，**认定必须靠价格**：`收盘是否正好停在 round(前收 × (1 − r), 2)`
    上。这样"是不是 ST"不再是一个需要外部标签的问题，而是一个可算出的事实。
    """
    c = str(code)
    if c.startswith(("8", "4", "920")):
        return (0.30,)
    if c.startswith(("688", "689")):
        return (0.20,)
    if c.startswith(("300", "301")):
        if when is None or pd.Timestamp(when) >= CHINEXT_REFORM:
            return (0.20,)
        return (0.10, 0.05)
    return (0.10, 0.05)


def limit_ratio_of(code: str) -> float:
    """该代码在**非 ST** 情况下的涨跌停比例。保留它是为了不改变既有调用方的语义；
    判断"这一天是不是跌停"请用 `limit_ratio_candidates()`。"""
    c = str(code)
    if c.startswith(("300", "301", "688", "689")):
        return 0.20
    if c.startswith(("8", "4", "920")):
        return 0.30
    return 0.10


# ---------------------------------------------------------------- 7.2.7 风险警示禁买
# 2026-12-06 增补的规则：**风险警示股（ST / *ST）一律不买**。
#
# 这条规则落地时必须先看清模块开头那段落差的来源：`is_st` 恒为 0，因为源端没有
# 历史 ST 标记。**历史池子不修**——用今天的名字回填十年前是未来函数，比留空更糟。
# 所以这里只提供一个"这个名字现在带不带警示前缀"的纯函数，由买入链路
# （`trading.engine._plan_buys`）用**当日快照**调用：规则从今天起生效，回放不追溯。
# 要复现 2026 年以前的旧账，必须显式关掉（`forbid_st=False`），否则回测里会凭空
# 少掉一批当年根本还没被 ST 的票，把旧结果改掉。
ST_MARKS = ("ST", "SST")


def is_st_name(name) -> bool:
    """证券简称是否带风险警示前缀（ST / \\*ST / SST / S\\*ST）。

    只认**前缀**：交易所只把标记加在名称前头，名称中间的 "ST" 不是警示
    （`TCL科技` 这类带字母的正常票本来就是合法简称）。`*ST` 去掉星号是 `ST`，
    `S*ST` 是 `SST`，两种历史写法一并覆盖。

    非字符串（`None` / `NaN`）返回 `False`——"查不到名字"不等于"不是 ST"，
    那是调用方要按数据有效性处理的事，不能在这里混成一个 bool。
    """
    if not isinstance(name, str):
        return False
    text = name.strip().upper().replace("*", "").replace("＊", "").replace(" ", "")
    return text.startswith(ST_MARKS)


@dataclass(frozen=True)
class ScreenRules:
    """7.2 里"能从行情算出来"的那几条。数值全部来自 config.yaml。"""

    boards: tuple[str, ...] = ("主板", "创业板")
    min_listed_days: int = 250
    min_amount_20d: float = 5_000.0     # 万元
    price_min: float = 2.0
    price_max: float = 200.0
    amount_window: int = 20
    max_limitdown_60d: int = 2
    limitdown_window: int = 60

    @classmethod
    def from_settings(cls, settings) -> "ScreenRules":
        u = settings.universe
        return cls(
            boards=tuple(u.boards),
            min_listed_days=u.min_listed_days,
            min_amount_20d=u.min_amount_20d,
            price_min=u.price_min,
            price_max=u.price_max,
            # 这一条一直躺在 config.yaml 里没被映射过：设置读进了 Settings，
            # 规则却没有对应的字段，于是"配了"与"生效了"之间断了一截。
            max_limitdown_60d=u.max_limitdown_60d,
        )

    def __post_init__(self) -> None:
        if not self.boards:
            raise ValueError("boards 不能为空")
        if self.price_min >= self.price_max:
            raise ValueError(f"price_min({self.price_min}) 必须小于 price_max({self.price_max})")
        if self.amount_window < 2:
            raise ValueError("amount_window 至少为 2")
        if self.limitdown_window < 1:
            raise ValueError("limitdown_window 至少为 1")
        if self.max_limitdown_60d < 0:
            raise ValueError("max_limitdown_60d 不能为负")


def _prepare_bars(bars: pd.DataFrame, rules: ScreenRules) -> tuple[pd.DataFrame, str]:
    """把行情整理成**只跟日期有关**的那几列，返回 `(整理后的表, 价格列名)`。

    拆出来是为了 `build_universe_history()` 能一次预处理、多日复用：20 日滚动窗口
    是唯一一处跨日计算，它跟"要算哪几天"无关。逐日重算 55 万行，按 250 天算就是
    1.4 亿行次——那是几十秒与一秒的差别。
    """
    price_col = "close_raw" if "close_raw" in bars.columns else "close"
    missing = {"date", "code", price_col} - set(bars.columns)
    if missing:
        raise ValueError(f"行情缺少列 {sorted(missing)}；{price_col} 是价格带与涨跌停的共同口径")

    b = bars.copy()
    b["date"] = pd.to_datetime(b["date"]).dt.normalize()
    b["code"] = b["code"].astype(str)
    b = b.sort_values(["code", "date"], kind="stable")

    # 20 日均额必须**因果**：`rolling` 在第 t 行只看前 t 行，且按 code 分组，
    # 所以不会把未来的成交额算进今天。窗口不满就是 NaN（= 不入选），
    # 上市不足 20 个交易日的新股本来也不该进池。
    #
    # 单位：`prices.amount` 是**元**（交易所报表的成交额列），而 7.2 的阈值 5,000 是
    # **万元**。不换算就差 10,000 倍——阈值退化成"日均成交额 ≥ 5,000 元"，等于不过滤，
    # 而报告只会显示"入池 4,400 只"，看不出哪里错了。research/data.py 做的是同一件事
    # （`amount_wan = amount / 1e4`），这里必须跟上，否则回测与第零阶段的池子不是同一个。
    window = rules.amount_window
    if "amount" in b.columns:
        b["amount_20d"] = (
            b.groupby("code", sort=False)["amount"]
            .transform(lambda s: s.rolling(window, min_periods=window).mean())
            * AMOUNT_TO_WAN
        )
    else:
        b["amount_20d"] = float("nan")

    # 60 日跌停次数（7.2）。四件事必须同时成立才算对：
    #   1. 用**原始价**对**前收盘**，跟撮合同一个事实口径（复权价会把跌停洗成普通下跌）；
    #   2. 前收盘优先取 `prev_close_raw`——除权日的交易所参考价不等于上一根收盘，
    #      用 shift(1) 会把一笔 -50% 的除权缺口当成跌停；
    #   3. `shift(1)` 要在 `groupby(code)` 之内做，否则每只票的第一行会拿到上一只票的收盘；
    #   4. `rolling` 只看前 t 行——写成 `center=True` 就是把明天的跌停算进今天。
    #
    # 判据是**价格**不是涨跌幅：`收盘 == round(前收 × (1 − r), 2)`，r 取该代码的候选带。
    # 用涨跌幅阈值（`ret <= -(0.10 - 0.005)`）的问题在于它把"是不是跌停"绑死在板块上，
    # ST 的 5% 带整段漏掉（模块注释里记着代价）。
    prev_shift = b.groupby("code", sort=False)[price_col].shift(1)
    if "prev_close_raw" in b.columns:
        prev = pd.to_numeric(b["prev_close_raw"], errors="coerce")
        prev = prev.where(prev > 0, prev_shift)
    else:
        prev = prev_shift
    close = pd.to_numeric(b[price_col], errors="coerce")
    tol_price = LIMITDOWN_TOL_TICK * TICK
    live = close.gt(0) & prev.notna() & prev.gt(0)
    # 四档各算一遍，再按 (板块, 时代) 拼——创业板 2020-08-24 前后是两套候选，
    # 同一只票在不同行上属于不同的候选集，所以不能按 code 分组一次性定带。
    hit = {
        ratio: (abs(close - _limit_tick(prev, ratio, up=False)) <= tol_price) & live
        for ratio in (0.05, 0.10, 0.20, 0.30)
    }
    codes = b["code"]
    is_chinext = codes.str.startswith(("300", "301"))
    is_star = codes.str.startswith(("688", "689"))
    is_bse = codes.str.startswith(("8", "4", "920"))
    is_main = ~(is_chinext | is_star | is_bse)
    reformed = b["date"] >= CHINEXT_REFORM
    main_hit = hit[0.10] | hit[0.05]
    chinext_hit = (hit[0.10] | hit[0.05]).where(~reformed, hit[0.20])
    limit_down = (
        (is_main & main_hit)
        | (is_star & hit[0.20])
        | (is_bse & hit[0.30])
        | (is_chinext & chinext_hit)
    )
    b["limitdown_60d"] = (
        limit_down.astype("int64")
        .groupby(b["code"], sort=False)
        .transform(lambda s: s.rolling(rules.limitdown_window, min_periods=1).sum())
    )

    keep = ["date", "code", price_col, "amount_20d", "limitdown_60d"]
    if "volume" in b.columns:
        keep.append("volume")
    return b[keep].rename(columns={"date": "trade_date"}), price_col


def _prepare_listings(listings: pd.DataFrame) -> pd.DataFrame:
    uni = listings.copy()
    uni["code"] = uni["code"].astype(str)
    for col in ("list_date", "delist_date"):
        uni[col] = pd.to_datetime(uni[col], errors="coerce") if col in uni.columns else pd.NaT
    extra = [c for c in ("board",) if c in uni.columns]
    return uni[["code", "list_date", "delist_date", *extra]]


def _assemble(
    prepared_bars: pd.DataFrame,
    price_col: str,
    prepared_listings: pd.DataFrame,
    days: Sequence,
    rules: ScreenRules,
    industry: pd.DataFrame | None,
) -> pd.DataFrame:
    """把预处理好的行情与底表拼成某几天的股票池。"""
    day_index = pd.DatetimeIndex(sorted({pd.Timestamp(d).normalize() for d in days}))
    if len(day_index) == 0:
        return pd.DataFrame(columns=list(COLUMNS))

    grid = pd.DataFrame({"trade_date": day_index}).merge(prepared_listings, how="cross")
    grid = grid.merge(prepared_bars, on=["trade_date", "code"], how="left")

    # 6.6：退市日是**排他**的。当天起不能再买，所以当天不在池里。
    listed = grid["list_date"].notna() & (grid["list_date"] <= grid["trade_date"])
    alive = grid["delist_date"].isna() | (grid["delist_date"] > grid["trade_date"])
    grid["is_listed"] = (listed & alive).astype(int)

    # 停牌 = 当天没有行情，或成交量为 0。不补前值：补了等于把停牌当正常交易日（10.3）。
    #
    # 但**未上市/已退市的股票不算停牌**。底表是登记簿，2010 年的日子会带出 2020 年
    # 才上市的票——它们当然没有当天行情，可那是"还不存在"，不是"停牌"。混为一谈的
    # 后果不是池子错（`in_universe` 已经要求 is_listed=1），而是任何按
    # `is_suspended` 统计的东西都失真：实测 2010-01-04 会报出 3,311 只"停牌"，
    # 而当天全市场在册只有 1,699 只。
    no_bar = grid[price_col].isna()
    if "volume" in grid.columns:
        no_bar = no_bar | (grid["volume"].fillna(0) <= 0)
    grid["is_suspended"] = (no_bar & grid["is_listed"].eq(1)).astype(int)

    price = pd.to_numeric(grid[price_col], errors="coerce")
    in_band = price.between(rules.price_min, rules.price_max).fillna(False)
    rich_enough = (grid["amount_20d"] >= rules.min_amount_20d).fillna(False)
    old_enough = ((grid["trade_date"] - grid["list_date"]).dt.days >= rules.min_listed_days).fillna(False)
    board_ok = grid["board"].isin(rules.boards) if "board" in grid.columns else True
    # 窗口凑不满时 count 是 NaN（= 还没有足够历史可判），按 0 处理即"不因这条被剔"——
    # 上市不足 250 天的票已经被 old_enough 挡住了，不会从这里漏进来。
    limitdown_ok = (grid["limitdown_60d"].fillna(0) <= rules.max_limitdown_60d)

    grid["in_universe"] = (
        grid["is_listed"].eq(1)
        & grid["is_suspended"].eq(0)
        & in_band & rich_enough & old_enough & board_ok & limitdown_ok
    ).astype(int)

    grid["is_st"] = 0
    if industry is not None and not industry.empty:
        ind = industry[["code", "industry_1", "industry_2"]].copy()
        ind["code"] = ind["code"].astype(str)
        ind = ind.drop_duplicates(subset=["code"], keep="last")
        grid = grid.merge(ind, on="code", how="left")
    else:
        grid["industry_1"] = None
        grid["industry_2"] = None
    grid = grid.rename(columns={"industry_1": "sw1", "industry_2": "sw2"})

    grid["trade_date"] = grid["trade_date"].dt.strftime("%Y-%m-%d")
    return grid[list(COLUMNS)].sort_values(["trade_date", "code"], kind="stable").reset_index(drop=True)


def compute_universe_history(
    bars: pd.DataFrame,
    listings: pd.DataFrame,
    days: Sequence,
    rules: ScreenRules,
    industry: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """算出 `days` 每个交易日的股票池，返回 11.9 的八列。

    参数
    ----
    bars : 含 `date, code, close_raw(或 close), amount, volume` 的行情长表。
        可以比 `days` 更早、更晚——滚动窗口只往**前**看，晚的部分不会被用到。
    listings : `DataPortal.listings()` 的全量底表（含已退市）。
    industry : `code, industry_1, industry_2` 的 as-of 快照；不给则 sw1/sw2 为 NULL。
        调用方负责按日取——行业分类会变，拿一份静态快照跑十年等于用今天的分类
        解释十年前的集中度（11.10）。
    """
    day_index = pd.DatetimeIndex(sorted({pd.Timestamp(d).normalize() for d in days}))
    if len(day_index) == 0:
        return pd.DataFrame(columns=list(COLUMNS))
    prepared, price_col = _prepare_bars(bars, rules)
    return _assemble(prepared, price_col, _prepare_listings(listings), day_index, rules, industry)


def build_universe_history(
    portal: DataPortal,
    repo: Repository,
    days: Iterable,
    rules: ScreenRules | None = None,
    lookback_days: int = 120,
    progress: Callable[[int, int, pd.Timestamp], None] | None = None,
    commit_every: int = 20,
) -> int:
    """按日生成并落库，返回写入行数。

    `lookback_days` 是自然日，要比 20 个交易日宽（节假日、停牌都会吃掉天数）；
    120 天大约对应 80 个交易日，足够覆盖 20 日窗口。

    `progress(已写天数, 总天数, 当天)` 只是在长任务里打印进度用的，不参与计算。

    `commit_every` 是提交间隔。逐日提交会把时间全花在 WAL 检查点上（实测 250 天
    119 秒）；攒着提交再快十倍也不改变结果，因为重算就是覆盖。
    """
    day_list = sorted({pd.Timestamp(d).normalize() for d in days})
    if not day_list:
        return 0
    rules = rules or ScreenRules()

    # 一次读完窗口内的行情。逐日调用 portal.bars() 会把同一张 1,294 万行的表
    # 重复筛 N 次——那是几十分钟和几秒的差别。
    start = (day_list[0] - pd.Timedelta(days=lookback_days)).date()
    have = set(portal.columns("prices"))
    fields = [f for f in ("close", "close_raw", "amount", "volume") if f in have]
    bars = portal.bars(start=start, end=day_list[-1], as_of=day_list[-1], fields=fields)
    prepared, price_col = _prepare_bars(bars, rules)
    prepared_listings = _prepare_listings(portal.listings())

    # 行业按日取：分类会变（11.10）。拿不到就留 NULL，而不是退回静态快照。
    industry_by_day: dict[pd.Timestamp, pd.DataFrame | None] = {}
    for day in day_list:
        try:
            industry_by_day[day] = portal.industry(as_of=day)
        except AsOfUnavailable:
            break                              # 一次拿不到就是全都拿不到

    total = 0
    for i, day in enumerate(day_list, start=1):
        frame = _assemble(prepared, price_col, prepared_listings, [day], rules,
                          industry_by_day.get(day))
        last = i == len(day_list)
        total += repo.save_universe_history(frame, commit=last or i % commit_every == 0)
        if progress is not None:
            progress(i, len(day_list), day)
    return total
