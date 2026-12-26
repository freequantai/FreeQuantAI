# Copyright https://aquantai.hongsu.top/

"""界面回归：库里有数据时，十二个页面必须把真实数字读出来。

`test_app.py` 只钉"脚本能跑完、每页不抛异常"，那是底线，**而且会骗人**：
`_rows()` 故意把 SQL 错误吞成空列表（旧库、空库时界面要能看），所以一条写错的
SELECT 只会让表格变空，不会让页面报错。一个"看起来正常"的空页面，在盘后复盘时
和"今天真的没有交易"长得一模一样。

所以这里先造一个有内容的库，再逐页核对页面上那些**必须出现**的数字。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest   # noqa: E402 - 先跳过依赖再导入

from database.db import Database           # noqa: E402

PROJECT = Path(__file__).resolve().parent.parent
APP_FILE = PROJECT / "app.py"

DAY = "2025-12-22"
PREV = "2025-12-19"


# ---------------------------------------------------------------- 造一份有内容的库
def _seed(db_path: Path) -> None:
    db = Database.open(db_path)
    db.init()
    con = db.conn
    con.execute(
        "INSERT INTO account (initial_cash, cash, frozen_cash, created_at, updated_at)"
        " VALUES (50000, 20000, 0, ?, ?)", (f"{DAY}T15:00:00", f"{DAY}T15:00:00"),
    )
    con.execute(
        "INSERT INTO positions (account_id, code, qty, sellable_qty, avg_cost, buy_date,"
        " last_price, market_value, updated_at) VALUES"
        " (1, '000001', 200, 0, 5.0, '2025-12-22', 5.2, 1040, ?)", (f"{DAY}T15:00:00",),
    )
    con.execute(
        "INSERT INTO orders (id, account_id, code, side, qty, price, filled_qty,"
        " avg_fill_price, fee, status, reason, created_at, updated_at) VALUES"
        " ('o1', 1, '600000', 'BUY', 100, 10, 100, 10, 5, 'FILLED', '建仓', ?, ?)",
        (f"{PREV}T09:30:00", f"{PREV}T15:00:00"),
    )
    con.execute(
        "INSERT INTO orders (id, account_id, code, side, qty, price, filled_qty,"
        " avg_fill_price, fee, status, reason, created_at, updated_at) VALUES"
        " ('o2', 1, '600000', 'SELL', 100, 11, 100, 11, 5, 'FILLED', '排名下跌', ?, ?)",
        (f"{DAY}T09:30:00", f"{DAY}T15:00:00"),
    )
    con.execute(
        "INSERT INTO orders (id, account_id, code, side, qty, price, fee, status, reason,"
        " created_at, updated_at) VALUES"
        " ('o3', 1, '600000', 'BUY', 100, 11, 0, 'REJECTED', '行业集中度', ?, ?)",
        (f"{DAY}T09:31:00", f"{DAY}T09:31:00"),
    )
    con.execute(
        "INSERT INTO trades (id, order_id, code, side, price, qty, fee, traded_at) VALUES"
        " ('t1', 'o1', '600000', 'BUY', 10, 100, 5, ?)", (f"{PREV}T09:30:00",),
    )
    con.execute(
        "INSERT INTO trades (id, order_id, code, side, price, qty, fee, traded_at) VALUES"
        " ('t2', 'o2', '600000', 'SELL', 11, 100, 5, ?)", (f"{DAY}T09:30:00",),
    )
    con.execute(
        "INSERT INTO daily_equity (trade_date, account_id, cash, market_value, total_value,"
        " pnl, cumulative_return) VALUES"
        " (?, 1, 20000, 30000, 50000, 0, 0), (?, 1, 20000, 30105.55, 50105.55, 105.55, 0.0021)",
        (PREV, DAY),
    )

    # 任务表：昨天全成，今天 backup 失败（告警必须跟着红）
    from core.scheduler import TASKS

    for task in TASKS:
        con.execute(
            "INSERT INTO task_runs (trade_date, task, status, attempts, detail,"
            " started_at, finished_at) VALUES (?, ?, 'DONE', 1, 'ok', ?, ?)",
            (PREV, task.name, f"{PREV}T08:30:00", f"{PREV}T08:30:30"),
        )
        status = "FAILED" if task.name == "backup" else "DONE"
        detail = "磁盘写满" if task.name == "backup" else "ok"
        con.execute(
            "INSERT INTO task_runs (trade_date, task, status, attempts, detail,"
            " started_at, finished_at) VALUES (?, ?, ?, 1, ?, ?, ?)",
            (DAY, task.name, status, detail, f"{DAY}T08:30:00", f"{DAY}T08:30:30"),
        )

    # 候选表：60 只，排名 1..60 —— 候选内 / 替补区两段都要有
    for rank in range(1, 61):
        code = "600000" if rank == 1 else f"60{rank:04d}"
        con.execute(
            "INSERT INTO daily_universe (trade_date, code, score, mom_pct, vol_pct, val_pct,"
            " liq_pct, qlt_pct, rank, in_candidates, outside_buffer, buy_signal, skip_reason)"
            " VALUES (?, ?, ?, 0.9, 0.8, 0.7, 0.6, 0.5, ?, ?, 0, ?, ?)",
            (DAY, code, 1.0 - rank / 1000, rank,
             1 if rank <= 40 else 0,
             1 if rank <= 40 else 0,
             None if rank <= 40 else "排名不在候选内"),
        )
    con.execute(
        "INSERT INTO order_attempts (attempted_at, code, side, qty, rejected_by, value,"
        " threshold, note) VALUES (?, '600000', 'BUY', 100, '行业集中度', 11000, 2, '')",
        (f"{DAY}T09:31:00",),
    )
    con.commit()          # 不提交的话 close() 会把整份种子数据回滚掉，页面就全空了
    db.close()


def _config(tmp_path: Path, db_path: Path) -> Path:
    """真实 config.yaml 的副本，只改路径。手搓一份最小配置必然会漏字段，
    而 `load_settings` 的跨字段校验正是我们不想绕过的那一层。"""
    raw = yaml.safe_load((PROJECT / "config.yaml").read_text(encoding="utf-8"))
    raw["paths"] = {
        "data_store": str(tmp_path),
        "logs": str(tmp_path / "logs"),
        "reports": str(tmp_path / "reports"),
        "database": str(db_path),
        "raw_cache": str(tmp_path / "cache"),
    }
    path = tmp_path / "ui.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _cache(cache_dir: Path) -> None:
    """一份只够算调仓日的指数表：**39 个交易日，最后一天是 2025-12-22**。

    序号 38 → 38 % 20 = 18 → 下一个调仓日还有 2 个交易日，即 12-24。这个数必须
    从日历里数出来，不能由测试自己猜——所以连"还有几天"的断言都打在它上面。

    指数代码故意用 999999：与基准 000905 不同，策略健康度那一页不会因为它
    忽然多出一条曲线（那条断言跟这里无关）。
    """
    import pandas as pd

    end = date.fromisoformat(DAY)
    days, cursor = [], end
    while len(days) < 39:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    cache_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": pd.to_datetime(list(reversed(days))),
                  "code": "999999", "close": 1000.0}).to_parquet(cache_dir / "index.parquet")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    import streamlit as st

    tmp = tmp_path_factory.mktemp("ui")
    db_path = tmp / "ui.db"
    _seed(db_path)

    config = _config(tmp, db_path)
    _cache(tmp / "cache")
    import os

    previous = os.environ.get("AQUANT_CONFIG")
    os.environ["AQUANT_CONFIG"] = str(config)
    st.cache_resource.clear()            # 别让上一个测试的配置留在缓存里（界面会读到错库）
    try:
        at = AppTest.from_file(APP_FILE, default_timeout=120)
        at.run()
        assert not at.exception, f"首屏抛异常：{at.exception}"
        yield at
    finally:
        if previous is None:
            os.environ.pop("AQUANT_CONFIG", None)
        else:
            os.environ["AQUANT_CONFIG"] = previous
        st.cache_resource.clear()


def _open(app: AppTest, page: str) -> AppTest:
    app.sidebar.radio[0].set_value(page)
    app.run()
    assert not app.exception, f"「{page}」渲染失败：{app.exception}"
    return app


def _text(app: AppTest) -> str:
    """页面上所有能读的文字。比逐个元素找省事，也比只看 exception 严格。"""
    parts = [str(x.value) for x in app.markdown]
    parts += [str(x.value) for x in app.caption]
    parts += [str(x.value) for x in app.success]
    parts += [str(x.value) for x in app.warning]
    parts += [str(x.value) for x in app.error]
    parts += [str(x.value) for x in app.info]
    return " ".join(parts)


def _metrics(app: AppTest) -> dict[str, str]:
    return {m.label: str(m.value) for m in app.metric}


def _frames(app: AppTest) -> list:
    return [getattr(x, "value", None) for x in app.dataframe]


def _frame_text(app: AppTest) -> str:
    """所有表格的文字。`Styler`（替补区那两段要上底色）要用 `.data` 还原成 DataFrame。"""
    parts = []
    for element in app.dataframe:
        value = getattr(element, "value", None)
        data = getattr(value, "data", value)          # Styler → 底层 DataFrame
        parts.append(data.to_string() if hasattr(data, "to_string") else str(data))
    return " ".join(parts)


# ---------------------------------------------------------------- 逐页核对
def test_task_board_reads_today_and_flags_the_failure(app):
    _open(app, "任务调度")
    metrics = _metrics(app)
    assert metrics["交易日"] == DAY
    assert metrics["失败 / 阻塞"] == "1 / 0"
    assert metrics["完成"] == "10 项" and metrics["跳过"] == "0 项"
    # backup 失败要同时出现在页面上和告警里，而不是只留在数据库里
    assert "磁盘写满" in _text(app)
    assert any("任务失败" in str(e.value) for e in app.error)


def test_task_board_lists_every_task(app):
    import pandas as pd

    from core.scheduler import TASKS

    _open(app, "任务调度")
    boards = [f for f in _frames(app) if isinstance(f, pd.DataFrame) and "任务" in f.columns]
    assert boards, "任务表没画出来"
    assert len(boards[0]) == len(TASKS)


def test_screen_page_shows_the_candidate_window(app):
    _open(app, "股票选股")
    metrics = _metrics(app)
    assert metrics["交易日"] == DAY
    assert metrics["候选（前 40 名）"] == "40 只"
    assert metrics["持仓"] == "1 只"
    # 未买原因在库里是"排名不在候选内"，页面上必须把这句话带出来
    assert "排名不在候选内" in _frame_text(app)
    # 41～60 名必须是"替补区"，而不是和候选内混在一列里
    assert "替补区" in _frame_text(app)


def test_sim_page_shows_positions_and_fills(app):
    _open(app, "模拟交易")
    metrics = _metrics(app)
    assert metrics["可用现金"] == "20,000.00"
    assert metrics["总资产"] == "50,105.55"
    assert "累计成交费用 10.00 元" in _text(app)     # 两笔各 5 元
    fills = _frame_text(app)
    assert "排名下跌" in fills                       # 卖出原因
    assert "000001" in fills                         # 持仓还在表里


def test_sim_page_opens_with_the_rebalance_plan(app):
    """页首是调仓计划：还有几天、卖几只、几个空位、可动用多少钱。

    "还有 2 个交易日"这个数不是写死的——它由 `_cache()` 那份 39 天的日历算出
    （序号 38 % 20 = 18），而“约 12-24”是工作日估算。两个数必须同时出现：
    日期给人排期，交易日数才是准的。
    """
    _open(app, "模拟交易")
    metrics = _metrics(app)
    assert metrics["下一个调仓日"] == "还有 2 个交易日"
    assert metrics["计划卖出"] == "0 只"            # 000001 名次 1，还在候选内
    assert metrics["买入空位"] == "5 个"            # 6 − 手里这 1 只
    assert metrics["可动用资金"] == "20,000"        # 不卖就只剩现金，且不拿 0 充数

    text = _text(app)
    assert "2025-12-24" in text                     # 估算日期（markdown 里带 ** 粗体标记）
    assert "这两张表是顺序，不是名单" in text

    # 候选按名次排。持仓 000001 不在名次表里（种子数据的名次 1 是 600000），
    # 所以它不会被当成候选跳过——名次 1～5 正好填满 5 个空位。
    import pandas as pd

    frames = [f for f in _frames(app) if isinstance(f, pd.DataFrame) and "轮次" in f.columns]
    assert frames, "买入表没画出来"
    assert list(frames[0]["名次"]) == [1, 2, 3, 4, 5]
    # 没有 prices.parquet 就不给预算——写 0 元会被读成“这只票不值得买”
    assert "取不到最近收盘价" in _frame_text(app)


def test_home_page_points_at_the_next_rebalance_day(app):
    """首页只放一行：调仓日还有几天。清单在「模拟交易」，但入口得看得见。"""
    _open(app, "首页")
    text = _text(app)
    assert "还有 2 个交易日" in text
    assert "调仓计划" in text


def test_review_page_pairs_the_round_trip(app):
    _open(app, "交易复盘")
    metrics = _metrics(app)
    assert metrics["完整来回"] == "1 笔"
    assert metrics["胜率"] == "100.0%"
    assert metrics["净盈亏"] == "+90.00 元"      # 卖出 1100−5，买入 1000+5
    tables = _frame_text(app)
    assert "排名下跌" in tables                  # 离场原因归到了自己那一组
    assert "行业集中度" in tables                # 被放弃的信号


def test_review_page_counts_holding_days(app):
    import pandas as pd

    _open(app, "交易复盘")
    frames = [f for f in _frames(app) if isinstance(f, pd.DataFrame) and "持有天数" in f.columns]
    assert frames, "逐笔来回表没画出来"
    assert int(frames[0].iloc[0]["持有天数"]) == 3      # 12-19 → 12-22


def test_cost_page_is_not_annualised_on_a_two_day_account(app):
    _open(app, "成本与执行看板")
    metrics = _metrics(app)
    assert metrics["累计成交"] == "2 笔"
    # 费用 10 元 + 滑点 2100×0.08% = 1.68 元，除成交额 2100 元
    assert metrics["单笔往返成本率"] == "0.556%"
    text = _text(app)
    assert "不足 20 天，年化三项一律不填" in text or "样本只有" in text
    assert "门 8" in text


def test_health_page_says_it_needs_more_days(app):
    _open(app, "策略健康度")
    text = _text(app)
    assert "20 日超额" in _metrics(app)
    assert _metrics(app)["20 日超额"] == "—"
    assert "天数不够" in text


def test_ai_page_stays_loudly_off(app):
    _open(app, "AI 分析")
    assert "AI 未启用" in _text(app)
    assert "现有记录：0 条" in _text(app)
