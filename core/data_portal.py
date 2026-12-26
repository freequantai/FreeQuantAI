# Copyright https://aquantai.hongsu.top/

"""DataPortal：系统的唯一数据入口（2.2）。

为什么必须只有这一个入口：未来函数是这类系统里**唯一不会报错**的错误。用 2026 年
的财报去解释 2020 年的仓位，回测照样跑完、净值照样好看，只有实盘会告诉你答案。
所以把"as-of 过滤"集中到一个类里，其他地方一律不许碰 parquet（第十五章也这么要求）。

三条硬规矩：

1. **每次读取都必须传 `as_of`**（关键字参数，忘了传直接 TypeError）。
2. **请求的窗口超出 as-of 一律抛 `LookaheadError`**，不是悄悄截断。截断会让
   "策略想读到未来、被拦住了"变成"策略读到了它以为是未来的数据"，前者能救，
   后者救不了。
3. **股票池按上市/退市区间判定**，不用最新快照回溯——那是幸存者偏差（6.6）。

关于行业分类（11.10）：parquet 里只有"当前一份快照"，没有生效区间，所以
`industry(as_of)` 走数据库的 `industry_map` 表（有 `valid_from` / `valid_to`）。
快照没导入时它**抛错而不是退回静态映射**——静态映射在历史回测里等于用今天的
行业分类去解释十年前的持仓，而行业分类是会变的。
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Sequence

import pandas as pd

from data.cache import CacheError, FrameStore, ParquetStore

__all__ = ["DataPortalError", "LookaheadError", "AsOfUnavailable", "DataPortal"]

# bars() 允许挑的列。close 是后复权，close_raw 是原始价（涨跌停要用原始价算），
# 两者不能混用——6.1.1 第 5 条记录过这个口径，混用会让涨跌停判定整体失效。
PRICE_FIELDS = ("open", "high", "low", "close", "close_raw", "prev_close_raw", "volume", "amount")

# 因子引擎从 11.13 读的四列。只挑这四列而不是 SELECT *：`fundamental_pit` 有
# 16 列，17 年、20 万行读进来会多占 3 倍内存，而 QLT / VAL 只用这四项。
_FUNDAMENTAL_COLUMNS = ("code", "stat_date", "ann_date", "roe_ttm", "debt_ratio",
                        "eps_ttm", "bps")


class DataPortalError(RuntimeError):
    """数据入口的通用错误（表缺失、列不全、快照未导入）。"""


class LookaheadError(DataPortalError):
    """请求的数据超出了 as-of 时点——这是未来函数，必须当场失败。"""


class AsOfUnavailable(DataPortalError):
    """这张表没有可用的 as-of 存储，只有一份静态快照。"""


class DataPortal:
    """只返回 as-of 时点及之前已经可用的数据。

    参数
    ----
    store : FrameStore | ParquetStore
        底层表存储。`FrameStore` 用于测试，`ParquetStore` 用于真实缓存。
    clock : Clock | None
        给了时钟，就可以用 `portal.now_bars()` 这类快捷方法；不给也能用，
        因为所有方法都要求显式 `as_of`。
    con : sqlite3.Connection | None
        行业分类（11.10）从数据库读，因为它需要生效区间。
    benchmark_code : str
        默认基准，门 3 判定用中证500（000905）。
    """

    def __init__(
        self,
        store: FrameStore | ParquetStore,
        clock=None,
        con: sqlite3.Connection | None = None,
        benchmark_code: str = "000905",
        tz: str = "Asia/Shanghai",
    ) -> None:
        self.store = store
        self.clock = clock
        self.con = con
        self.benchmark_code = benchmark_code
        self.tz = tz
        self.reads: Counter[str] = Counter()

    # ------------------------------------------------------------ 内部
    def _frame(self, name: str) -> pd.DataFrame:
        try:
            df = self.store.frame(name)
        except CacheError as exc:
            raise DataPortalError(str(exc)) from exc
        self.reads[name] += 1
        return df

    def _ts(self, as_of) -> pd.Timestamp:
        """把 as-of 归一成"当日零点、无时区"的时间戳。行情表都是日频、无时区。"""
        if as_of is None:
            raise LookaheadError("必须传 as_of；不知道'现在'就不能读数据（2.2）")
        ts = pd.Timestamp(as_of)
        if ts is pd.NaT:
            raise LookaheadError(f"as_of 不是合法时间：{as_of!r}")
        if ts.tzinfo is not None:
            ts = ts.tz_convert(self.tz).tz_localize(None)
        return ts.normalize()

    def _norm(self, value) -> pd.Timestamp:
        """窗口端点归一，规则与 as-of 相同（带时区的先转到交易所时区）。"""
        ts = pd.Timestamp(value)
        if ts.tzinfo is not None:
            ts = ts.tz_convert(self.tz).tz_localize(None)
        return ts.normalize()

    def _guard(self, as_of_ts: pd.Timestamp, *pairs: tuple[str, pd.Timestamp | None]) -> None:
        """任何一端越过 as_of 都算未来函数。"""
        for label, value in pairs:
            if value is not None and value > as_of_ts:
                raise LookaheadError(
                    f"请求的 {label}={value.date()} 晚于 as_of={as_of_ts.date()}："
                    "这是未来数据，拒绝返回（2.2 / 第十五章）"
                )

    def _window(
        self,
        start,
        end,
        as_of_ts: pd.Timestamp,
    ) -> tuple[pd.Timestamp | None, pd.Timestamp]:
        start_ts = None if start is None else self._norm(start)
        end_ts = as_of_ts if end is None else self._norm(end)
        self._guard(as_of_ts, ("start", start_ts), ("end", end_ts))
        if start_ts is not None and start_ts > end_ts:
            raise ValueError(f"start={start_ts.date()} 晚于 end={end_ts.date()}")
        return start_ts, end_ts

    # ------------------------------------------------------------ 交易日历
    def trading_days(self, start=None, end=None, *, as_of) -> list[date]:
        """交易日历。取行情与指数两份日期并集——只看行情会漏掉"全市场停牌"的日子，
        只看指数会漏掉指数缺年的那一段（6.1.1 第 3 条）。"""
        ts = self._ts(as_of)
        start_ts, end_ts = self._window(start, end, ts)
        dates: set[pd.Timestamp] = set()
        for name in ("prices", "index"):
            if not self.store.has(name):
                continue
            col = self._frame(name)["date"]
            col = col[col.notna() & (col <= ts)]
            dates.update(col.unique().tolist())
        if not dates:
            return []
        idx = pd.DatetimeIndex(sorted(dates))
        if start_ts is not None:
            idx = idx[idx >= start_ts]
        idx = idx[idx <= end_ts]
        return [d.date() for d in idx]

    # ------------------------------------------------------------ 行情
    def bars(
        self,
        codes: str | Sequence[str] | None = None,
        start=None,
        end=None,
        *,
        as_of,
        fields: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """日线行情（长表）。`end` 缺省就是 as-of 当天。

        返回列固定为 `date, code, close, ...`；`fields` 只决定带哪些价量列，
        `date` / `code` 一定在。
        """
        ts = self._ts(as_of)
        start_ts, end_ts = self._window(start, end, ts)
        keep = list(PRICE_FIELDS if fields is None else fields)
        unknown = [f for f in keep if f not in PRICE_FIELDS]
        if unknown:
            raise ValueError(f"未知的行情字段 {unknown}；可用 {list(PRICE_FIELDS)}")

        df = self._frame("prices")
        mask = (df["date"] <= end_ts) & df["date"].notna()
        if start_ts is not None:
            mask &= df["date"] >= start_ts
        if codes is not None:
            wanted = [codes] if isinstance(codes, str) else list(codes)
            mask &= df["code"].isin(wanted)
        out = df.loc[mask, ["date", "code", *keep]]
        return out.sort_values(["date", "code"], kind="stable").reset_index(drop=True)

    def last_bars(self, as_of, codes: Sequence[str] | None = None,
                  fields: Sequence[str] | None = None) -> pd.DataFrame:
        """as-of 当天（或之前最近一天）每个标的的最后一条行情。

        用途是"收盘后算信号"：时钟走到今天，但今天可能是停牌日，返回的是最近一条
        有成交的记录。**这里不补前值**——补了就等于把停牌当成正常交易日，
        涨跌停与 T+1 判定都会跟着错。
        """
        ts = self._ts(as_of)
        start = (ts - pd.Timedelta(days=30)).date()
        df = self.bars(codes=codes, start=start, end=ts, as_of=ts, fields=fields)
        if df.empty:
            return df
        last = df["date"].max()
        return df[df["date"] == last].reset_index(drop=True)

    # ------------------------------------------------------------ 股票池
    def listings(self) -> pd.DataFrame:
        """股票池**底表全量**（含任意时刻已退市的股票）。

        这是本类唯一一个不传 as-of 的方法，理由要写清楚：它返回的是"登记簿"，
        不是"某一天的池子"。重建历史股票池时必须看到 2015 年退市的那些票，
        否则 2010 年的池子里会凭空少掉一批——那正是 6.6 的幸存者偏差，
        只不过这次偏差发生在"重建历史"而不是"今天选股"上。

        as-of 过滤（`list_date ≤ 某日 < delist_date`）由调用方施加，
        通常是 `strategy.universe.compute_universe_history()`。**选股请用 `universe(as_of=)`。**
        """
        return self._frame("universe")

    def universe(self, *, as_of) -> pd.DataFrame:
        """as-of 当日的股票池底表（含已退市股票，6.6）。

        只做**生存判定**（上市日 ≤ as_of 且 未退市 或 退市日 > as_of），不套价格、
        流动性、板块的筛选——那些是策略层的事（7.2），混进来会让"股票池为什么少
        了两百只"无法归因。
        """
        ts = self._ts(as_of)
        u = self._frame("universe")
        listed = u["list_date"].notna() & (u["list_date"] <= ts)
        alive = u["delist_date"].isna() | (u["delist_date"] > ts)
        return u.loc[listed & alive].reset_index(drop=True)

    def universe_history(self, start=None, end=None, *, as_of,
                         only_in_universe: bool = True) -> pd.DataFrame:
        """11.9 已落库的按日股票池（`strategy.universe` 的产出），长表。

        与 `universe(as_of=)` 的区别是"事实"与"结论"：`universe()` 现算生存判定，
        这里读的是**某次按规则算完并落库的结果**（含价格带、20 日均额、板块）。
        因子引擎必须用后者——否则"股票池为什么少了两百只"永远说不清。

        读不到就抛 `AsOfUnavailable`，不退回"现算一遍"：现算要用当时那份行情缓存，
        而缓存本身会被刷新，退回现算等于让历史结论随数据更新而变。
        """
        ts = self._ts(as_of)
        start_ts, end_ts = self._window(start, end, ts)
        if self.con is None:
            raise AsOfUnavailable("DataPortal 没有数据库连接，读不到 universe_history（11.9）")
        sql = ("SELECT trade_date, code, in_universe FROM universe_history "
               "WHERE trade_date <= ?")
        params: list[object] = [end_ts.date().isoformat()]
        if start_ts is not None:
            sql += " AND trade_date >= ?"
            params.append(start_ts.date().isoformat())
        if only_in_universe:
            sql += " AND in_universe = 1"
        sql += " ORDER BY trade_date, code"
        try:
            rows = self.con.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise AsOfUnavailable(f"universe_history 不可用：{exc}") from exc
        if not rows:
            return pd.DataFrame(columns=["trade_date", "code", "in_universe"])
        frame = pd.DataFrame([tuple(r) for r in rows],
                             columns=["trade_date", "code", "in_universe"])
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        frame["code"] = frame["code"].astype(str)
        self.reads["universe_history"] += 1
        return frame

    # ------------------------------------------------------------ 财务（时点对齐）
    def _pit(self, name: str, codes: Sequence[str] | None, ts: pd.Timestamp) -> pd.DataFrame:
        df = self._frame(name)
        df = df[df["ann_date"].notna() & (df["ann_date"] <= ts)]
        if codes is not None:
            df = df[df["code"].isin(list(codes))]
        # 11.13：按 ann_date 取"已公告的最新一条"，同一 (股票, 报告期) 若有更正/重述，
        # 取 as-of 时点之前最后一版；不能按 stat_date 排序，那会把未来的重述算进来。
        df = df.sort_values(["code", "stat_date", "ann_date"], kind="stable")
        df = df.drop_duplicates(subset=["code", "stat_date"], keep="last")
        return df.reset_index(drop=True)

    def fundamentals(self, codes: Sequence[str] | str | None = None, *, as_of) -> pd.DataFrame:
        """财务指标（`ann_date ≤ as_of` 的最新一版，按报告期各留一条）。"""
        ts = self._ts(as_of)
        return self._pit("fundamentals", _as_codes(codes), ts)

    def cashflow(self, codes: Sequence[str] | str | None = None, *, as_of) -> pd.DataFrame:
        """现金流量表（同样按公告日对齐）。8.5 / 20.3.4 的应计质量用它。"""
        ts = self._ts(as_of)
        return self._pit("cashflow", _as_codes(codes), ts)

    def fundamental_versions(self, codes: Sequence[str] | str | None = None, *,
                             as_of) -> pd.DataFrame:
        """11.13 的**全版本**视图：`ann_date ≤ as_of` 的每一条公告都在，不收敛。

        与 `fundamentals()` 的区别是"决策"与"审计"：前者每个报告期只留最新一版，
        用来算当天该买谁；后者保留首发、更正、重述的全部版本，用来回答
        "2020-05-01 那天系统看到的是哪一版"。**历史重算必须用这个**——
        拿 2020-06 的更正版去算 2020-05 的决策，等于用未来数据修订历史，
        而且这种错误在结果里完全看不出来（11.13 第 3 条）。

        数据在 `fundamental_pit` 里，所以走数据库连接（与 `industry()` 同一套路）。
        """
        ts = self._ts(as_of)
        if self.con is None:
            raise AsOfUnavailable("DataPortal 没有数据库连接，读不到 fundamental_pit（11.13）")
        sql = ("SELECT code, stat_date, ann_date, roe_ttm, debt_ratio, eps_ttm, bps "
               "FROM fundamental_pit WHERE ann_date <= ?")
        params: list[object] = [ts.date().isoformat()]
        wanted = _as_codes(codes)
        if wanted is not None:
            if not wanted:
                return pd.DataFrame(columns=_FUNDAMENTAL_COLUMNS)
            sql += f" AND code IN ({','.join('?' * len(wanted))})"
            params.extend(wanted)
        sql += " ORDER BY ann_date, stat_date, code"
        try:
            rows = self.con.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise AsOfUnavailable(f"fundamental_pit 不可用：{exc}") from exc
        if not rows:
            return pd.DataFrame(columns=_FUNDAMENTAL_COLUMNS)
        frame = pd.DataFrame([tuple(r) for r in rows], columns=_FUNDAMENTAL_COLUMNS)
        for col in ("stat_date", "ann_date"):
            frame[col] = pd.to_datetime(frame[col])
        frame["code"] = frame["code"].astype(str)
        self.reads["fundamental_pit"] += 1
        return frame

    # ------------------------------------------------------------ 基准
    def benchmark(self, start=None, end=None, *, as_of, code: str | None = None) -> pd.Series:
        """基准指数收盘价（按日期索引）。默认中证500（000905，门 3 的判定基准）。"""
        ts = self._ts(as_of)
        start_ts, end_ts = self._window(start, end, ts)
        target = code or self.benchmark_code
        df = self._frame("index")
        mask = (df["code"] == target) & (df["date"] <= end_ts) & df["date"].notna()
        if start_ts is not None:
            mask &= df["date"] >= start_ts
        out = df.loc[mask, ["date", "close"]].sort_values("date", kind="stable")
        if out.empty:
            raise DataPortalError(f"基准 {target} 在 {start}~{end_ts.date()} 之间没有数据（6.1.1 第 3 条）")
        return out.set_index("date")["close"].rename(target)

    # ------------------------------------------------------------ 行业（11.10）
    def industry(self, *, as_of) -> pd.DataFrame:
        """as-of 生效的行业分类。返回 `code, industry_1, industry_2`。

        没有数据库连接、或表里没有数据时抛 `AsOfUnavailable`：这份数据**不能**
        退回 parquet 的静态快照，原因写在模块文档字符串里。
        """
        ts = self._ts(as_of)
        if self.con is None:
            raise AsOfUnavailable("DataPortal 没有数据库连接，无法按 as-of 查行业分类（11.10）")
        try:
            rows = self.con.execute(
                "SELECT code, industry_1, industry_2 FROM industry_map "
                "WHERE valid_from <= ? AND (valid_to IS NULL OR valid_to > ?) "
                "ORDER BY code",
                (ts.date().isoformat(), ts.date().isoformat()),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise AsOfUnavailable(f"industry_map 不可用：{exc}") from exc
        if not rows:
            raise AsOfUnavailable(
                "industry_map 为空；先用 database.repository.load_industry_snapshot() 导入一份快照"
            )
        return pd.DataFrame(rows, columns=["code", "industry_1", "industry_2"])

    # ------------------------------------------------------------ 诊断
    def columns(self, name: str) -> tuple[str, ...]:
        """某张表的列名。给调用方用来自查"这张表有没有 close_raw"，
        免得请求一个不存在的字段时在 `loc` 里报一个不知所云的 KeyError。"""
        return tuple(str(c) for c in self._frame(name).columns)

    def summary(self) -> dict[str, object]:
        """给 `main.py --check` 打印的一行：表、行数、读次数。"""
        names = self.store.names() if hasattr(self.store, "names") else ()
        rows = {}
        for name in names:
            if isinstance(self.store, ParquetStore):
                rows[name] = len(self.store.frame(name))
            else:
                rows[name] = None
        return {"tables": rows, "reads": dict(self.reads), "source": str(_store_path(self.store))}


def _as_codes(codes: Sequence[str] | str | None) -> Sequence[str] | None:
    if codes is None or isinstance(codes, str):
        return None if codes is None else [codes]
    return list(codes)


def _store_path(store) -> Path | str:
    return getattr(store, "dir", "<内存>")
