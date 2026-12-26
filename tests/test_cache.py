# Copyright https://aquantai.hongsu.top/

"""`data.cache.caliber_report`：启动自检里那项"行情口径"。

这一项存在的理由是 2026-11-14 那次事故：2026 段的 `open` 停在复权价、`prev_close_raw`
是原始价，执行层把 228 张买单判成"开盘涨停"，208 天回放照常收尾。所以三条测试分别钉：
混口径必须被抓到、好口径不许误报、**只坏中间某一段也必须被抓到**（这条最容易漏——
"最近 60 天"永远是好的）。
"""
from __future__ import annotations

import pandas as pd
import pytest

from data.cache import caliber_report


def _frame(days: list[str], *, factor: float = 2.0, break_days=()) -> pd.DataFrame:
    """造一张最小行情表。`factor` 是复权因子；`break_days` 里的日期只把 close/low 复权。"""
    rows = []
    for day in days:
        stamp = pd.Timestamp(day)
        broken = stamp in {pd.Timestamp(d) for d in break_days}
        for code in ("600001", "600002"):
            raw_open, raw_high, raw_low, raw_close = 10.0, 10.5, 9.5, 10.2
            rows.append({
                "date": stamp, "code": code,
                "open": raw_open if broken else raw_open * factor,
                "high": raw_high if broken else raw_high * factor,
                "low": raw_low * factor,          # low 一直是复权口径，两种情况下都一样
                "close": raw_close * factor,
                "close_raw": raw_close,
            })
    return pd.DataFrame(rows)


def _write(tmp_path, frame: pd.DataFrame):
    path = tmp_path / "prices.parquet"
    frame.to_parquet(path, index=False)
    return path


def test_mixed_caliber_is_caught(tmp_path):
    # 全部日期都是坏口径：open/high 原始价，close/low 复权价。high 只有 10.5，
    # 而 close 是 20.4——同一根 bar 里最高价低于收盘价，只可能是口径混用。
    path = _write(tmp_path, _frame(["2026-01-05", "2026-01-06", "2026-01-07"],
                                  break_days=("2026-01-05", "2026-01-06", "2026-01-07")))
    stats = caliber_report(path, days=3)

    assert stats["rows"] == 6
    assert stats["bad_share"] == pytest.approx(1.0)
    assert stats["ratio"] == pytest.approx(10.0 / 20.4, rel=1e-6)


def test_consistent_caliber_passes(tmp_path):
    # 四列一起复权（因子 2）：high 21 > close 20.4 > open 20 > low 19，三条不变量全成立。
    path = _write(tmp_path, _frame(["2026-01-05", "2026-01-06"]))
    stats = caliber_report(path, days=2)

    assert stats["bad"] == 0
    # `open/close` 不是 1——开盘价与收盘价本来就不等（这里 20 对 20.4）。判据取的是
    # "接近 1"，因为口径错了会差成两倍，不会差成 2%。
    assert stats["ratio"] == pytest.approx(20.0 / 20.4, rel=1e-9)
    assert stats["probe_rows"] == 0      # 只有两年以外的日期才进历史窗口，这里没有


def test_history_probe_catches_a_broken_middle_year(tmp_path):
    """最近这一段是好的，坏的在中段——只看最新 60 天会漏掉它。

    这正是事故的镜像：当时坏的是最新段，反过来的形状一样致命，而"最近 N 天"永远看不见。
    """
    days = ["2019-12-31", "2020-12-31", "2021-12-31", "2026-01-05", "2026-01-06"]
    path = _write(tmp_path, _frame(days, break_days=("2020-12-31",)))
    stats = caliber_report(path, days=2)

    # 最近两天（2026）干净，2019 / 2021 也干净，只有 2020-12-31 那一根是混口径。
    assert stats["bad"] == 0
    assert stats["probe_rows"] == 6      # 2019 / 2020 / 2021 各一天 × 两只
    assert stats["probe_bad"] == 2
    assert stats["probe_bad_share"] == pytest.approx(2 / 6)
