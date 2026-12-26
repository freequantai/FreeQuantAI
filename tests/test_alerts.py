# Copyright https://aquantai.hongsu.top/

"""风险告警（`core/alerts.py`）。

告警的价值只在两件事上：**该响的时候响**，**不该响的时候不响**。后者更难测，
也更重要——一份天天报红的清单，第二周就没人看了。所以这里既钉住每条阈值两侧，
也钉住"干净的库一条都不报"。

阈值全部来自 7.9 与第十八章门 8，不是随手写的数：
年化成本率 目标 2.5% / 预算硬线 4.0% / 门 8 阈值 6.0%；年化换手 上限 80 笔。
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from core.alerts import (ANNUAL_COST_CEILING, ANNUAL_COST_LINE, ANNUAL_COST_TARGET,
                         TURNOVER_CAP, Alert, collect_alerts, render_alerts)
from database.db import Database

DAY = date(2020, 9, 7)

SETTINGS = SimpleNamespace(
    account=SimpleNamespace(initial_cash=50_000.0),
    cost=SimpleNamespace(slippage_rate=0.0008),
    risk=SimpleNamespace(drawdown_enabled=False),
)


@pytest.fixture()
def con():
    db = Database.memory()
    yield db.conn
    db.close()


def _account(con) -> None:
    con.execute("INSERT INTO account (id, initial_cash, cash, frozen_cash,"
                " created_at, updated_at) VALUES (1, 50000, 50000, 0, ?, ?)",
                (str(DAY), str(DAY)))


def _order(con, oid: str = "o1", reason: str = "rank_out") -> None:
    con.execute("INSERT INTO orders (id, account_id, code, side, qty, price,"
                " status, reason, created_at, updated_at)"
                " VALUES (?, 1, '600000', 'SELL', 10000, 10.0, 'FILLED', ?, ?, ?)",
                (oid, reason, str(DAY), str(DAY)))


def _trades(con, count: int, *, fee_each: float, oid: str = "o1") -> None:
    con.executemany(
        "INSERT INTO trades (id, order_id, code, side, price, qty, fee, traded_at)"
        " VALUES (?, ?, '600000', 'SELL', 10.0, 100, ?, ?)",
        [(f"t{i}", oid, fee_each, str(DAY)) for i in range(count)],
    )


def _equity(con, first: date = DAY - timedelta(days=250), last: date = DAY,
            value: float = 50_000.0) -> None:
    con.executemany(
        "INSERT INTO daily_equity (trade_date, account_id, cash, market_value,"
        " total_value, pnl, cumulative_return) VALUES (?, 1, ?, 0, ?, 0, 0)",
        [(str(first), value, value), (str(last), value, value)],
    )


def _titles(alerts) -> list[str]:
    return [a.title for a in alerts]


# ---------------------------------------------------------------- 不该响
def test_a_clean_database_produces_no_alerts(con):
    assert collect_alerts(con, DAY, settings=SETTINGS) == []
    assert render_alerts([]) == ["- 无告警。行情、任务、成本、换手、池宽五项都在阈值内。"]


def test_a_resume_event_clears_the_kill_switch(con):
    con.executemany(
        "INSERT INTO risk_events (event_type, triggered_at, reason) VALUES (?, ?, ?)",
        [("KILL_SWITCH", "2020-09-02", "回撤 21%"),
         ("KILL_SWITCH_RESUME", "2020-09-03", "人工复核后恢复")],
    )
    assert collect_alerts(con, DAY) == []


def test_one_day_of_data_cannot_blame_the_pool_width(con):
    """只有一天的行不该算"池宽塌陷"：没有基线就没有比较。"""
    con.executemany(
        "INSERT INTO universe_history (trade_date, code, in_universe) VALUES (?, ?, 1)",
        [(str(DAY), f"60000{i}") for i in range(5)],
    )
    assert collect_alerts(con, DAY) == []


# ---------------------------------------------------------------- 该响
def test_kill_switch_is_red_and_says_it_is_sell_only(con):
    con.execute("INSERT INTO risk_events (event_type, triggered_at, reason)"
                " VALUES ('KILL_SWITCH', '2020-09-02', '回撤 21%')")
    alerts = collect_alerts(con, DAY)
    assert len(alerts) == 1
    assert alerts[0].level == "红"
    assert "只允许卖出" in alerts[0].action
    assert alerts[0].source == "risk_events"


@pytest.mark.parametrize("count, level", [(1, "黄"), (2, "黄"), (3, "红"), (7, "红")])
def test_three_failed_sells_escalate_to_red(con, count, level):
    con.executemany(
        "INSERT INTO risk_events (event_type, triggered_at, reason) VALUES ('卖单失效', ?, '跌停')",
        [(str(DAY),) for _ in range(count)],
    )
    alerts = collect_alerts(con, DAY)
    assert len(alerts) == 1 and alerts[0].level == level


def test_a_failed_task_is_red_and_a_blocked_one_is_yellow(con):
    con.execute("INSERT INTO task_runs (trade_date, task, status, attempts, detail)"
                " VALUES (?, 'screen', 'FAILED', 3, '入池 12 只')", (str(DAY),))
    con.execute("INSERT INTO task_runs (trade_date, task, status, attempts, detail)"
                " VALUES (?, 'candidates', 'BLOCKED', 1, '上游未完成：screen')", (str(DAY),))
    levels = {a.title: a.level for a in collect_alerts(con, DAY)}
    assert any(v == "红" for k, v in levels.items() if "失败" in k)
    assert any(v == "黄" for k, v in levels.items() if "被跳过" in k)


def test_tasks_that_succeeded_without_equity_is_red(con):
    """净值由撮合写。任务全绿而净值一天没有，说明撮合根本没跑。"""
    con.execute("INSERT INTO task_runs (trade_date, task, status, attempts)"
                " VALUES (?, 'orders', 'DONE', 1)", (str(DAY),))
    alerts = collect_alerts(con, DAY)
    assert any("净值" in a.title for a in alerts)
    assert [a.level for a in alerts if "净值" in a.title] == ["红"]


@pytest.mark.parametrize("fee_each, level, word", [
    (15, "黄", "预算目标"),      # 1580 / 50000 = 3.16%
    (23, "红", "预算硬线"),      # 2380 / 50000 = 4.76%
    (32, "红", "门 8"),          # 3280 / 50000 = 6.56%
])
def test_annual_cost_rate_has_three_lines(con, fee_each, level, word):
    _account(con)
    _order(con)
    _trades(con, 100, fee_each=fee_each)       # 成交额 100,000，滑点 80
    _equity(con)
    matches = [a for a in collect_alerts(con, DAY, settings=SETTINGS) if "成本率" in a.title]
    assert len(matches) == 1, _titles(collect_alerts(con, DAY, settings=SETTINGS))
    assert matches[0].level == level and word in matches[0].title


def test_cost_rate_below_the_target_is_silent(con):
    _account(con)
    _order(con)
    _trades(con, 100, fee_each=11)             # (1100 + 80) / 50000 = 2.36%
    _equity(con)
    assert not [a for a in collect_alerts(con, DAY, settings=SETTINGS) if "成本率" in a.title]


def test_turnover_over_eighty_sells_is_red(con):
    _account(con)
    _order(con)
    _trades(con, 200, fee_each=0.1)            # 100 笔卖单 / 250 天 = 年化 100 笔
    _equity(con)
    titles = _titles(collect_alerts(con, DAY, settings=SETTINGS))
    assert any("换手" in t for t in titles)
    assert TURNOVER_CAP == 80


def test_data_lag_is_yellow_then_red(con):
    assert collect_alerts(con, DAY, cache_last=DAY - timedelta(days=2)) == []
    yellow = collect_alerts(con, DAY, cache_last=DAY - timedelta(days=5))
    assert len(yellow) == 1 and yellow[0].level == "黄"
    red = collect_alerts(con, DAY, cache_last=DAY - timedelta(days=15))
    assert len(red) == 1 and red[0].level == "红"
    assert "python -m data.update" in red[0].action


def test_pool_width_below_ninety_percent_is_red(con):
    days = [DAY - timedelta(days=i) for i in range(20, 0, -1)]
    rows = [(str(d), f"60000{i:02d}", 1) for d in days for i in range(100)]
    rows += [(str(DAY), f"60000{i:02d}", 1) for i in range(60)]     # 60 < 90
    con.executemany("INSERT INTO universe_history (trade_date, code, in_universe)"
                    " VALUES (?, ?, ?)", rows)
    alerts = collect_alerts(con, DAY)
    assert len(alerts) == 1 and alerts[0].level == "红"
    assert "90%" in alerts[0].detail


def test_pool_width_at_ninety_percent_is_silent(con):
    days = [DAY - timedelta(days=i) for i in range(20, 0, -1)]
    rows = [(str(d), f"60000{i:02d}", 1) for d in days for i in range(100)]
    rows += [(str(DAY), f"60000{i:02d}", 1) for i in range(90)]     # 正好 90%
    con.executemany("INSERT INTO universe_history (trade_date, code, in_universe)"
                    " VALUES (?, ?, ?)", rows)
    assert collect_alerts(con, DAY) == []


def test_a_slow_bear_market_narrowing_is_yellow_not_red(con):
    """连续变窄 ≠ 数据缺失：每天只掉 1%，对前一日仍 >90%，对 20 日均值 88%。

    实测 2010~2013 建池 941 天里这种情况有 260 天（对前一日一天都没有）。判成红
    = 当日不许交易，等于把熊市当故障；黄灯只提醒"池子在收窄"。
    """
    days = [DAY - timedelta(days=i) for i in range(20, 0, -1)]
    rows = [(str(d), f"60000{i:03d}", 1) for d, n in zip(days, range(100, 80, -1))
            for i in range(n)]
    rows += [(str(DAY), f"60000{i:03d}", 1) for i in range(80)]
    con.executemany("INSERT INTO universe_history (trade_date, code, in_universe)"
                    " VALUES (?, ?, ?)", rows)
    alerts = [a for a in collect_alerts(con, DAY) if "股票池" in a.title]
    assert len(alerts) == 1 and alerts[0].level == "黄"
    assert "收窄" in alerts[0].title
    assert "规则在起作用" in alerts[0].detail


def test_drawdown_switch_enabled_is_recorded_as_a_warning(con):
    settings = SimpleNamespace(
        account=SETTINGS.account, cost=SETTINGS.cost,
        risk=SimpleNamespace(drawdown_enabled=True),
    )
    alerts = collect_alerts(con, DAY, settings=settings)
    assert len(alerts) == 1 and alerts[0].level == "黄"
    assert "人工确认" in alerts[0].action


# ---------------------------------------------------------------- 渲染
def test_render_keeps_level_source_and_action():
    alert = Alert("红", "标题", "细节", "trades", "去查")
    line = render_alerts([alert])[0]
    assert "【红】" in line and "标题" in line and "（trades）" in line and "去查" in line


def test_every_alert_carries_a_source_and_an_action(con):
    con.execute("INSERT INTO risk_events (event_type, triggered_at, reason)"
                " VALUES ('KILL_SWITCH', '2020-09-02', '回撤 21%')")
    con.execute("INSERT INTO task_runs (trade_date, task, status, attempts, detail)"
                " VALUES (?, 'screen', 'FAILED', 3, '入池 12 只')", (str(DAY),))
    for alert in collect_alerts(con, DAY, settings=SETTINGS):
        assert alert.source and alert.action and alert.level in ("红", "黄")


def test_thresholds_match_the_spec():
    assert (ANNUAL_COST_TARGET, ANNUAL_COST_LINE, ANNUAL_COST_CEILING) == (0.025, 0.04, 0.06)
