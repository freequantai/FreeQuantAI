# Copyright https://aquantai.hongsu.top/

"""Clock：系统里"现在"的唯一来源（2.2）。

两条规矩，违反任何一条都会让回测与实盘分叉：

1. **策略、风控、撮合一律通过 Clock 取时间，禁止直接调 `datetime.now()`。**
   直接调系统时间的代码在回测里会拿到"今天"，于是 2015 年的调仓用了 2026 年的
   日期去查数据——这类错误不会报错，只会让结果变好看。
2. **回测时钟只能前进，不能后退。** 后退意味着同一段行情被走了两遍，任何
   净值曲线都会失真。

回测模式下"现在"取当天收盘（10.3：T 日收盘后产生信号，T+1 按开盘价成交），
所以 `now()` 返回的是 `day 15:00`，不是 `day 00:00`——持仓判断、涨跌停标记、
当日净值都在收盘时点结算。
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, time
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["ClockError", "Clock"]


class ClockError(RuntimeError):
    """时钟被非法推进（倒流、跳到非交易日、在实盘模式下手工推进）。"""


class Clock:
    """模拟时钟。

    两种模式：
        backtest  由数据事件推进（`advance_to` / `step`），只能前进
        live      取系统时间，统一为交易所时区；不允许手工推进
    """

    BACKTEST = "backtest"
    LIVE = "live"

    def __init__(
        self,
        mode: str,
        calendar: Iterable[date | str | datetime] | None = None,
        tz: str = "Asia/Shanghai",
        close_time: time = time(15, 0),
        open_time: time = time(9, 30),
    ) -> None:
        if mode not in (self.BACKTEST, self.LIVE):
            raise ClockError(f"未知的时钟模式：{mode!r}")
        try:
            self._tz = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:  # Windows 缺 tzdata 时会到这里
            raise ClockError(f"时区 {tz!r} 无法解析，检查 requirements.txt 里的 tzdata") from exc
        self.mode = mode
        self.tz_name = tz
        self.close_time = close_time
        self.open_time = open_time

        self._calendar: tuple[date, ...] = ()
        self._idx = -1
        self._current: date | None = None
        if mode == self.BACKTEST:
            days = sorted({_as_date(x) for x in (calendar or ())})
            if not days:
                raise ClockError("回测时钟必须给出交易日历，否则无从推进")
            self._calendar = tuple(days)

    # ------------------------------------------------------------ 构造
    @classmethod
    def live(cls, tz: str = "Asia/Shanghai", close_time: time = time(15, 0),
             open_time: time = time(9, 30)) -> "Clock":
        return cls(cls.LIVE, tz=tz, close_time=close_time, open_time=open_time)

    @classmethod
    def backtest(cls, calendar: Iterable[date | str | datetime], tz: str = "Asia/Shanghai",
                 close_time: time = time(15, 0), open_time: time = time(9, 30)) -> "Clock":
        return cls(cls.BACKTEST, calendar=calendar, tz=tz, close_time=close_time,
                   open_time=open_time)

    # ------------------------------------------------------------ 状态
    @property
    def is_backtest(self) -> bool:
        return self.mode == self.BACKTEST

    @property
    def tz(self) -> ZoneInfo:
        return self._tz

    @property
    def sessions(self) -> tuple[date, ...]:
        return self._calendar

    @property
    def session_index(self) -> int:
        return self._idx

    @property
    def has_next(self) -> bool:
        return self._idx + 1 < len(self._calendar)

    # ------------------------------------------------------------ 取时间
    def now(self) -> datetime:
        """当前时点（带时区）。回测模式返回当日收盘，实盘模式取系统时间。"""
        if self.is_backtest:
            return datetime.combine(self.today(), self.close_time, tzinfo=self._tz)
        return datetime.now(self._tz)

    def today(self) -> date:
        """当前交易日（自然日口径）。"""
        if self.is_backtest:
            if self._current is None:
                raise ClockError("回测时钟尚未推进；先 advance_to() 或 step()")
            return self._current
        return self.now().date()

    def is_after_close(self) -> bool:
        """是否已过收盘时点。实盘模式下 15:00 之后才算"今日已收盘"。"""
        return self.now().timetz() >= self.close_time.replace(tzinfo=self._tz)

    # ------------------------------------------------------------ 推进
    def advance_to(self, day: date | str | datetime) -> date:
        """推进到指定交易日（含首日）。倒流或非交易日一律拒绝。"""
        if not self.is_backtest:
            raise ClockError("实盘时钟由系统时间推进，不能手工 advance_to()")
        target = _as_date(day)
        if target not in self._calendar:
            raise ClockError(f"{target} 不是交易日；回测只能推进到交易日历上的日子")
        if self._current is not None and target < self._current:
            raise ClockError(f"时钟不能倒流：当前 {self._current}，试图回到 {target}")
        self._idx = self._calendar.index(target)
        self._current = target
        return target

    def step(self) -> bool:
        """前进到下一个交易日；已是最后一天则返回 False。"""
        if not self.is_backtest:
            raise ClockError("实盘时钟由系统时间推进，不能手工 step()")
        if not self.has_next:
            return False
        self._idx += 1
        self._current = self._calendar[self._idx]
        return True

    # ------------------------------------------------------------ 交易日历查询
    def next_session(self) -> date | None:
        """下一个交易日；回测到最后一天时返回 None。实盘模式下返回 None。"""
        if not self.is_backtest:
            return None
        return self._calendar[self._idx + 1] if self.has_next else None

    def session_at_or_before(self, day: date | str | datetime) -> date | None:
        """≤ day 的最近一个交易日。用于 T+1、停牌复牌这类"往前找一天"的场景。"""
        if not self.is_backtest:
            return _as_date(day)
        pos = bisect_right(self._calendar, _as_date(day))
        return self._calendar[pos - 1] if pos > 0 else None

    def sessions_between(self, start: date | str | datetime,
                         end: date | str | datetime) -> Sequence[date]:
        """[start, end] 之间的交易日（含两端）。"""
        if not self.is_backtest:
            raise ClockError("实盘模式没有可枚举的交易日历；请通过 DataPortal 取日历")
        lo, hi = _as_date(start), _as_date(end)
        return [d for d in self._calendar if lo <= d <= hi]

    # ------------------------------------------------------------ 杂项
    def as_of(self) -> datetime:
        """DataPortal 的 as-of 入参：与 `now()` 同一个东西，单独给个名字是为了读代码时
        一眼看出"这个变量是要交给数据层的，不是用来算日期的"。"""
        return self.now()

    def __repr__(self) -> str:  # 方便日志与报错
        if self.is_backtest:
            cur = self._current.isoformat() if self._current else "未推进"
            return f"Clock(backtest, {cur}, {self._idx + 1}/{len(self._calendar)})"
        return f"Clock(live, {self.now().isoformat(timespec='seconds')})"


def _as_date(value: date | str | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError as exc:
            raise ClockError(f"无法解析日期：{value!r}") from exc
    # pandas.Timestamp 之类的鸭子类型
    if hasattr(value, "date"):
        return value.date()
    raise ClockError(f"无法解析日期：{value!r}（类型 {type(value).__name__}）")
