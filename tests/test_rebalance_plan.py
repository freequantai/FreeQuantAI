# Copyright https://aquantai.hongsu.top/

"""调仓计划的口径：算出来的东西必须和引擎、和"持仓建议"列一字不差。

这张表最危险的失败不是算错，而是**算得像另一个策略**——一旦它对不上
`engine._plan_sells` / `_plan_buys`，界面上那句"下一个调仓日"就变成了第二条策略，
而它从来没被回测过。所以这里的断言都钉在"同一个函数、同一个式子"上：

* 卖出那一列直接调 `holding_advice.advise()`（它就是 `_plan_sells` 的 if 链）；
* 空位用 `holdings_cap − 留下 − 挂着的买单`，与 `_plan_buys` 同一个式子；
* 单票预算直接拿 `engine.position_sizing` 对照，不另写一份。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from core.rebalance_plan import (build, calendar_from_cache, calendar_gap,
                                 next_day_estimate)
from core.holding_advice import (HOLD_BUFFER, HOLD_INNER, SELL_NEXT_REBALANCE,
                                 SELL_TOMORROW, CHECK_DATA)
from trading.engine import position_sizing

# 7.6.2 / 8.2 的那几个数。测试用假配置而不是真配置：这里要钉的是**接线**
# （卖出候选、空位式子、预算函数），参数本身在 test_settings 与 test_trading 里钉。
STRATEGY = dict(buy_rank=40, sub_rank=60, sell_rank=120, time_stop_days=30, n_hold=6)
RISK = dict(max_holdings=6, weight_min=0.107, weight_max=0.18, size_rule="floor")
CAL = [date(2026, 1, 5) + timedelta(days=i) for i in range(60)]
DAY = str(CAL[43])                      # 43 % 20 = 3 → 还有 17 个交易日
FRIDAY = [date(2026, 11, 16) + timedelta(days=i) for i in range(5)]   # 11-16 周一 … 11-20 周五


def _settings(**over):
    strategy = SimpleNamespace(**{**STRATEGY, **over})
    return SimpleNamespace(strategy=strategy, risk=SimpleNamespace(**RISK),
                           trading=SimpleNamespace(board_lot=100))


def _hold(code: str, rank: int | None, held: int = 5, price: float = 10.0,
          qty: int = 1000) -> dict:
    return {"code": code, "qty": qty, "last_price": price, "rank": rank, "held_days": held}


def _plan(holdings, ranks=None, pending=None, cash=0.0, total_value=60000.0,
          closes=None, rank_day="2026-11-20", calendar=CAL, day=None, **over):
    return build(
        day=day or DAY, calendar=calendar, every=20, holdings=holdings,
        ranks=ranks or {}, rank_day=rank_day, pending=pending or {},
        cash=cash, total_value=total_value, settings=_settings(**over),
        names={}, closes=closes or {})


# ---------------------------------------------------------------- 日历与天数
def test_gap_counts_trading_days_from_the_calendar_not_the_weekend():
    """调仓日锚在**交易日历第一天**（`is_rebalance_day`），不是自然日。

    所以"还有几天"必须从日历里数：按自然日推，春节和国庆前后会各错好几天，
    而那个数正是用来排挂单的。
    """
    assert calendar_gap(CAL, CAL[40], 20) == (True, 0)
    assert calendar_gap(CAL, CAL[43], 20) == (False, 17)
    assert calendar_gap(CAL, date(2030, 1, 1), 20) == (False, -1)   # 不在日历里
    assert calendar_gap([], CAL[0], 20) == (False, -1)              # 没有日历
    assert calendar_gap(CAL, CAL[0], 0) == (False, -1)              # every <= 0


def test_next_day_is_labelled_an_estimate_and_skips_weekends():
    """日期只能估：日历里没有未来交易日，节假日更是无从知道。

    留给界面的规则是"还有 N 个交易日"（准）+"约 M 月 D 日"（估），
    所以这个函数只跳周末，且必须能返回 None 而不是硬凑一个日子。
    """
    assert next_day_estimate(date(2026, 11, 20), 2) == date(2026, 11, 24)   # 周五 +2 → 周二
    assert next_day_estimate(date(2026, 11, 20), 1) == date(2026, 11, 23)
    assert next_day_estimate(date(2026, 11, 20), 0) == date(2026, 11, 20)
    assert next_day_estimate(None, 2) is None
    assert next_day_estimate(date(2026, 11, 20), -1) is None


def test_the_estimated_date_and_the_day_count_describe_the_same_day():
    """界面上并排的两个数必须指同一天："还有 2 个交易日"与"约 11-24"。

    它们来自两个函数（一个数日历、一个按工作日推），一旦对不上，读的人就会
    按错的那一个去排挂单。所以这里用一份纯工作日日历把它们钉在一起。
    """
    def weekdays(start: date, n: int) -> list[date]:
        out, day = [], start
        while len(out) < n:
            if day.weekday() < 5:
                out.append(day)
            day += timedelta(days=1)
        return out

    cal = weekdays(date(2026, 11, 16), 21)          # 2026-11-16 周一 起 21 个交易日
    plan = _plan([], calendar=cal, day=str(cal[18]))
    assert plan["trading_days_left"] == 2
    assert plan["next_day"] == cal[20]


def test_calendar_from_cache_unions_prices_and_index_and_respects_as_of(tmp_path):
    """口径抄 `DataPortal.trading_days`：两张表的**并集**。

    只看行情会漏"全市场停牌"的日子，只看指数会漏指数缺年的那一段；而 as-of
    截断必须在这里做——界面上一旦显示未来的日子，所有"还有几天"都跟着错。
    """
    prices = [date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)]
    index = [date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)]
    pd.DataFrame({"date": pd.to_datetime(prices)}).to_parquet(tmp_path / "prices.parquet")
    pd.DataFrame({"date": pd.to_datetime(index)}).to_parquet(tmp_path / "index.parquet")

    assert calendar_from_cache(tmp_path, "2026-11-19") == sorted(set(prices) | set(index))
    # as-of 之前（11-17 收盘后）：11-18、11-19 还没发生
    assert calendar_from_cache(tmp_path, "2026-11-17") == [date(2026, 11, 16),
                                                           date(2026, 11, 17)]
    # 一张都没有 → 空列表，调用方按"算不出来"处理，不能退化成今天
    assert calendar_from_cache(tmp_path / "nope", "2026-11-19") == []


# ---------------------------------------------------------------- 卖什么
def test_holdings_split_into_sells_and_keeps_by_the_advice_column():
    """计划里的"卖"必须等于持仓表上写着"待调仓日卖出"的那几行。

    两个触发各钉一条：名次越过缓冲区；持有满期且名次已出候选。第三条最容易漏：
    **掉出池子（没有名次）也算已出候选**，满期后照样按时间止损卖。
    """
    holdings = [
        _hold("000001", rank=130),          # 越过 120 → 缓冲区
        _hold("000002", rank=50, held=31),  # 满 30 日且 50 > 40 → 时间止损
        _hold("000003", rank=20, held=31),  # 名次仍在候选内 → 不卖
        _hold("000004", rank=100),          # 缓冲带内 → 不卖
        _hold("000005", rank=None, held=31),  # 掉出池子 + 满期 → 卖
    ]
    ranks = {"000001": 130, "000002": 50, "000003": 20, "000004": 100}
    plan = _plan(holdings, ranks=ranks)

    assert [row["code"] for row in plan["sells"]] == ["000001", "000002", "000005"]
    assert {row["code"]: row["advice"] for row in plan["keeps"]} == {
        "000003": HOLD_INNER, "000004": HOLD_BUFFER}
    assert all(row["advice"] == SELL_NEXT_REBALANCE for row in plan["sells"])
    # 表格要能直接画：卖多少股、按最近收盘估算多少钱
    buffer_row = plan["sells"][0]
    assert buffer_row["sell_qty"] == 1000 and buffer_row["amount"] == pytest.approx(10_000)


def test_an_existing_sell_order_wins_and_keeps_its_own_quantity():
    """已挂出的卖单压过一切：它明天开盘就成交，此时再说"持有"就是错的。

    数量取 `orders.qty` 而不是持仓——部分卖出是正常状态，按持仓算会把回款估高。
    """
    plan = _plan([_hold("000001", rank=20)],
                 ranks={"000001": 20},
                 pending={"000001": {"SELL": {"qty": 300, "reason": "排名下跌"}}})
    row = plan["sells"][0]
    assert row["advice"] == SELL_TOMORROW
    assert row["sell_qty"] == 300
    assert "排名下跌" in row["reason"]
    assert plan["proceeds"] == pytest.approx(3_000)


# ---------------------------------------------------------------- 买什么
def test_slots_use_the_same_formula_as_the_engine():
    """空位 = 上限 − 留下的 − 挂着的买单（`_plan_buys` 的式子）。

    少减一项的后果是实盘多挂一张单：卖 2 只、买 2 只，如果忘了"已经挂出去的买单
    也占位置"，同一天跑两次就会开 8 只仓。
    """
    holdings = [_hold(f"00000{i}", rank=130) for i in range(1, 7)]   # 6 只全卖
    plan = _plan(holdings, ranks={f"00000{i}": 130 for i in range(1, 7)})
    assert plan["slots"] == 6

    holdings = [_hold(f"00000{i}", rank=130 if i <= 2 else 20) for i in range(1, 7)]
    ranks = {f"00000{i}": (130 if i <= 2 else 20) for i in range(1, 7)}
    plan = _plan(holdings, ranks=ranks,
                 pending={"600001": {"BUY": {"qty": 100, "reason": "建仓"}}})
    assert plan["slots"] == 1          # 卖 2 只空出两个，其中一个被挂着的买单占住


def test_candidates_fill_from_buy_rank_then_fall_back_to_sub_rank():
    """两轮：先前 `buy_rank` 名，空位没填满才顺延到 `sub_rank`。

    顺序不是名单——但顺延只在"第一轮买不到"时发生，不能因为"觉得后面那只更好"
    就跳过去。界面上必须把轮次写出来，否则读的人以为 55 名本来就是候选。
    """
    holdings = [_hold("000001", rank=10), _hold("000002", rank=20),
                _hold("000003", rank=130)]
    ranks = {"000001": 10, "000002": 20, "000003": 130,
             "000004": 30, "000005": 40, "000006": 55}
    closes = {f"00000{i}": 10.0 for i in range(1, 7)}
    plan = _plan(holdings, ranks=ranks, closes=closes)

    assert plan["slots"] == 4          # 6 − (3 − 1) − 0
    assert [(c["code"], c["round"]) for c in plan["candidates"]] == [
        ("000004", "候选内"), ("000005", "候选内"), ("000006", "补位")]


def test_candidate_budget_is_the_same_call_the_engine_makes():
    """单票预算直接对照 `position_sizing`：两个数一分开，纸上计划就会和成交单不一样。

    目标金额是 总资产 ÷ n_hold（6 万 ÷ 6 = 1 万），不是"初始本金 × 16.7%"。
    """
    settings = _settings()
    qty, amount, why = position_sizing(60_000.0, 10.0, settings)
    plan = _plan([], ranks={"000004": 30}, closes={"000004": 10.0})
    row = plan["candidates"][0]
    assert (row["qty"], row["amount"]) == (qty, amount)
    assert row["qty"] > 0 and why == ""


def test_a_candidate_without_a_close_gets_no_budget_instead_of_zero_yuan():
    """取不到收盘价就不给预算——写 0 元会被读成"这只票不值得买"。"""
    plan = _plan([], ranks={"000004": 30})
    row = plan["candidates"][0]
    assert row["price"] is None and row["qty"] == 0
    assert "收盘价" in row["why"]
    assert plan["need"] == 0 and plan["shortfall"] == 0


def test_shortfall_is_named_in_the_notes():
    """钱不够是个**事实**，要写在计划上：当天引擎会按整手缩量，最后一只可能买不进。"""
    plan = _plan([], ranks={"000004": 30, "000005": 40},
                 closes={"000004": 10.0, "000005": 10.0}, cash=5_000.0)
    assert plan["need"] == pytest.approx(20_000)
    assert plan["shortfall"] == pytest.approx(15_000)
    assert any("差 15,000" in note for note in plan["notes"])


# ---------------------------------------------------------------- 算不出来的时候
def test_without_a_calendar_the_plan_still_shows_the_ledger_facts():
    """没有交易日历就只说"调仓日算不出来"，卖单那半张表照画——那是账本事实。

    最差的处理是退化成"今天"：一个凭空出现的调仓日会让人提前一天挂单。
    """
    plan = _plan([_hold("000001", rank=130)], ranks={"000001": 130}, calendar=[])
    assert plan["is_today"] is False and plan["trading_days_left"] == -1
    assert plan["next_day"] is None and plan["missing"] == "交易日历"
    assert any("调仓日算不出来" in note for note in plan["notes"])
    assert [row["code"] for row in plan["sells"]] == ["000001"]


def test_without_rank_data_every_holding_says_check_data():
    """名次表空（screen 还没跑过）是数据层面的失败，不是个股判断——
    所以整列写"查数据"，且不产生任何候选（没有名次就没有先后）。"""
    plan = _plan([_hold("000001", rank=None)], ranks={}, rank_day=None)
    assert plan["rows"][0]["advice"] == CHECK_DATA
    assert plan["candidates"] == [] and plan["slots"] == 5      # 6 − 手里这 1 只
    assert plan["missing"] == "名次表"
    assert any("daily_universe" in note for note in plan["notes"])
