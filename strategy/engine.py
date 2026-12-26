# Copyright https://aquantai.hongsu.top/

"""逐日因子 → 横截面排名 → 综合得分 → `daily_universe`（7.4 / 7.5 / 11.11）。

这一层把三件事串起来，不做别的：

    7.2 的股票池（已落库的 universe_history）
      → 7.4 的五个因子原始值（as-of 行情 + as-of 财报）
      → 7.5 的排名/方向/加权
      → 11.11 的一天落库行

**为什么逐日，而不是整块面板一次算完。** 整块算（宽表 3,886 天 × 5,000 只 = 1.5GB）
只在回填历史时成立，而每天 15:20 的日常任务只能拿到"今天之前的一段"。两条路径
必须给出同一个数字，否则回测与实盘从第一天起就是两套逻辑——这正是 2.2 要防的事。
所以两种入口共用同一个 `day_frame()`：

- `compute_day()`：只算一天，读 [day-lookback, day] 的行情。日常任务走这条。
- `build_daily_universe()`：按块读、逐日算，写库。回填与复盘走这条。

两条路径的等价性由 `tests/test_engine.py` 钉住：抽若干天，两边逐列比对。

**as-of 的三道闸口，缺一不可：**

1. 行情只到 `as_of`。`DataPortal.bars()` 越界直接抛 `LookaheadError`（2.2）。
2. 财报按 `ann_date ≤ 交易日`，且**保留全部版本**。`DataPortal.fundamentals()` 把
   同一报告期收敛成一条，那是"今天的决策"该看的；历史重算要看的是"当时能看到
   哪一版"，所以这里走 `fundamental_versions()`（11.13）。
3. 滚动窗口只用当日及之前。`factor_*` 全是因果滚动，没有 `shift(-n)`。

## 排名口径

名次是**当日股票池内**的全市场排名，不是"含不合格股票"的排名。已经跌出 7.2 池子
的股票没有名次——它不该被买，给它一个名次只会让人以为"第 39 名，可以买"。同一
道理，7.4.3 / 7.4.4 两条硬性剔除（负债率 > 70%、净资产 ≤ 0）在排名**之前**生效：
它们是股票池口径，不是因子处理，让它们参与排名等于把一批永远不买的股票混进分母。

代价是"某只股票为什么掉出缓冲区"这类诊断少了一半信息（它可能连名次都没有了）。
这个代价是知情的：掉出池子的原因写在 `universe_history` 的 `is_suspended` /
`price` / `amount_20d` 里，那一层才是"为什么掉出去"的正确答案。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

import numpy as np
import pandas as pd

from core.data_portal import DataPortal, DataPortalError
from core.settings import Settings
from database.repository import Repository
from strategy import composite, factors
from strategy.factors import FACTOR_COLUMNS, FACTOR_NAMES

__all__ = [
    "Panel",
    "FactorPanels",
    "DayResult",
    "latest_version",
    "asof_latest",
    "asof_snapshots",
    "day_frame",
    "compute_day",
    "build_daily_universe",
    "pool_width_violations",
    "DAILY_COLUMNS",
    "LOOKBACK_DAYS",
    "CHUNK_DAYS",
]

# 回看窗口（自然日）。60 日波动率窗口 + 1 个 skip + 春节长假，120 天会紧，200 天宽松。
LOOKBACK_DAYS = 200
# 一次读多少天的行情。250 天 × 5,000 只 × 7 张表 ≈ 100MB，够小也够快。
CHUNK_DAYS = 250

# 13.4 的池子宽度检查：当日入池数低于**前一日**的 90% 视为数据缺失。
#
# `POOL_WIDTH_WINDOW` 只用于展示"相对 20 日均值漂到什么位置"，不参与判定。
# 把判定也绑到 20 日均值上是错的：熊市里池子连续变窄，均值永远滞后，整段年份会被
# 判成数据缺失（实测 2010-01-29~2013-12-20 建池 941 天：对前一日 <90% 的 0 天，对
# 均值 <90% 的 260 天；旧库 16 年：1 天 vs 477 天）。判据见 `pool_width_violations()`。
POOL_WIDTH_WINDOW = 20
POOL_WIDTH_FLOOR = 0.90

# 落库列（顺序即 11.11 的顺序）。AI 三列不在这里——第一阶段 AI 关闭，写 NULL 即可，
# 由 `save_daily_universe` 的默认值兜住。
DAILY_COLUMNS = (
    "trade_date", "code",
    "mom_raw", "mom_pct", "liq_raw", "liq_pct", "vol_raw", "vol_pct",
    "val_raw", "val_pct", "qlt_raw", "qlt_pct",
    "score", "rank", "in_candidates", "outside_buffer", "buy_signal",
    "skip_reason", "ordered",
)

FUNDAMENTAL_FIELDS = ("roe_ttm", "debt_ratio", "eps_ttm", "bps")


def _coerce_dates(frame: pd.DataFrame) -> pd.DataFrame:
    """把 `stat_date` / `ann_date` 归成 Timestamp。库里是 TEXT ISO，测试里可能是字符串，
    而 `ann_date <= 交易日` 拿字符串和 Timestamp 比会直接抛 ArrowNotImplementedError——
    在 as-of 闸口上宁可在入口归一，也不要在比较那一行崩掉。"""
    for col in ("stat_date", "ann_date"):
        if col in frame.columns and not pd.api.types.is_datetime64_any_dtype(frame[col]):
            frame = frame.copy()
            frame[col] = pd.to_datetime(frame[col], errors="coerce")
    return frame


# ====================================================================== 数据结构
@dataclass
class Panel:
    """一段交易日的行情、股票池与财务全版本。一次读入，逐日复用。"""

    close: pd.DataFrame
    close_raw: pd.DataFrame
    amount: pd.DataFrame
    pool: pd.DataFrame                 # bool，与 close 同形状：当天是否在 7.2 的池里
    fundamentals: pd.DataFrame         # 全版本（ann_date ≤ end）
    days: list[pd.Timestamp]
    pool_days: set[pd.Timestamp] = field(default_factory=set)   # universe_history 覆盖到的日子

    def pool_codes(self, day) -> pd.Index:
        if day not in self.pool.index:
            return pd.Index([], dtype=object)
        row = self.pool.loc[day]
        return row.index[row.to_numpy(dtype=bool)]


@dataclass
class FactorPanels:
    """滚动类因子的整块面板。每一行只依赖当日及之前（因果滚动）。"""

    mom: pd.DataFrame
    liq: pd.DataFrame
    vol: pd.DataFrame


@dataclass
class DayResult:
    """一天的产出与漏斗。漏斗不是装饰：'今天只有 11 只有名次'必须能当场归因。"""

    trade_date: pd.Timestamp
    frame: pd.DataFrame
    pool: int = 0
    dropped_debt: int = 0
    dropped_bps: int = 0
    # 财报读到了、但那几个字段是空的：既不能证明负债率没超标，也不能证明净资产为正。
    # 单独计数，不与上面两条混淆——"超标"和"不知道"是完全不同的事。
    dropped_unknown: int = 0
    ranked: int = 0
    candidates: int = 0
    skip_reason: str | None = None
    # 池子里有几只**当日有可见财报**。7.4.3 / 7.4.4 的硬性剔除全靠它，
    # 而"财报缺失"与"财报没超标"在布尔表达里长得一模一样（NaN 比较恒为 False），
    # 所以这个数必须能被读出来，见 day_frame 里的注释。
    fund_covered: int = 0

    @property
    def empty(self) -> bool:
        return self.frame.empty


# ====================================================================== 读
def prepare_panel(portal: DataPortal, days: Sequence, *,
                  lookback_days: int = LOOKBACK_DAYS) -> Panel:
    """读一段行情 + 股票池 + 财务全版本。`as_of` 一律取这段的最后一天。"""
    day_list = sorted({pd.Timestamp(d).normalize() for d in days})
    if not day_list:
        raise ValueError("days 不能为空")
    end = day_list[-1]
    start = day_list[0] - pd.Timedelta(days=lookback_days)

    have = set(portal.columns("prices"))
    for needed in ("close", "amount"):
        if needed not in have:
            raise DataPortalError(f"行情缺少 {needed}，因子算不出来（7.4）")
    fields = [f for f in ("close", "close_raw", "amount") if f in have]
    bars = portal.bars(start=start.date(), end=end, as_of=end, fields=fields)
    if bars.empty:
        raise DataPortalError(f"{start.date()} ~ {end.date()} 没有任何行情")

    close = factors.to_wide(bars, "close")
    close_raw = (factors.to_wide(bars, "close_raw").reindex(index=close.index, columns=close.columns)
                 if "close_raw" in fields else close.copy())
    amount = (factors.to_wide(bars, "amount").reindex(index=close.index, columns=close.columns)
              if "amount" in fields else pd.DataFrame(np.nan, index=close.index, columns=close.columns))

    # 股票池读"已落库的结果"，不现算：现算会让历史结论随行情缓存刷新而变。
    pool_rows = portal.universe_history(start=day_list[0], end=end, as_of=end,
                                        only_in_universe=True)
    pool = pd.DataFrame(False, index=close.index, columns=close.columns)
    pool_days: set[pd.Timestamp] = set()
    if not pool_rows.empty:
        wide = pool_rows.pivot(index="trade_date", columns="code", values="in_universe")
        pool_days = set(pd.DatetimeIndex(wide.index))
        wide = wide.reindex(index=close.index, columns=close.columns)
        pool = wide.fillna(0).astype(bool)

    fundamentals = portal.fundamental_versions(as_of=end)

    return Panel(close=close, close_raw=close_raw, amount=amount, pool=pool,
                 fundamentals=fundamentals, days=day_list, pool_days=pool_days)


def prepare_factors(panel: Panel, settings: Settings) -> FactorPanels:
    """滚动类因子一次算完整块。逐日重算 250 天 × 5,000 只 = 1.25 亿行次，
    那是几分钟与几秒的差别；而因果滚动的第 t 行不关心 t 之后有没有数据，
    所以"整块算再按行取"与"逐日算"在数值上是同一件事。"""
    st = settings.strategy
    return FactorPanels(
        mom=factors.factor_mom(panel.close, st.mom_window, st.mom_skip),
        liq=factors.factor_liq(panel.amount, st.liq_window),
        vol=factors.factor_vol(panel.close, st.vol_window),
    )


# ====================================================================== 财务 as-of
def latest_version(fundamentals: pd.DataFrame, day) -> pd.DataFrame:
    """11.13：`ann_date ≤ day` 的**最新一版**，每只股票一条，保留 `ann_date`。

    "最新"是两段排序：先报告期最大，同一报告期再取公告日最大（更正后的值）。
    先排 `(code, stat_date, ann_date)` 再取每组最后一行，两个条件一次满足——
    只按 stat_date 取最大的话，同一报告期的首版与更正无法区分；只按 ann_date
    取最大的话，2019 年报的更正版会盖掉 2020 一季报。

    保留 `ann_date` 是为了让 `--leak-check` 能打印"当时看到的那份财报是哪天公告的"。
    这个数不落 `daily_universe`（11.11 没有这一列），只在自检里出现。
    """
    if fundamentals is None or fundamentals.empty:
        return pd.DataFrame(columns=["stat_date", "ann_date", *FUNDAMENTAL_FIELDS])
    fundamentals = _coerce_dates(fundamentals)
    frame = fundamentals[fundamentals["ann_date"] <= pd.Timestamp(day)]
    if frame.empty:
        return pd.DataFrame(columns=["stat_date", "ann_date", *FUNDAMENTAL_FIELDS])
    frame = frame.sort_values(["code", "stat_date", "ann_date"], kind="stable")
    frame = frame.drop_duplicates(subset=["code"], keep="last")
    return frame.set_index("code")


def asof_latest(fundamentals: pd.DataFrame, day) -> pd.DataFrame:
    """只要 QLT / VAL 用得上的四个字段（`latest_version` 的窄版）。"""
    return latest_version(fundamentals, day)[list(FUNDAMENTAL_FIELDS)]


def asof_snapshots(fundamentals: pd.DataFrame,
                   days: Sequence) -> dict[pd.Timestamp, pd.DataFrame]:
    """一批交易日各一份 as-of 财务快照（`asof_latest` 的批量版）。

    逐日调用 `asof_latest` 在上 3,886 天时是 8 亿行次的重排与去重；这里按公告日
    增量推进，20 万行只走一遍。同一段公告日区间内的交易日共用一份快照（缓存），
    所以真正构造 DataFrame 的次数只等于"有多少个不同的公告日薄片"。

    与 `asof_latest` 完全等价，`tests/test_engine.py` 逐日比对两者。
    """
    day_list = sorted({pd.Timestamp(d).normalize() for d in days})
    if not day_list:
        return {}
    if fundamentals is None or fundamentals.empty:
        empty = pd.DataFrame(columns=list(FUNDAMENTAL_FIELDS))
        return {d: empty for d in day_list}

    frame = fundamentals[["code", "stat_date", "ann_date", *FUNDAMENTAL_FIELDS]].copy()
    frame = _coerce_dates(frame)
    frame = frame[frame["ann_date"].notna() & frame["stat_date"].notna()]
    # 按公告日推进，同一公告日内部再按报告期——后者保证同一薄片里"更新的报告期覆盖旧报告期"。
    frame = frame.sort_values(["ann_date", "stat_date"], kind="stable")
    groups: list[tuple[pd.Timestamp, list[tuple]]] = []
    for ann_date, block in frame.groupby("ann_date", sort=True):
        rows = list(block[["code", "stat_date", "ann_date", *FUNDAMENTAL_FIELDS]]
                    .itertuples(index=False, name=None))
        groups.append((pd.Timestamp(ann_date), rows))

    latest: dict[str, tuple] = {}
    cache: dict[int, pd.DataFrame] = {}
    snapshots: dict[pd.Timestamp, pd.DataFrame] = {}
    pointer = 0
    for day in day_list:
        while pointer < len(groups) and groups[pointer][0] <= day:
            for row in groups[pointer][1]:
                code, stat_date, ann_date = row[0], row[1], row[2]
                current = latest.get(code)
                # 报告期优先，公告日次之。用 >= 而不是 >：同一报告期、同一天发布两条
                # 时后者是改正过的，取后者。
                if current is None or (stat_date, ann_date) >= (current[1], current[2]):
                    latest[code] = row
            pointer += 1
        if pointer not in cache:
            if latest:
                items = list(latest.values())
                cache[pointer] = pd.DataFrame(
                    [item[3:] for item in items],
                    index=pd.Index([item[0] for item in items], name="code"),
                    columns=list(FUNDAMENTAL_FIELDS),
                )
            else:
                cache[pointer] = pd.DataFrame(columns=list(FUNDAMENTAL_FIELDS))
        snapshots[day] = cache[pointer]
    return snapshots


# ====================================================================== 单日
def day_frame(panel: Panel, fp: FactorPanels, snapshot: pd.DataFrame, day,
              settings: Settings) -> DayResult:
    """某一天的因子、排名与候选名单。返回落库行 + 漏斗。"""
    day = pd.Timestamp(day).normalize()
    empty = pd.DataFrame(columns=list(DAILY_COLUMNS))
    if day not in panel.close.index:
        return DayResult(day, empty, skip_reason="行情里没有这一天")
    if panel.pool_days and day not in panel.pool_days:
        # 股票池还没生成到这一天。写一行"空"比写错一行安全：`daily_universe` 里
        # 某天全空会被看得见，而按别的日子凑一份出来则不会被发现。
        return DayResult(day, empty, skip_reason="universe_history 未覆盖这一天")

    st, uni = settings.strategy, settings.universe
    codes = panel.pool_codes(day)
    if len(codes) == 0:
        return DayResult(day, empty, skip_reason="股票池为空")

    close_raw_row = panel.close_raw.loc[day].reindex(codes)
    mom = fp.mom.loc[day].reindex(codes)
    liq = fp.liq.loc[day].reindex(codes)
    vol = fp.vol.loc[day].reindex(codes)

    fund = snapshot.reindex(codes) if not snapshot.empty else pd.DataFrame(
        index=codes, columns=list(FUNDAMENTAL_FIELDS), dtype="float64")
    debt = pd.to_numeric(fund["debt_ratio"], errors="coerce")
    bps = pd.to_numeric(fund["bps"], errors="coerce")
    roe = pd.to_numeric(fund["roe_ttm"], errors="coerce")
    eps = pd.to_numeric(fund["eps_ttm"], errors="coerce")

    # **财报一份都没有时，7.4.3 与 7.4.4 会静默失效**：`(NaN > 0.7)` 与 `(NaN <= 0)`
    # 都是 False，`fillna(False)` 之后等于"它没超标"。这不是理论风险——2026 年那次
    # 整年回放的隔离库里 `fundamental_pit` 是 0 行（主库 205,276 行），于是全年一次
    # 硬性剔除都没执行，40 笔买入里 11 笔是规格明令不买的（9 只，占买入金额 28%）。
    # 当时没有任何一行输出提到这件事，因为"没筛"和"筛过了"在结果里长得一样。
    # 所以这里改成：**一份财报都读不到就不出名单**。宁可当天不出信号并被记进
    # skipped，也不要交出一份没做过硬性剔除的排名——后者会被下游当成正常结果。
    n_pool = len(codes)
    n_covered = int(debt.notna().sum())
    if n_pool and n_covered == 0:
        return DayResult(day, empty, pool=n_pool,
                         skip_reason="无财报快照：7.4.3/7.4.4 无法执行")

    # 7.4.3 / 7.4.4 的两条硬性剔除。**这是股票池口径，不是因子处理**：高杠杆标的
    # 无论因子得分高低都不买；净资产为负的有退市风险。所以它们在排名之前生效，
    # 被剔除的股票不进 `daily_universe`——给它一个名次会让人以为"排名 39，可以买"。
    over_debt = (debt > uni.debt_ratio_max).fillna(False)
    bad_bps = (~over_debt) & (bps <= 0).fillna(False)
    # **读不到不能等于合格。** `NaN` 与 0.70 比、与 0 比都恒为 False，若不单拎出来，
    # 缺 BPS 的票会以"没超标"的身份一路排到第一：2026 年那次补了财报的回放里，
    # 缺 BPS 的候选出现过 35 次，最高排到第 1 名、进过 4 次前 5。而持仓只有 1 只，
    # 也就是说"一条没校验过的票被买走"只差一次运气。
    unknown = (~over_debt) & (~bad_bps) & (debt.isna() | bps.isna())
    keep = ~(over_debt | bad_bps | unknown)
    dropped_debt = int(over_debt.sum())
    dropped_bps = int(bad_bps.sum())
    dropped_unknown = int(unknown.sum())
    codes = codes[keep.to_numpy(dtype=bool)]
    if len(codes) == 0:
        return DayResult(day, empty, pool=int(keep.size), dropped_debt=dropped_debt,
                         dropped_bps=dropped_bps, dropped_unknown=dropped_unknown,
                         fund_covered=n_covered, skip_reason="硬性剔除后无人")

    roe, debt, eps, bps = (s.reindex(codes) for s in (roe, debt, eps, bps))
    close_raw_row = close_raw_row.reindex(codes)

    # 只做横截面的两个因子。定义本身用 rank，所以从单行宽表进出。
    val_frame, ep_frame = factors.factor_val(
        factors.row_frame(eps, day), factors.row_frame(bps, day),
        factors.row_frame(close_raw_row, day))
    qlt_frame = factors.factor_qlt(factors.row_frame(roe, day),
                                   factors.row_frame(debt, day))

    raw: dict[str, pd.Series] = {
        "MOM": mom.reindex(codes),
        "LIQ": liq.reindex(codes),
        "VOL": vol.reindex(codes),
        "VAL": val_frame.iloc[0],
        "QLT": qlt_frame.iloc[0],
    }

    pct = {name: composite.cross_section_rank(raw[name], st.winsor) for name in FACTOR_NAMES}
    signs = {**composite.DIAGNOSTIC_SIGNS, **st.factor_sign}
    pct = composite.apply_sign(pct, signs)
    # 7.4.4：PE ≤ 0 取最差档。判据用 EP ≤ 0（等价于 PE ≤ 0 且 PE ≠ 0），
    # 且必须在方向统一之后 —— 方向是 +1，1-rank 不会发生，这里就是 0。
    worst_pe = (ep_frame.iloc[0].reindex(codes) <= 0).fillna(False)
    pct["VAL"] = pct["VAL"].mask(worst_pe, 0.0)

    used = {name: pct[name] for name in st.factor_weights}
    score = composite.combine_ranks(used, st.factor_weights,
                                    neutral_rank=st.neutral_rank,
                                    max_missing=st.max_missing_factors)
    order = composite.rank_order(score)

    frame = pd.DataFrame(index=pd.Index(codes, name="code"))
    frame["trade_date"] = day.strftime("%Y-%m-%d")
    for name, (raw_col, pct_col) in FACTOR_COLUMNS.items():
        frame[raw_col] = raw[name]
        frame[pct_col] = pct[name]
    frame["score"] = score
    frame["rank"] = order
    ranked = order.notna()
    frame["in_candidates"] = ((order <= st.buy_rank).fillna(False) & ranked).astype(int)
    frame["outside_buffer"] = ((order > st.sell_rank).fillna(False) & ranked).astype(int)
    frame["buy_signal"] = 0          # 7.6 的缓冲带与持仓约束在第三/四阶段给
    frame["skip_reason"] = None
    frame["ordered"] = 0
    frame = frame.reset_index()[list(DAILY_COLUMNS)]

    return DayResult(day, frame, pool=int(keep.size), dropped_debt=dropped_debt,
                     dropped_bps=dropped_bps, dropped_unknown=dropped_unknown,
                     ranked=int(ranked.sum()),
                     candidates=int(frame["in_candidates"].sum()),
                     fund_covered=n_covered)


def compute_day(portal: DataPortal, day, settings: Settings, *,
                lookback_days: int = LOOKBACK_DAYS) -> DayResult:
    """只算一天。日常 15:20 的任务走这条（13.4 的耗时验收也按这条算）。"""
    day = pd.Timestamp(day).normalize()
    panel = prepare_panel(portal, [day], lookback_days=lookback_days)
    fp = prepare_factors(panel, settings)
    snapshot = asof_latest(panel.fundamentals, day)
    return day_frame(panel, fp, snapshot, day, settings)


# ====================================================================== 批量
def pool_width_violations(pool: pd.DataFrame, days: Sequence,
                          window: int = 1,
                          floor: float = POOL_WIDTH_FLOOR) -> list[tuple[pd.Timestamp, int, float]]:
    """13.4：当日入池数 < 前 `window` 个交易日均值的 90% 视为数据缺失。

    `window=1`（默认）就是原文那句"A 股股票池宽度不会**一天**收缩 10%"：拿今天跟前
    一个交易日比。`window=20` 是对均值的漂移检查——它能抓到更慢的失真，但**不能用来
    阻断任务**：熊市里池子连续变窄，20 日均值滞后于它，实测 2010~2013 会误判 260 天
    （对前一日 0 天），旧库 16 年误判 477 天（对前一日 1 天）。漂移告警在
    `core/alerts.py`（黄灯），那里只提醒、不判 FAILED。

    基线为 0 时不判定（2010 年初的冷启动就是 0，那是"还没有池子"，不是"池子塌了"）。
    """
    counts = pool.astype(int).sum(axis=1)
    trailing = counts.shift(1).rolling(window, min_periods=1).mean()
    out: list[tuple[pd.Timestamp, int, float]] = []
    for day in days:
        day = pd.Timestamp(day).normalize()
        if day not in counts.index:
            continue
        base = float(trailing.loc[day])
        current = int(counts.loc[day])
        if base > 0 and current < base * floor:
            out.append((day, current, base))
    return out


def build_daily_universe(
    portal: DataPortal,
    repo: Repository,
    days: Iterable,
    settings: Settings,
    *,
    lookback_days: int = LOOKBACK_DAYS,
    chunk_days: int = CHUNK_DAYS,
    commit_every: int = 20,
    progress: Callable[[int, int, DayResult], None] | None = None,
) -> dict[str, object]:
    """按块读、逐日算、落库。返回一份汇总（行数、天数、漏斗、被跳过的日子）。

    `chunk_days` 是为了内存：整段 3,886 天 × 5,000 只 × 7 张表要 1.5GB 以上，
    而按 250 天切块后每块只有 100MB 量级，读一次行情换 250 天的计算。
    """
    day_list = sorted({pd.Timestamp(d).normalize() for d in days})
    total = len(day_list)
    if not total:
        return {"written": 0, "days": 0, "skipped": [], "candidates": 0}

    chunks = [day_list[i:i + chunk_days] for i in range(0, total, chunk_days)]
    written = 0
    done = 0
    skipped: list[tuple[pd.Timestamp, str]] = []
    pool_total = dropped_debt = dropped_bps = ranked_total = candidates_total = 0
    dropped_unknown = 0
    covered_total = 0
    width_warned: list[tuple[pd.Timestamp, int, float]] = []

    for chunk in chunks:
        panel = prepare_panel(portal, chunk, lookback_days=lookback_days)
        fp = prepare_factors(panel, settings)
        snapshots = asof_snapshots(panel.fundamentals, chunk)
        width_warned.extend(pool_width_violations(panel.pool, chunk))

        for index, day in enumerate(chunk, start=1):
            result = day_frame(panel, fp, snapshots[day], day, settings)
            pool_total += result.pool
            dropped_debt += result.dropped_debt
            dropped_bps += result.dropped_bps
            dropped_unknown += result.dropped_unknown
            ranked_total += result.ranked
            candidates_total += result.candidates
            covered_total += result.fund_covered
            if result.skip_reason is not None:
                skipped.append((day, result.skip_reason))
            elif not result.frame.empty:
                # `done` 是**已经算完**的天数，所以"最后一天"是 done + 1 == total。
                # 写成 done + index == total 会让提交点漂到最后一天之前，末两天的
                # 行留在未提交事务里、随连接关闭一起回滚——实测就丢过 12-30 与 12-31。
                last = done + 1 == total
                written += repo.save_daily_universe(
                    result.frame, commit=last or index % commit_every == 0)
            done += 1
            if progress is not None:
                progress(done, total, result)

    return {
        "written": written,
        "days": total,
        "rows_written_days": done - len(skipped),
        "skipped": skipped,
        "pool": pool_total,
        "dropped_debt": dropped_debt,
        "dropped_bps": dropped_bps,
        # 财报读到了、字段却是空的那些。它与 dropped_debt=0 一样会撒谎：
        # "没剔除"有三种可能——真没人超标、没读财报（fund_cover 兜住）、或者读到了但字段是空。
        "dropped_unknown": dropped_unknown,
        "ranked": ranked_total,
        "candidates": candidates_total,
        # 财报覆盖率。1.0 表示池子里每只票当日都有可见财报；偏低说明 7.4.3/7.4.4
        # 只对一部分标的生效过——那个数字不能只看 dropped_debt 是不是 0。
        "fund_cover": (covered_total / pool_total) if pool_total else 0.0,
        "width_warned": width_warned,
    }
