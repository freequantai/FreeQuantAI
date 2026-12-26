# Copyright https://aquantai.hongsu.top/

"""每日复盘报告（`core/daily_report.py`）。

报告最容易出的两种错，比崩溃更危险：

1. **算不出来时写成 0** —— 读者会把它当成"那天没赚没亏"；
2. **报告自己重算一遍净值** —— 与界面不等时，没人知道哪份是对的。

所以这里钉住三件事：FIFO 配对必须按时间不按随机 id；数据缺失时必须出现可读的
"没有"；文件必须落在 `reports/daily/YYYY-MM-DD.md` 且能被 UTF-8 读回来。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.daily_report import (cost_block, fifo_lots, render_daily_report,
                               write_daily_report)
from database.db import Database

DAY = "2020-01-09"


def _settings(tmp_path):
    return SimpleNamespace(
        version=1,
        ai=SimpleNamespace(enabled=False),
        benchmark=SimpleNamespace(code="000905", names={"000905": "中证500"}),
        strategy=SimpleNamespace(buy_rank=40, sub_rank=60),
        risk=SimpleNamespace(vol_warn=0.31, vol_force_cut=0.36, drawdown_enabled=False),
        cost=SimpleNamespace(slippage_rate=0.0008, round_trip_budget=0.003),
        account=SimpleNamespace(initial_cash=50_000.0),
        paths=SimpleNamespace(reports=tmp_path / "reports"),
    )


@pytest.fixture()
def con():
    db = Database.memory()
    db.conn.execute("INSERT INTO account (id, initial_cash, cash, frozen_cash,"
                    " created_at, updated_at) VALUES (1, 50000, 40000, 0, ?, ?)",
                    (DAY, DAY))
    yield db.conn
    db.close()


def _order(con, oid: str, side: str, reason: str | None = None,
           code: str = "600000") -> None:
    con.execute("INSERT INTO orders (id, account_id, code, side, qty, price, status,"
                " reason, created_at, updated_at)"
                " VALUES (?, 1, ?, ?, 1000, 10.0, 'FILLED', ?, ?, ?)",
                (oid, code, side, reason, DAY, DAY))


def _trade(con, tid: str, oid: str, side: str, qty: int, price: float,
           fee: float, at: str) -> None:
    con.execute("INSERT INTO trades (id, order_id, code, side, price, qty, fee, traded_at)"
                " VALUES (?, ?, '600000', ?, ?, ?, ?, ?)",
                (tid, oid, side, price, qty, fee, at))


# ---------------------------------------------------------------- FIFO
def test_fifo_pairs_a_partial_sell_and_keeps_the_rest(con):
    _order(con, "buy", "BUY")
    _order(con, "sell", "SELL", "排名跌出缓冲区")
    _trade(con, "t1", "buy", "BUY", 1000, 10.0, 5.0, f"{DAY} 09:30:00")
    _trade(con, "t2", "sell", "SELL", 400, 12.0, 1.44, f"{DAY} 09:31:00")

    lots = fifo_lots(con)
    assert len(lots) == 1
    lot = lots[0]
    assert lot["qty"] == 400
    # 买入手费按股数摊：400/1000 × 5 = 2 元；卖出手费 1.44 元
    assert lot["cost"] == pytest.approx(400 * 10.0 + 2.0)
    assert lot["proceeds"] == pytest.approx(400 * 12.0 - 1.44)
    assert lot["pnl"] == pytest.approx(4800 - 1.44 - 4002)
    assert lot["return"] == pytest.approx(lot["pnl"] / lot["cost"])
    assert lot["reason"] == "排名跌出缓冲区"


def test_fifo_orders_by_time_not_by_the_random_trade_id(con):
    """`trades.id` 是随机串。按 id 排会得到一份"看起来有顺序"的假流水。"""
    _order(con, "buy", "BUY")
    _order(con, "sell", "SELL", "除权强制卖出")
    _trade(con, "zzz", "buy", "BUY", 100, 10.0, 0.0, "2020-01-02 09:30:00")   # 先买，id 排在后面
    _trade(con, "aaa", "sell", "SELL", 100, 11.0, 0.0, "2020-01-03 09:30:00")  # 后卖，id 排在前面

    lots = fifo_lots(con)
    assert len(lots) == 1
    assert lots[0]["pnl"] == pytest.approx(100.0)
    assert lots[0]["date"] == "2020-01-03"


def test_a_sell_without_a_matching_buy_is_skipped_not_guessed(con):
    _order(con, "sell", "SELL", "排名跌出缓冲区")
    _trade(con, "t1", "sell", "SELL", 100, 12.0, 0.0, f"{DAY} 09:30:00")
    assert fifo_lots(con) == []


# ---------------------------------------------------------------- 空库
def test_an_empty_account_still_renders_every_section(tmp_path, con):
    text = render_daily_report(_settings(tmp_path), con, DAY)
    assert "AQuantAI 2.0 每日复盘" in text and DAY in text
    assert "尚无 `daily_equity`" in text
    assert "这一天没有成交" in text
    assert "还没有成交，成本不可算" in text
    for title in ("一、账户与净值", "二、当日成交", "三、持仓与排名诊断", "四、候选名单",
                  "五、离场分解", "六、成本与换手", "七、因子健康度", "八、空仓归因",
                  "九、任务执行", "十、风险告警"):
        assert title in text


def test_a_missing_factor_calculation_says_it_is_missing_instead_of_zero(tmp_path, con):
    text = render_daily_report(_settings(tmp_path), con, DAY)
    assert "滚动 IC：未算出" in text
    assert "滚动超额：未取到" in text
    assert "组合 20 日实现波动率：—" in text


def test_no_data_is_reported_as_dash_never_as_zero(tmp_path, con):
    text = render_daily_report(_settings(tmp_path), con, DAY)
    assert "| 总资产 |" not in text          # 没有净值就不要摆一张空表


# ---------------------------------------------------------------- 有数据
def _populate(con) -> None:
    con.execute("INSERT INTO daily_equity (trade_date, account_id, cash, market_value,"
                " total_value, pnl, cumulative_return)"
                " VALUES (?, 1, 40000, 10000, 50000, 500, 0.0523)", (DAY,))
    con.execute("INSERT INTO positions (account_id, code, qty, sellable_qty, avg_cost,"
                " buy_date, last_price, market_value, updated_at)"
                " VALUES (1, '600000', 1000, 0, 10.0, '2020-01-06', 10.0, 10000, ?)",
                (DAY,))
    _order(con, "buy", "BUY")
    _order(con, "sell", "SELL", "排名跌出缓冲区")
    _trade(con, "t1", "buy", "BUY", 1000, 10.0, 5.0, "2020-01-06 09:30:00")
    _trade(con, "t2", "sell", "SELL", 400, 12.0, 1.44, f"{DAY} 09:30:00")
    con.executemany(
        "INSERT INTO daily_universe (trade_date, code, score, rank, in_candidates)"
        " VALUES (?, ?, ?, ?, 1)",
        [(DAY, f"6000{i:02d}", 1.0 - i / 100, i + 1) for i in range(5)],
    )
    con.executemany(
        "INSERT INTO task_runs (trade_date, task, status, attempts, detail)"
        " VALUES (?, ?, ?, ?, ?)",
        [(DAY, "close_data", "DONE", 1, "3,900 只"),
         (DAY, "screen", "FAILED", 3, "入池 12 只 | 判为数据缺失"),
         (DAY, "orders", "BLOCKED", 1, "上游未完成：candidates")],
    )
    con.execute("INSERT INTO order_attempts (attempted_at, code, side, qty, rejected_by)"
                " VALUES (?, '600001', 'BUY', 100, '行业上限')", (f"{DAY} 09:25:00",))


def test_a_full_day_renders_the_numbers_from_the_database(tmp_path, con):
    _populate(con)
    text = render_daily_report(_settings(tmp_path), con, DAY)

    assert "| 50,000.00 | 40,000.00 |" in text            # 净值原封不动地展示
    assert "+5.23%" in text
    # 当日成交只列今天：昨天那笔买入不进"当日成交"
    assert "合计 1 笔，费用 1.44 元" in text
    assert "排名跌出缓冲区" in text                        # 离场分解
    assert "成交额 14,800 元" in text                      # 1000×10 + 400×12
    assert "当日有名次 5 只，候选 5 只" in text
    assert "行业上限" in text                             # 空仓归因
    assert "选股与排名" in text and "FAILED" in text       # 任务表用中文名
    assert "告警" in text


def test_the_cost_block_shows_all_three_lines(tmp_path, con):
    _populate(con)
    text = render_daily_report(_settings(tmp_path), con, DAY)
    assert "目标 2.5%" in text and "硬线 4.0%" in text and "门 8 阈值 6.0%" in text
    assert "保本门槛" in text and "年化笔数" in text


def test_a_young_account_is_not_annualised(tmp_path, con):
    """这条账户只有 1 天。按 250/1 放大能得出 9% 的成本率——那是个假数。"""
    _populate(con)
    text = render_daily_report(_settings(tmp_path), con, DAY)
    assert "样本只有 1 个交易日" in text
    assert "超支" not in text
    assert "年度成本预算进度" not in text


# ---------------------------------------------------------------- 成本年化
def _nav_rows(con, days: list[str]) -> None:
    con.executemany(
        "INSERT INTO daily_equity (trade_date, account_id, cash, market_value,"
        " total_value, pnl, cumulative_return) VALUES (?, 1, 40000, 10000, 50000, 0, 0)",
        [(d,) for d in days])


def test_the_cost_rate_annualises_on_trading_days_not_calendar_days(tmp_path, con):
    """`DAYS_PER_YEAR` 是 250 个**交易日**，分母也必须是交易日数。

    这里 30 个交易日横跨了 42 个自然日。按自然日算会得到 0.32%，按交易日算是 0.45%
    —— 相差三分之一。2026 年整年更夸张：208 个交易日对 312 个自然日，报告把 2.33%
    写成了 1.56%，而 2.5% 正是目标线。
    """
    days = [f"2020-{1 + i // 21:02d}-{2 + i % 21:02d}" for i in range(30)]
    _nav_rows(con, sorted(set(days)))
    _order(con, "buy", "BUY")
    _order(con, "sell", "SELL", "排名跌出缓冲区")
    _trade(con, "t1", "buy", "BUY", 1000, 10.0, 5.0, f"{DAY} 09:30:00")
    _trade(con, "t2", "sell", "SELL", 1000, 11.0, 5.0, f"{DAY} 09:30:00")

    block = cost_block(con, _settings(tmp_path))
    cost = 10.0 + 21_000 * 0.0008            # 费用 10 元 + 滑点 21,000×0.08%
    assert block["days"] == 30
    assert block["cost_rate"] == pytest.approx(cost / 50_000 * 250 / 30)
    assert block["per_year"] == pytest.approx(250 / 30)


def test_sells_are_counted_by_side_not_by_halving_the_trade_count(tmp_path, con):
    """原先用 `笔数 // 2` 代卖出笔数。3 买 1 卖会被当成 2 笔卖出，换手凭空多一倍。"""
    _nav_rows(con, [f"2020-01-{d:02d}" for d in range(2, 29) if d not in (4, 5, 11, 12, 18, 19)])
    for i in range(3):
        _order(con, f"b{i}", "BUY")
        _trade(con, f"tb{i}", f"b{i}", "BUY", 100, 10.0, 5.0, f"{DAY} 09:3{i}:00")
    _order(con, "s0", "SELL", "排名跌出缓冲区")
    _trade(con, "ts0", "s0", "SELL", 100, 11.0, 5.0, f"{DAY} 09:40:00")

    block = cost_block(con, _settings(tmp_path))
    assert block["trades"] == 4
    assert block["sells"] == 1
    assert block["per_year"] == pytest.approx(250 / block["days"])


def test_a_failed_task_surfaces_as_a_red_alert_in_the_report(tmp_path, con):
    _populate(con)
    text = render_daily_report(_settings(tmp_path), con, DAY)
    assert "【红】" in text


# ---------------------------------------------------------------- 落盘
def test_the_report_lands_in_reports_daily_by_date(tmp_path, con):
    _populate(con)
    path = write_daily_report(_settings(tmp_path), con, DAY)
    assert path == tmp_path / "reports" / "daily" / f"{DAY}.md"
    assert path.exists() and path.stat().st_size > 500
    text = path.read_text(encoding="utf-8")          # 必须是 UTF-8：Excel/编辑器都按它读
    assert "每日复盘" in text
    assert "\n" in text


# ---------------------------------------------------------------- 一、账户那一行
def test_the_day_change_column_is_the_day_not_the_cumulative(tmp_path, con):
    """`daily_equity.pnl` 是**累计**盈亏，当日盈亏得自己减前一天。

    原来那一行把 `pnl` 印了两遍，"当日盈亏"与"累计盈亏"永远相等：2026-12-04 那篇
    写着当日 **+18,494.74**，而同一时刻 `/api/summary` 算出来的当日是 **−3,598.00**。
    一份报告里两个数打架时，读者会信"当日盈亏"那一列。
    """
    con.execute("INSERT INTO daily_equity (trade_date, account_id, cash, market_value,"
                " total_value, pnl, cumulative_return)"
                " VALUES ('2020-01-08', 1, 40000, 10000, 50000, 0, 0)")
    con.execute("INSERT INTO daily_equity (trade_date, account_id, cash, market_value,"
                " total_value, pnl, cumulative_return)"
                " VALUES ('2020-01-09', 1, 40000, 9800, 49800, -200, -0.004)")

    text = render_daily_report(_settings(tmp_path), con, DAY)
    row = next(line for line in text.splitlines() if line.startswith("| 49,800.00"))
    cells = [cell.strip() for cell in row.strip("|").split("|")]
    assert cells[3] == "-200.00（-0.40%）"       # 当日盈亏 = 49,800 − 50,000
    assert cells[4] == "-200.00"                 # 累计盈亏仍是库里的 pnl


def test_the_first_day_has_no_day_change_instead_of_zero(tmp_path, con):
    """账本第一天没有"前一天"。写 0 会被读成"当天没赚没亏"，这一列必须写"—"。"""
    con.execute("INSERT INTO daily_equity (trade_date, account_id, cash, market_value,"
                " total_value, pnl, cumulative_return)"
                " VALUES ('2020-01-09', 1, 40000, 9800, 49800, -200, -0.004)")

    text = render_daily_report(_settings(tmp_path), con, DAY)
    row = next(line for line in text.splitlines() if line.startswith("| 49,800.00"))
    cells = [cell.strip() for cell in row.strip("|").split("|")]
    assert cells[3] == "—"
    assert cells[4] == "-200.00"
