# Copyright https://aquantai.hongsu.top/

"""Clock 的三条不变量：时区、单调、非交易日拒绝。

这三条之所以值得单独立文件测，是因为它们各自对应一类**不会报错**的错：
时钟跑在本地时区 → 跨夜的任务排早/排晚一天；时钟能倒流 → 同一段行情走两遍；
跳到非交易日 → 用不存在的价格撮合。三种都不会抛异常，只会让结果变好看。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from core.clock import Clock, ClockError


def test_live_clock_is_tz_aware_and_in_shanghai(calendar):
    clock = Clock.live()
    now = clock.now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(hours=8)
    assert clock.today() == now.date()
    # 两次取时之间必然有间隔：Windows 的 `datetime.now()` 跟着系统时钟滴答走（约 15.6ms），
    # 两次调用通常落在同一格，偶尔跨格——2026-11-19 21:53:00.980 就真栽在这里，
    # 拿恒等比较会把一次正常取时判成失败。这条不变量是“同一天、差不到 2 秒”。
    assert abs((clock.as_of() - now).total_seconds()) < 2


def test_live_clock_refuses_manual_advance(calendar):
    clock = Clock.live()
    with pytest.raises(ClockError):
        clock.advance_to(date.today())
    with pytest.raises(ClockError):
        clock.step()


def test_backtest_clock_starts_unadvanced(calendar):
    clock = Clock.backtest(calendar)
    with pytest.raises(ClockError):
        clock.today()
    assert clock.session_index == -1
    assert clock.next_session() == calendar[0]


def test_backtest_clock_now_is_close_time(calendar):
    clock = Clock.backtest(calendar)
    clock.advance_to(calendar[0])
    now = clock.now()
    assert now.date() == calendar[0]
    assert (now.hour, now.minute) == (15, 0)
    # 回测时钟的"现在"就是收盘后，所以 is_after_close 必须为真——
    # 若为假，说明撮合会以为还没收盘，T+1 判定就会错一天。
    assert clock.is_after_close()


def test_backtest_clock_cannot_go_backwards(calendar):
    clock = Clock.backtest(calendar)
    clock.advance_to(calendar[2])
    with pytest.raises(ClockError):
        clock.advance_to(calendar[1])
    # 推进到同一天是允许的（幂等），否则按日重跑会很别扭
    assert clock.advance_to(calendar[2]) == calendar[2]


def test_backtest_clock_rejects_non_trading_day(calendar):
    clock = Clock.backtest(calendar)
    with pytest.raises(ClockError):
        clock.advance_to(date(2020, 1, 4))  # 周六，不在日历里


def test_step_walks_the_calendar_and_stops(calendar):
    clock = Clock.backtest(calendar)
    seen = []
    while clock.step():
        seen.append(clock.today())
    assert seen == calendar
    assert clock.next_session() is None


def test_session_at_or_before_snaps_back(calendar):
    clock = Clock.backtest(calendar)
    assert clock.session_at_or_before(date(2020, 1, 5)) == date(2020, 1, 3)   # 周日 → 周五
    assert clock.session_at_or_before(date(2020, 1, 6)) == date(2020, 1, 6)   # 交易日不动
    assert clock.session_at_or_before(date(2019, 12, 31)) is None              # 样本之前


def test_sessions_between_is_inclusive(calendar):
    clock = Clock.backtest(calendar)
    window = clock.sessions_between("2020-01-03", "2020-01-07")
    assert list(window) == [date(2020, 1, 3), date(2020, 1, 6), date(2020, 1, 7)]


def test_backtest_clock_needs_a_calendar():
    with pytest.raises(ClockError):
        Clock.backtest([])


def test_unknown_mode_and_missing_tzdata(calendar):
    with pytest.raises(ClockError):
        Clock("intraday")
    with pytest.raises(ClockError):
        Clock("live", tz="Mars/Olympus")


def test_repr_shows_position(calendar):
    clock = Clock.backtest(calendar)
    assert "未推进" in repr(clock)
    clock.step()
    assert "2020-01-02" in repr(clock)
    assert isinstance(clock.now(), datetime)
