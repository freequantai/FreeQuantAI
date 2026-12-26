# Copyright https://aquantai.hongsu.top/

"""`core/holding_advice.py`：建议列的每一条都必须能指回一条规则。

这张表是给人**照着看**的，所以它的错法不是崩，而是"看起来很有道理"。三条最容易错的：
- 名次跌出缓冲区就写"卖出"——但那条卖出只在**调仓日**才挂，今天没有卖单；
- 持有天数到了时间止损就写"卖出"——但 7.7 还要求"名次已出候选"才卖，留在一号位不卖；
- 掉出股票池（当天没有名次）就写"查数据、不管它"——`engine._plan_sells` 第 911 行的判据是
  `held_days >= time_stop_days and (rank is None or rank > buy_rank)`，"没名次"**也算**出候选。

所以这里钉的是**判断顺序**和**触发的另一半条件**，不是文案。
"""
from __future__ import annotations

from core.holding_advice import (CHECK_DATA, HOLD_BUFFER, HOLD_INNER, HOLD_NO_RANK, HOLD_SUB,
                                 ODD, SELL_NEXT_REBALANCE, SELL_TOMORROW, advise)

RULE = dict(buy_rank=40, sub_rank=60, sell_rank=120)


def test_a_pending_sell_outranks_every_rank_based_reading():
    """明天开盘就成交的卖单，压过"名次还在候选内"这种好听的读法。"""
    advice, why = advise(rank=3, pending={"SELL": {"qty": 300, "reason": "4 跌出缓冲区"}},
                         **RULE)
    assert advice == SELL_TOMORROW
    assert why == "4 跌出缓冲区（300 股）"


def test_a_pending_buy_on_a_held_code_is_reported_as_an_anomaly():
    advice, why = advise(rank=3, pending={"BUY": {"qty": 100, "reason": "7.6.2 排名 1"}},
                         **RULE)
    assert advice == ODD
    assert "先查账" in why


def test_out_of_the_buffer_says_sell_at_the_next_rebalance_not_tomorrow():
    advice, why = advise(rank=121, **RULE)
    assert advice == SELL_NEXT_REBALANCE
    assert "调仓日" in why and "121" in why


def test_time_stop_needs_both_the_days_and_the_rank():
    """7.7 时间止损是"持有够久 **且** 名次已出候选"，缺一半就不卖。"""
    advice, _ = advise(rank=55, held_days=70, time_stop_days=60, **RULE)
    assert advice == SELL_NEXT_REBALANCE

    advice, _ = advise(rank=5, held_days=70, time_stop_days=60, **RULE)
    assert advice == HOLD_INNER          # 拿得久但还在候选里：这是策略想要的，不是问题


def test_a_holding_without_a_rank_is_held_but_flagged():
    """没有名次不是"排名下滑"（7.7 原文），所以不按缓冲区卖——但它也不是"没事"。"""
    advice, why = advise(rank=None, held_days=13, time_stop_days=30, **RULE)
    assert advice == HOLD_NO_RANK
    assert "7.7" in why and "不在股票池" in why
    assert "13/30" in why                # 什么时候会被时间止损卖掉，要写出来


def test_a_holding_that_fell_out_of_the_pool_still_time_stops():
    """引擎的判据是 `(rank is None or rank > buy_rank)`：掉出池子 = 已出候选，满期就卖。"""
    advice, why = advise(rank=None, held_days=33, time_stop_days=30, **RULE)
    assert advice == SELL_NEXT_REBALANCE
    assert "33" in why and "调仓日" in why


def test_no_rank_table_at_all_is_a_data_problem_not_a_hold():
    """整张名次表缺失（screen 没跑过）与"个股不在池子里"是两件事，不能混成一个"持有"。"""
    advice, why = advise(rank=None, rank_day=None, **RULE)
    assert advice == CHECK_DATA
    assert "daily_universe" in why


def test_the_three_rank_bands_are_named_as_the_screen_page_names_them():
    assert advise(rank=40, **RULE)[0] == HOLD_INNER
    assert advise(rank=41, **RULE)[0] == HOLD_SUB
    assert advise(rank=60, **RULE)[0] == HOLD_SUB
    buffer_advice, why = advise(rank=100, **RULE)
    assert buffer_advice == HOLD_BUFFER
    assert "20 名" in why                # 距卖出线 120-100


def test_every_reading_is_one_of_the_declared_seven():
    """取值集合是封闭的：多出一种没写进说明的建议，等于多出一个没回测过的策略。"""
    seen = {advise(rank=rank, **RULE)[0] for rank in (1, 41, 100, 121)}
    seen |= {advise(rank=None, held_days=1, time_stop_days=30, **RULE)[0],
             advise(rank=None, held_days=90, time_stop_days=30, **RULE)[0],
             advise(rank=None, rank_day=None, **RULE)[0]}
    seen |= {advise(rank=1, pending={"SELL": {"qty": 1, "reason": "x"}}, **RULE)[0],
             advise(rank=1, pending={"BUY": {"qty": 1, "reason": "x"}}, **RULE)[0]}
    assert seen == {HOLD_INNER, HOLD_SUB, HOLD_BUFFER, HOLD_NO_RANK,
                    SELL_NEXT_REBALANCE, SELL_TOMORROW, ODD, CHECK_DATA}
