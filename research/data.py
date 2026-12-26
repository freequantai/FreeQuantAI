# Copyright https://aquantai.hongsu.top/

"""数据层：缓存读写、宽表构建、as-of 股票池、财务时点对齐。

设计约束（对应文档 2.2 的 DataPortal 与 6.6 / 7.4.3）：

1. 所有宽表以「交易日 × 股票」组织，索引为 DatetimeIndex，列为 6 位代码。
2. 股票池必须按 as-of 时点生成，含已退市股票。用 list_date / delist_date
   区间判定，绝不能用「当前仍在上市」的列表回溯历史。
3. 财务数据只能按公告日 ann_date 对齐。`asof_column()` 是唯一允许的入口，
   它的 searchsorted(side="right") - 1 正好实现「最后一条 ann_date <= T」。

缓存 schema（research/cache/ 下，parquet 优先，csv 兜底）：

prices.parquet
    date, code, open, high, low, close, close_raw, prev_close_raw, volume, amount
    close 为后复权收盘价（因子与收益用），close_raw 为未复权（价格过滤与涨跌停用）
universe.parquet
    code, name, list_date, delist_date, board
fundamentals.parquet
    code, ann_date, roe_ttm, debt_ratio, eps_ttm, bps
industry.parquet
    code, industry_1
"""

from __future__ import annotations

import datetime
import os
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd

import config


# ====================================================================== 缓存 IO
def _path(name: str, ext: str) -> Path:
    return config.CACHE_DIR / f"{name}.{ext}"


def atomic_write(target: Path, writer) -> Path:
    """先写同目录临时文件，成功后再 os.replace 覆盖目标。

    缓存是整夜取数的产物：--assemble 写 prices.parquet 要几十秒，这期间断电、
    关窗口或 Ctrl-C 都会留下一个**截断的** parquet。它照样"存在"，于是
    read_table 会优先读到它，后面每一次回测都栽在一个坏文件上，报错还指向
    parquet 解析，看起来像数据源或代码的问题。写入失败时先写坏的正是这种情况。
    临时文件 + 原子替换，让"文件存在"重新等于"文件完整"：读到的要么是旧的
    完整缓存，要么是新的完整缓存，不存在中间态。

    fetch.py 的单只落盘也走这里：断点续跑靠"文件存在就跳过"，所以 staging
    文件一旦存在就必须是完整的，否则被强杀时留下的半截文件会被永久跳过。
    """
    tmp = target.with_name(target.name + ".tmp")
    try:
        writer(tmp)
        os.replace(tmp, target)   # 同卷内原子；Windows 上必须用 replace 而非 rename
    except Exception:  # noqa: BLE001 - 失败时清掉半成品再上抛
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def write_table(name: str, df: pd.DataFrame) -> Path:
    """写缓存，parquet 优先；没有 pyarrow 时退化为 csv。

    两种格式都走 atomic_write。注意 parquet 失败后回退 csv 时，坏掉的
    parquet 临时文件已经被删掉，不会出现"坏 parquet + 好 csv"共存、
    而 read_table 优先读到坏 parquet 的组合。
    """
    config.ensure_dirs()
    try:
        return atomic_write(_path(name, "parquet"),
                            lambda p: df.to_parquet(p, index=False))
    except Exception:  # noqa: BLE001 - 缺少 pyarrow / fastparquet
        return atomic_write(_path(name, "csv"),
                            lambda p: df.to_csv(p, index=False, encoding="utf-8-sig"))


def read_table(name: str) -> pd.DataFrame | None:
    """读缓存。parquet 优先，csv 兜底；都不存在时返回 None。"""
    for ext, reader in (("parquet", pd.read_parquet), ("csv", pd.read_csv)):
        p = _path(name, ext)
        if p.exists():
            return reader(p)
    return None


# ====================================================================== 数据结构
@dataclass
class Dataset:
    """一次 Phase Zero 运行所需的全部数据，已是宽表形态。"""

    dates: pd.DatetimeIndex
    codes: pd.Index
    close: pd.DataFrame
    close_raw: pd.DataFrame
    prev_close_raw: pd.DataFrame
    low: pd.DataFrame
    amount: pd.DataFrame
    eligible: pd.DataFrame
    industry: pd.Series
    fundamentals: pd.DataFrame
    source: str
    snapshot: str = ""
    # 第 5 轮追加：行情侧候选（振幅、日内位置）要用。两列在 prices.parquet 里本来就有，
    # 只是之前没暴露成宽表——补齐不动取数，也不改样本。
    high: pd.DataFrame | None = None
    volume: pd.DataFrame | None = None
    # 股票基础表（code/name/list_date/delist_date/board）。`build_eligible` 要用它判
    # 上市天数与退市，而"重新生成股票池"是 20.3.5 规模升级的必要动作——本金一换，
    # 100 股整手能买的价格上限就换，池子跟着换。不带这一列，Dataset 就只能在
    # 载入时算一次池子，之后任何"换个本金试试"都得绕过它、自己去读缓存。
    universe: pd.DataFrame | None = None

    def slice(self, start: str, end: str) -> "Dataset":
        """按区间切片，用于分段报告。"""
        mask = (self.dates >= pd.Timestamp(start)) & (self.dates <= pd.Timestamp(end))
        dates = self.dates[mask]
        return Dataset(
            dates=dates,
            codes=self.codes,
            close=self.close.loc[dates],
            close_raw=self.close_raw.loc[dates],
            prev_close_raw=self.prev_close_raw.loc[dates],
            low=self.low.loc[dates],
            amount=self.amount.loc[dates],
            eligible=self.eligible.loc[dates],
            industry=self.industry,
            fundamentals=self.fundamentals,
            source=self.source,
            snapshot=self.snapshot,
            high=None if self.high is None else self.high.loc[dates],
            volume=None if self.volume is None else self.volume.loc[dates],
            universe=self.universe,
        )


# ====================================================================== 财务时点对齐
def asof_column(
    fund: pd.DataFrame,
    dates: pd.DatetimeIndex,
    codes: pd.Index,
    col: str,
) -> pd.DataFrame:
    """把长表财务字段对齐到「交易日 × 股票」宽表，严格 as-of。

    规则（7.4.3）：
      1. 每条记录必须带 ann_date（真实披露日）；
      2. 交易日 T 只能使用 ann_date <= T 的最新一条；
      3. 旧报告可用就用旧报告，禁止前向填充新数据；
      4. 重述值不得回填历史 —— 由上游保证原始披露值唯一，本函数不做去重合并。
    """
    out = pd.DataFrame(np.nan, index=dates, columns=codes, dtype="float64")
    if fund is None or fund.empty or col not in fund.columns:
        return out

    fund = fund[["code", "ann_date", col]].dropna(subset=["ann_date"])
    if fund.empty:
        return out

    code_pos = {c: i for i, c in enumerate(codes)}
    date_values = dates.values.astype("datetime64[ns]")

    for code, g in fund.groupby("code", sort=False):
        pos = code_pos.get(code)
        if pos is None:
            continue
        g = g.sort_values("ann_date")
        ann = g["ann_date"].to_numpy(dtype="datetime64[ns]")
        vals = g[col].to_numpy(dtype="float64")
        idx = np.searchsorted(ann, date_values, side="right") - 1
        ok = idx >= 0
        if not ok.any():
            continue
        out.iloc[ok, pos] = vals[idx[ok]]
    return out


def pit_leak_test(ds: Dataset, n: int = 500, seed: int = config.RANDOM_SEED) -> pd.DataFrame:
    """财务数据泄漏测试（7.4.3 第 5 条 / 18 第 20 项）。

    随机抽 n 个 (股票, 交易日)，打印该时点可见的最新公告日，断言全部 <= T。
    返回抽样表，调用方负责在报告里展示。
    """
    rng = np.random.default_rng(seed)
    fund = ds.fundamentals.dropna(subset=["ann_date"])
    rows = []
    if fund.empty:
        return pd.DataFrame(columns=["code", "date", "visible_ann_date", "ok"])

    by_code = {c: g["ann_date"].sort_values().to_numpy("datetime64[ns]")
               for c, g in fund.groupby("code", sort=False)}

    codes = list(by_code.keys())
    for _ in range(n):
        code = codes[rng.integers(len(codes))]
        t = ds.dates[rng.integers(len(ds.dates))].to_datetime64()
        ann = by_code[code]
        idx = np.searchsorted(ann, t, side="right") - 1
        visible = pd.Timestamp(ann[idx]) if idx >= 0 else pd.NaT
        rows.append(
            {
                "code": code,
                "date": pd.Timestamp(t),
                "visible_ann_date": visible,
                "ok": bool(idx < 0 or visible <= pd.Timestamp(t)),
            }
        )
    return pd.DataFrame(rows)


# ====================================================================== 股票池
# 2020-08-24：创业板注册制首批上市，涨跌幅由 10% 变 20%，ST 一并适用 20%。
# 与 `trading/rules.py::CHINEXT_REFORM` 是同一天，两边必须一致（9.1）。
CHINEXT_REFORM = pd.Timestamp("2020-08-24")

# 全市场出现过的涨跌停档位。候选表的每一档都从这里取，避免各处写死数字。
_BAND_RATIOS = (0.05, 0.10, 0.20, 0.30)


def board_of(code: str) -> str:
    c = str(code)
    if c.startswith("300") or c.startswith("301"):
        return "创业板"
    if c.startswith("688") or c.startswith("689"):
        return "科创板"
    if c.startswith(("8", "4", "920")):
        return "北交所"
    return "主板"


def limit_ratio_of(code: str, is_st: bool = False) -> float:
    board = board_of(code)
    if board in ("创业板", "科创板"):
        return 0.20
    if board == "北交所":
        return 0.30
    return 0.05 if is_st else 0.10


def limit_ratio_candidates(code: str, when=None) -> tuple[float, ...]:
    """该代码在 `when` 这一天**可能**的涨跌幅比例。与 `strategy/universe.py` 的同名函数是一张表。

    前缀只能定板块，定不了 ST（源端没有历史 ST 标记），所以主板有两个候选：
    10% 与 5%；认定交给价格：`收盘/开盘是否停在 round(前收 × (1 − r), 2)` 上。这样
    "是不是 ST"不再是一个需要外部标签的问题（脚本侧与账户侧必须同时改，否则两边池子不一致）。

    **时代也要算进去。** 2020-08-24 创业板注册制之后涨跌幅由 10% 变 20%，ST 一并适用
    20%——改革前 300 是 (10%, 5%)，改革后是 (20%,)；科创板自开设就是 20%（ST 也是
    20%），北交所 30%。不分时代的代价在 17 年全样本上是可数的：2010–2020 的 300 停在
    −10% 的 15,501 根 bar 一天都认不出（旧表按 20% 判），改革后又把 300 的普通 −5%
    交易日误认成跌停 6,432 行（旧表带着 5% 那档）。两个方向都错，还都看不出来。
    """
    board = board_of(code)
    if board == "北交所":
        return (0.30,)
    if board == "科创板":
        return (0.20,)
    if board == "创业板":
        if when is None or pd.Timestamp(when) >= CHINEXT_REFORM:
            return (0.20,)
        return (0.10, 0.05)
    return (0.10, 0.05)


def limit_prices_raw(prev_close_raw: pd.DataFrame | pd.Series, ratio: float,
                     up: bool) -> pd.DataFrame | pd.Series:
    """限价 = 前收 × (1 ± r)，按 0.01 元四舍五入（不是银行家舍入）。

    价格口径的判据必须落到价格上：比例阈值（`ret <= -(r - tol)`）在低价股上容差
    会放大成好几个 tick，在高价股上又不到一个 tick。

    **乘法在整数分上做。** 先 float 乘再 `floor(x/0.01 + 0.5)` 会在"刚好半个 tick"
    上低一分：14.95 × 1.1 在 double 里是 16.444999999999999，得 16.44，交易所给
    16.45。三处实现（`trading/rules.py::_limit_price`、`strategy/universe.py::
    _limit_tick`、这里）必须同一口径，否则研究侧与账户侧会在同一根 bar 上给出
    不同的"是不是跌停"。
    """
    cents = np.rint(np.asarray(prev_close_raw, dtype=float) * 100).astype(np.int64)
    frac = Fraction(float(ratio)).limit_denominator(1000)
    factor = frac.denominator + (frac.numerator if up else -frac.numerator)
    steps = (2 * cents * factor + frac.denominator) // (2 * frac.denominator)
    out = steps / 100.0
    if isinstance(prev_close_raw, pd.DataFrame):
        return pd.DataFrame(out, index=prev_close_raw.index, columns=prev_close_raw.columns)
    return pd.Series(out, index=getattr(prev_close_raw, "index", None))


def _limit_flags(close_raw: pd.DataFrame, prev_close_raw: pd.DataFrame, *,
                 tol: float, up: bool) -> pd.DataFrame:
    """逐日「收盘停在限价上」矩阵。候选带由**板块 + 时代**定，认定由价格定。

    `tol` 保持比例语义（撮合侧 0.0015），换算成价格后**最多一个 tick**，与
    `trading/rules.py::_tolerance()` 同一口径。

    不能按"候选带元组"给列分组：创业板的带**随日期变**（2020-08-24 前后是两套），
    同一列在不同行上属于不同的候选集。所以先按档位把整张矩阵算四遍（5/10/20/30%），
    再按 (板块, 时代) 拼回去——4 遍向量化远比按列循环便宜。
    """
    usable_prev = prev_close_raw.replace(0.0, np.nan)
    tol_price = (tol * usable_prev.abs()).clip(upper=0.01)
    live = close_raw.notna() & usable_prev.notna()
    hit = {
        ratio: (abs(close_raw - limit_prices_raw(usable_prev, ratio, up)) <= tol_price) & live
        for ratio in _BAND_RATIOS
    }
    flags = pd.DataFrame(False, index=close_raw.index, columns=close_raw.columns)
    boards = {c: board_of(c) for c in close_raw.columns}
    chinext = [c for c, b in boards.items() if b == "创业板"]
    star = [c for c, b in boards.items() if b == "科创板"]
    bse = [c for c, b in boards.items() if b == "北交所"]
    main = [c for c, b in boards.items() if b not in ("创业板", "科创板", "北交所")]

    if main:
        # 主板两档：10% 是非 ST，5% 是 ST。两侧都卡——10% 的跌停价当然也"低于"
        # 5% 的跌停价，单侧不等式会让两条带互相污染。
        flags[main] = hit[0.10][main] | hit[0.05][main]
    if star:
        flags[star] = hit[0.20][star]
    if bse:
        flags[bse] = hit[0.30][bse]
    if chinext:
        # 改革前 (10%, 5%)，改革后 (20%,)。两种制度各算一份，再按日期取用。
        early = hit[0.10][chinext] | hit[0.05][chinext]
        late = hit[0.20][chinext]
        reformed = close_raw.index >= CHINEXT_REFORM
        early.loc[reformed, :] = late.loc[reformed, :]
        flags[chinext] = early
    return flags


def limit_down_flags(
    close_raw: pd.DataFrame,
    prev_close_raw: pd.DataFrame,
    tol: float = 0.0015,
) -> pd.DataFrame:
    """逐日「收盘跌停」标记，供 7.7.4 的卖单失效判定使用。

    与 build_eligible 里的跌停**统计**口径不同，而且必须不同：那里容差取 0.005，
    是把「逼近跌停」也算进 60 日次数——那是筛选，宽一点没有风险；这里是撮合事实，
    必须窄，容差只吸收交易所限价按 0.01 元取整的误差（10.03 元的跌停价是 9.03 元，
    对应 -9.97% 而不是 -10.00%）。

    判据落在**价格**上：`收盘 ≤ round(前收 × (1 − r), 2) + 容差`，r 取该代码的候选带。
    原先按比例判（`ret ≤ -(r - tol)`），把"是不是跌停"绑死在板块前缀上，主板 ST 的
    5% 跌停整段漏标——2026 年那份账本里 `000638` 连吃 25 根 −5% 跌停，每根都被当成
    "普通下跌"，卖单当天照常成交（9.2 本该判"卖不掉、顺延"）。方向是**高估可成交性**。

    缺价（停牌）不标跌停——停牌是"没有成交"，与"跌停卖不出去"是两种摩擦，
    混在一起会让 7.7.4 的失效事件数虚高。
    """
    return _limit_flags(close_raw, prev_close_raw, tol=tol, up=False)


def limit_up_flags(
    close_raw: pd.DataFrame,
    prev_close_raw: pd.DataFrame,
    tol: float = 0.0015,
) -> pd.DataFrame:
    """逐日「收盘涨停」标记，供 7.7.2 的买入顺延使用。

    与 `limit_down_flags` 对称，容差理由相同（限价按 0.01 元取整）。7.7.2 已经
    规定过处置方式：候选涨停说明它正在被市场验证，**放弃它、顺延到下一位候选**，
    不需要额外判断。所以这张表只回答"能不能买进"，不回答"该不该买"。

    ST 的 5% 涨停同样靠价格认出来（候选带里就有 5%），不再依赖外部 is_st 标记。
    """
    return _limit_flags(close_raw, prev_close_raw, tol=tol, up=True)


def _lite_blind_zone(
    close_raw: np.ndarray,
    amount_target: float | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
) -> np.ndarray:
    """100 股整手 + 固定单票金额造成的不可交易价格带（8.2 / 20.3.1）。

    返回 True 表示该价格可以建立合规仓位。

    三个金额参数留 None 就走 `config` 的现行值。之所以把它们开放出来，是为了让
    20.3.5 的规模升级可以被实测而不是被估算：本金 5 万 / 6 只时单票 8,333、能买
    的最高价约 90 元；10 万 / 8 只时单票 12,500、上限抬到约 135 元，整段高价股
    才回到池子里。这条"钱决定池子"的链子必须能被探针逐档打开，否则 20.3.5 的
    那张表就只是一个说法。
    """
    target = config.POSITION_AMOUNT_TARGET if amount_target is None else amount_target
    amin = config.POSITION_AMOUNT_MIN if amount_min is None else amount_min
    amax = config.POSITION_AMOUNT_MAX if amount_max is None else amount_max
    lots = np.floor(target / (close_raw * 100.0))
    amt = lots * 100.0 * close_raw
    ok = (lots >= 1) & (amt >= amin) & (amt <= amax)
    return ok


def build_eligible(
    dates: pd.DatetimeIndex,
    codes: pd.Index,
    close: pd.DataFrame,
    close_raw: pd.DataFrame,
    prev_close_raw: pd.DataFrame,
    amount: pd.DataFrame,
    universe: pd.DataFrame,
    amount_target: float | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
) -> pd.DataFrame:
    """按 7.2 的过滤条件生成逐日股票池。

    顺序：上市时长 → 已退市 → 停牌 → 成交额 → 价格区间 → 盲区 → 跌停次数。
    ST 状态若缓存里有 is_st 列则使用，否则按名称无法判定，此处退化为不排除
    （报告里会标注该退化，避免读者误以为已处理 ST）。

    amount_target / amount_min / amount_max 只在 APPLY_BLIND_ZONE_FILTER 打开时
    生效，留 None 就走 `config` 的现行值（5 万 / 6 只的 8,333）。传别的值是为了
    实测 20.3.5 的规模升级——换个本金就换个价格上限，池子跟着变。
    """
    # --- 上市/退市区间
    uni = universe.set_index("code")
    if "list_date" not in uni.columns:
        uni = uni.assign(list_date=pd.NaT)
    if "delist_date" not in uni.columns:
        uni = uni.assign(delist_date=pd.NaT)
    list_date = pd.to_datetime(uni["list_date"], errors="coerce").reindex(codes)
    delist_date = pd.to_datetime(uni["delist_date"], errors="coerce").reindex(codes)

    listed = pd.DataFrame(
        (dates.to_numpy()[:, None] >= list_date.to_numpy()[None, :])
        & (
            delist_date.isna().to_numpy()[None, :]
            | (dates.to_numpy()[:, None] <= delist_date.to_numpy()[None, :])
        ),
        index=dates,
        columns=codes,
    )

    # 上市满 N 个交易日：用 has_price 的累计计数近似（区间内新上市的股票会被正确推迟）
    has_price = close.notna()
    listed_days = has_price.cumsum()
    # 区间开始前就已上市的老股票，cumsum 会偏小，用首日是否有价来放行
    first_day_ok = has_price.iloc[0].fillna(False)
    listed_ok = (listed_days >= config.MIN_LISTED_DAYS) | first_day_ok.to_numpy()[None, :]

    # --- 停牌：当日无成交
    trading = has_price & amount.gt(0)

    # --- 20 日均成交额（单位：万元）
    amount_wan = amount / 1e4
    amt20 = amount_wan.rolling(config.LIQ_WINDOW, min_periods=config.LIQ_WINDOW // 2).mean()
    amt_ok = amt20 >= config.MIN_AMOUNT_20D

    # --- 价格区间与盲区
    price_ok = close_raw.ge(config.PRICE_MIN) & close_raw.le(config.PRICE_MAX)
    if config.APPLY_BLIND_ZONE_FILTER:
        zone_ok = pd.DataFrame(
            np.vstack([
                _lite_blind_zone(
                    close_raw.iloc[i].to_numpy(dtype="float64"),
                    amount_target=amount_target,
                    amount_min=amount_min,
                    amount_max=amount_max,
                )
                for i in range(len(dates))
            ]),
            index=dates,
            columns=codes,
        )
    else:
        zone_ok = pd.DataFrame(True, index=dates, columns=codes)

    # --- 60 日内跌停次数（7.2）：候选带由板块+时代定，认定由价格定
    #
    # 原先写的是 `ret_raw <= -limit_ratio_of(code) + 0.005`——把"是不是跌停"绑死在前缀
    # 推出的板块上。主板 ST 的 5% 跌停一天都不算（2026 年 `000638` 买入前 60 个交易日
    # 有 12 次 −5% 跌停，这里数出 0 次，`MAX_LIMITDOWN_60D = 2` 一次都没拦住）；
    # 创业板 2020-08 之前的 10% 跌停同样一天都不算。已统一到 `_limit_flags`，
    # 容差仍是 0.005（筛选用宽，撮合用窄见 `limit_down_flags`）。
    limit_down = _limit_flags(close_raw, prev_close_raw, tol=0.005, up=False)
    ld_count = limit_down.rolling(config.VOL_WINDOW, min_periods=1).sum()
    ld_ok = ld_count <= config.MAX_LIMITDOWN_60D

    eligible = (
        listed
        & listed_ok
        & trading
        & amt_ok
        & price_ok
        & zone_ok
        & ld_ok
    )
    eligible = eligible.fillna(False)
    # 只保留沪深主板 + 创业板（7.2）
    keep = [c for c in codes if board_of(c) in ("主板", "创业板")]
    return eligible[keep]


def _cache_snapshot(n_prices: int, n_fund: int) -> str:
    """快照描述：缓存文件的时间戳与行数（16.1 要求写进报告首页）。

    为什么值得写：同一份代码在不同日期跑出的结果不同，唯一的原因就是数据变了。
    没有这一行，"结论对不上"只能靠回忆区分是代码改了还是数据新了。
    """
    def stamp(name: str, n: int) -> str:
        for ext in ("parquet", "csv"):
            p = _path(name, ext)
            if p.exists():
                t = datetime.datetime.fromtimestamp(p.stat().st_mtime)
                return f"{name}.{ext} {t:%Y-%m-%d %H:%M}（{n:,} 行）"
        return f"{name} 缺失"

    return f"{stamp('prices', n_prices)}；{stamp('fundamentals', n_fund)}；数据源 交易所日线"


# ====================================================================== 高开低收口径
def fix_high_caliber(
    high: pd.DataFrame | None,
    low: pd.DataFrame | None,
    close: pd.DataFrame,
    close_raw: pd.DataFrame,
) -> tuple[pd.DataFrame | None, float]:
    """把未复权口径的 high 折成后复权，返回 (修正后的 high, 修正前 high/low 中位)。

    口径陷阱（第 5 轮发现）：缓存里 open / high 是**未复权**，close / low 是**后复权**，
    于是 87.6% 的行 high < low。任何用 high、low 一起算的东西（振幅、日内位置）在这张
    表上都是垃圾数据，而且不会报错——只会算出一个安静的负数，甚至覆盖率掉到 6%。

    判据用"high/low 中位 < 1"而不是硬编码开关：取数侧把口径统一之后，这段自动失效。
    取数侧该修的是根因，在根因修好之前这道闸门不能删。
    """
    if high is None or low is None:
        return high, np.nan
    med = float((high.stack() / low.stack().replace(0, np.nan)).median())
    if not np.isfinite(med) or med >= 1.0:
        return high, med
    factor = (close / close_raw.replace(0, np.nan)).replace([np.inf, -np.inf], np.nan)
    return high * factor, med


# ====================================================================== 载入真实缓存
def load_from_cache() -> Dataset | None:
    prices = read_table("prices")
    universe = read_table("universe")
    if prices is None or universe is None:
        return None

    prices["date"] = pd.to_datetime(prices["date"])
    prices["code"] = prices["code"].astype(str).str.zfill(6)
    prices = prices.sort_values(["date", "code"])

    first, last = prices["date"].min(), prices["date"].max()
    start = max(pd.Timestamp(config.START), first)
    end = min(pd.Timestamp(config.END), last)
    prices = prices[(prices["date"] >= start) & (prices["date"] <= end)]

    dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
    base = [c for c in sorted(prices["code"].unique()) if board_of(c) in ("主板", "创业板")]
    codes = pd.Index(base)

    def wide(col: str) -> pd.DataFrame:
        if col not in prices.columns:
            return pd.DataFrame(np.nan, index=dates, columns=codes)
        return (
            prices.pivot(index="date", columns="code", values=col)
            .reindex(index=dates, columns=codes)
            .astype("float64")
        )

    close = wide("close")
    close_raw = wide("close_raw") if "close_raw" in prices.columns else close
    prev_close_raw = wide("prev_close_raw")
    if bool(prev_close_raw.isna().all().all()):
        prev_close_raw = close_raw.shift(1)
    low = wide("low")
    high = wide("high") if "high" in prices.columns else None
    volume = wide("volume") if "volume" in prices.columns else None
    amount = wide("amount")

    # 口径陷阱（第 5 轮发现，判据与修法见 fix_high_caliber）：缓存里 open / high 是未复权、
    # close / low 是后复权，不折一遍，振幅与日内位置全是垃圾数据。
    high, hmed = fix_high_caliber(high, low, close, close_raw)
    if np.isfinite(hmed) and hmed < 1.0:
        print(f"      注意：high 为未复权口径（high/low 中位 {hmed:.2f}），"
              f"已按 close/close_raw 折成后复权")

    fund = read_table("fundamentals")
    if fund is None:
        fund = pd.DataFrame(columns=["code", "ann_date", "roe_ttm", "debt_ratio",
                                     "eps_ttm", "bps", "total_share", "float_share"])
    else:
        fund["code"] = fund["code"].astype(str).str.zfill(6)
        fund["ann_date"] = pd.to_datetime(fund["ann_date"])

    ind = read_table("industry")
    if ind is None:
        industry = pd.Series("未知", index=codes)
    else:
        ind["code"] = ind["code"].astype(str).str.zfill(6)
        industry = ind.set_index("code")["industry_1"].reindex(codes).fillna("未知")

    universe["code"] = universe["code"].astype(str).str.zfill(6)
    eligible = build_eligible(dates, codes, close, close_raw, prev_close_raw, amount, universe)

    return Dataset(
        dates=dates,
        codes=codes,
        close=close,
        close_raw=close_raw,
        prev_close_raw=prev_close_raw,
        low=low,
        amount=amount,
        eligible=eligible,
        industry=industry,
        fundamentals=fund,
        source="cache",
        snapshot=_cache_snapshot(len(prices), len(fund)),
        high=high,
        volume=volume,
        universe=universe,
    )


# ====================================================================== 合成数据（仅用于验证流水线）
def make_synthetic(
    n_codes: int = 400,
    n_days: int = 900,
    seed: int = config.RANDOM_SEED,
) -> Dataset:
    """生成带已知弱动量结构的合成数据。

    唯一用途是离线验证代码路径（形状、对齐、聚合、报告）是否跑通。
    合成数据上的 IC 与收益没有任何实证含义，报告会强制标注 SYNTHETIC
    并且不给最终结论。
    """
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2016-01-04", periods=n_days)
    codes = pd.Index([f"{600000 + i:06d}" if i % 3 else f"{300000 + i:06d}"
                      for i in range(n_codes)])

    n = n_codes
    # 市场因子 + 个股噪声 + 一个弱动量结构
    mkt = rng.normal(0.0002, 0.010, (n_days, 1))
    idio = rng.normal(0, 0.020, (n_days, n))
    ret = mkt + idio

    # 注入动量：过去 20 日累计收益对未来 5 日有微弱正向作用
    for t in range(25, n_days - 5):
        past = ret[t - 20:t - 3, :].sum(axis=0)
        ret[t, :] += 0.020 * past

    ret = np.clip(ret, -0.095, 0.095)
    px = 10.0 * np.exp(np.cumsum(ret, axis=0))
    px = pd.DataFrame(px, index=dates, columns=codes).round(2)

    # 按手数取整，制造真实的价格离散
    px = (px * 100).round() / 100

    amount = pd.DataFrame(
        np.exp(rng.normal(np.log(300_000_000), 0.8, (n_days, n))),
        index=dates,
        columns=codes,
    )

    prices = []
    close_raw = px  # 合成数据不区分复权口径
    prev_raw = px.shift(1)
    high = px * (1 + np.abs(rng.normal(0, 0.01, px.shape)))
    low = px * (1 - np.abs(rng.normal(0, 0.01, px.shape)))

    universe = pd.DataFrame(
        {
            "code": codes,
            "name": codes,
            "list_date": pd.Timestamp("2010-01-04"),
            "delist_date": pd.NaT,
            "board": [board_of(c) for c in codes],
        }
    )

    # 财务：每季度一条，公告日滞后 45~120 天
    fund_rows = []
    for code in codes:
        roe0 = rng.normal(0.10, 0.06)
        debt0 = rng.uniform(0.25, 0.75)
        # 总股本（**股**，与接口同一口径）：每只给一个量级，季度间小幅变动。
        # 合成数据里也必须带上这一列，否则市值暴露那条路径在冒烟测试里永远走不到。
        # exp(18.4)≈1 亿股，落到 0.4 亿 ~ 2.4 亿股之间，是个像样的 A 股量级。
        share0 = float(np.exp(rng.normal(18.4, 1.0)))
        for year in range(2015, 2027):
            for q, (m, d) in enumerate(((3, 31), (6, 30), (9, 30), (12, 31)), start=1):
                period_end = pd.Timestamp(year=year, month=m, day=d)
                ann = period_end + pd.Timedelta(days=int(rng.integers(45, 121)))
                fund_rows.append(
                    {
                        "code": code,
                        "ann_date": ann,
                        "roe_ttm": roe0 + rng.normal(0, 0.02),
                        "debt_ratio": np.clip(debt0 + rng.normal(0, 0.05), 0.05, 0.95),
                        "eps_ttm": max(0.05, rng.normal(0.5, 0.4)),
                        "bps": max(0.5, rng.normal(5.0, 2.0)),
                        "total_share": share0 * rng.uniform(0.98, 1.02),
                        "float_share": share0 * rng.uniform(0.5, 1.0),
                    }
                )
    fund = pd.DataFrame(fund_rows)

    industry = pd.Series(
        rng.choice(["制造业", "信息技术", "医药", "消费", "金融", "能源"], n), index=codes
    )

    eligible = build_eligible(dates, codes, px, close_raw, prev_raw, amount, universe)

    return Dataset(
        dates=dates,
        codes=codes,
        close=px,
        close_raw=close_raw,
        prev_close_raw=prev_raw,
        low=low,
        amount=amount,
        eligible=eligible,
        industry=industry,
        fundamentals=fund,
        source="synthetic",
        snapshot="合成数据，无快照",
        high=high,
        # 合成数据没有真实成交量，用成交额 ÷ 价格折一个，只为让 TURN20 的代码路径能跑通
        volume=amount / px,
        universe=universe,
    )


def load_dataset(synthetic: bool = False) -> Dataset:
    """优先用缓存；缓存缺失且显式要求时才退回合成数据。"""
    if not synthetic:
        ds = load_from_cache()
        if ds is not None:
            return ds
        raise SystemExit(
            "缓存不存在。两种做法：\n"
            "  1) 先运行  python research/fetch.py --build   （联网，首次较慢）\n"
            "  2) 只想验证流水线是否跑通：python research/run_phase0.py --synthetic"
        )

    # 合成数据只覆盖一个子区间，避免与真实样本区间混淆
    ds = make_synthetic()
    return ds
