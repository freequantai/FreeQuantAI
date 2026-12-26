# Copyright https://aquantai.hongsu.top/

"""DataPortal 的不变量：as-of 必须传、越界必须抛、退市与重述必须按日对齐。

这一组测试的目的是把 2.2 的两句话变成可执行的断言：
"每次访问必须传入 as-of 时点""只返回该时点及之前已经可用的数据"。
前面那句用 `TypeError` 钉，后面那句用"越界即抛 `LookaheadError`"钉——
**不截断**。截断会让"策略偷偷读了未来"变成"策略读到了它以为是未来的数据"，
两种错在日志里长得一模一样，但只有前者能救。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from core.data_portal import AsOfUnavailable, DataPortal, DataPortalError, LookaheadError
from database.db import Database
from database.repository import Repository


@pytest.fixture()
def portal(store, frames) -> DataPortal:
    return DataPortal(store, benchmark_code="000905")


# ---------------------------------------------------------------- as-of 契约
def test_as_of_is_mandatory(portal):
    with pytest.raises(TypeError):
        portal.bars()                       # noqa: 故意不传 as_of
    with pytest.raises(TypeError):
        portal.universe()
    with pytest.raises(TypeError):
        portal.trading_days()


def test_end_beyond_as_of_is_a_lookahead_error(portal):
    with pytest.raises(LookaheadError):
        portal.bars(start="2020-01-02", end="2020-01-09", as_of="2020-01-06")
    with pytest.raises(LookaheadError):
        portal.benchmark(start="2020-01-02", end="2020-01-09", as_of="2020-01-03")


def test_start_beyond_as_of_is_also_rejected(portal):
    with pytest.raises(LookaheadError):
        portal.bars(start="2020-01-09", as_of="2020-01-06")


def test_default_end_is_as_of_itself(portal):
    df = portal.bars(codes="600000", as_of="2020-01-06")
    assert df["date"].max() == pd.Timestamp("2020-01-06")
    assert len(df) == 3          # 01-02 / 01-03 / 01-06


def test_bars_field_subset(portal):
    df = portal.bars(codes="600000", as_of="2020-01-03", fields=["close"])
    assert list(df.columns) == ["date", "code", "close"]
    with pytest.raises(ValueError):
        portal.bars(codes="600000", as_of="2020-01-03", fields=["vwap"])


def test_bars_start_after_end_is_a_plain_value_error(portal):
    with pytest.raises(ValueError):
        portal.bars(start="2020-01-06", end="2020-01-03", as_of="2020-01-09")


def test_as_of_with_timezone_is_normalised(portal):
    # 传入带时区的时间（模拟 Clock.now()）不能因为差 8 小时错过当天
    ts = pd.Timestamp("2020-01-06 15:00", tz="Asia/Shanghai")
    df = portal.bars(codes="600000", as_of=ts)
    assert df["date"].max() == pd.Timestamp("2020-01-06")


# ---------------------------------------------------------------- 交易日历
def test_trading_days_are_limited_by_as_of(portal, calendar):
    assert portal.trading_days(as_of="2020-01-03") == calendar[:2]
    assert portal.trading_days(as_of="2020-01-07", start="2020-01-06") == calendar[2:4]


# ---------------------------------------------------------------- 股票池（6.6）
def test_delisted_stock_disappears_on_its_delist_date(portal):
    before = portal.universe(as_of="2020-01-06")
    assert "600002" in set(before["code"])
    # 退市日是**排他**的：当天起不能再买，所以当日仍要持有、但不能出现在池子里
    after = portal.universe(as_of="2020-01-07")
    assert "600002" not in set(after["code"])


def test_stock_appears_only_from_its_list_date(portal):
    before = portal.universe(as_of="2020-01-07")
    assert "300750" not in set(before["code"])
    after = portal.universe(as_of="2020-01-08")
    assert "300750" in set(after["code"])


def test_universe_does_not_filter_by_strategy_rules(portal):
    # 生存判定之外不加筛选：价格、流动性、板块都是策略层的事（7.2），
    # 混进来会让"池子为什么少了两百只"无法归因。
    pool = portal.universe(as_of="2020-01-09")
    assert set(pool.columns) >= {"code", "name", "list_date", "delist_date", "board"}
    # 底表有 4 只，`600002` 在 01-07 退市后剩 3 只——生存判定之外一只都没筛掉
    assert len(pool) == 3


# ---------------------------------------------------------------- 财务时点（11.13）
def test_fundamentals_use_the_version_known_at_as_of(portal):
    first = portal.fundamentals(codes="600000", as_of="2020-04-01")
    assert len(first) == 1
    assert first["roe_ttm"].iloc[0] == pytest.approx(0.100)   # 首发版本
    assert first["ann_date"].iloc[0] == pd.Timestamp("2020-03-31")

    restated = portal.fundamentals(codes="600000", as_of="2020-07-01")
    assert len(restated) == 1                                # 同一报告期只留一版
    assert restated["roe_ttm"].iloc[0] == pytest.approx(0.080)  # 更正后的版本


def test_fundamentals_never_return_unannounced_rows(portal):
    early = portal.fundamentals(codes="600000", as_of="2020-01-31")
    assert early.empty


def test_cashflow_follows_the_same_alignment(portal):
    assert portal.cashflow(codes="600000", as_of="2020-03-30").empty
    df = portal.cashflow(codes="600000", as_of="2020-03-31")
    assert len(df) == 1 and df["cfo_np"].iloc[0] == pytest.approx(1.05)


# ---------------------------------------------------------------- 基准
def test_benchmark_series_is_indexed_by_date(portal):
    s = portal.benchmark(start="2020-01-02", as_of="2020-01-06")
    assert list(s.index) == [pd.Timestamp(d) for d in ("2020-01-02", "2020-01-03", "2020-01-06")]
    assert s.name == "000905"


def test_missing_benchmark_is_loud(portal):
    with pytest.raises(DataPortalError):
        portal.benchmark(as_of="2020-01-06", code="000300")


# ---------------------------------------------------------------- 行业（11.10）
def test_industry_needs_the_database(store):
    portal = DataPortal(store)
    with pytest.raises(AsOfUnavailable):
        portal.industry(as_of="2020-01-06")


def test_industry_is_versioned_by_validity_range(store, frames):
    db = Database.memory()
    repo = Repository(db)
    portal = DataPortal(store, con=db.conn)
    try:
        with pytest.raises(AsOfUnavailable):     # 还没导入快照
            portal.industry(as_of="2020-01-06")

        old = frames["industry"].copy()
        old.loc[old["code"] == "600001", "industry_1"] = "钢铁"
        repo.load_industry_snapshot(old, valid_from="2010-01-01", source="test")

        new = frames["industry"].copy()
        new.loc[new["code"] == "600001", "industry_1"] = "有色"    # 2015 年调整过
        repo.load_industry_snapshot(new, valid_from="2015-01-01", source="test")

        before = portal.industry(as_of="2014-06-30").set_index("code")["industry_1"]
        assert before["600001"] == "钢铁"
        after = portal.industry(as_of="2016-01-04").set_index("code")["industry_1"]
        assert after["600001"] == "有色"
        # 老区间被闭合在 2015-01-01，不再是开区间——否则 as-of 查询会同时看到两条
        open_rows = db.conn.execute(
            "SELECT COUNT(*) FROM industry_map WHERE valid_to IS NULL"
        ).fetchone()[0]
        assert open_rows == len(new)
    finally:
        db.close()


# ---------------------------------------------------------------- 诊断
def test_summary_counts_reads(portal):
    portal.bars(as_of="2020-01-03")
    portal.universe(as_of="2020-01-03")
    summary = portal.summary()
    assert summary["reads"]["prices"] >= 1
    assert summary["reads"]["universe"] == 1
    assert set(summary["tables"]) >= {"prices", "universe", "index"}


def test_missing_table_raises_data_portal_error(store):
    from data.cache import CacheError

    class EmptyStore:
        """一个什么表都没有的存储——用来说明"缺表"与"筛空"是两回事。"""

        def has(self, name):
            return False

        def names(self):
            return ()

        def frame(self, name):
            raise CacheError(f"没有 {name}")

    portal = DataPortal(EmptyStore())
    with pytest.raises(DataPortalError):
        portal.universe(as_of=date(2020, 1, 6))
    # 而在一个正常存储里，筛不到数据是空表、不是异常
    assert DataPortal(store).fundamentals(codes=["999999"], as_of="2020-01-06").empty
