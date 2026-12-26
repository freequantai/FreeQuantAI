# Copyright https://aquantai.hongsu.top/

"""`tools.mobile_api`：手机端只读接口。

为什么值得单测：这个进程会把持仓与净值暴露到组网里，三件事错了比没有接口更糟——
① 鉴权漏了（谁都能读）、② 只读退化成可写（一次误写就在账本留下一行无法解释的数）、
③ 缺数据时补零（把"没有"说成"0"）。所以这里的断言分成三组，分别钉死这三条。

刻意用合成账本：真实库有 3 GB、229 天，测起来慢且失败时说不清是接口错了还是数据变了。
真实库由 `logs/_mobile_verify.py` 打真靶（40 条断言，跑在 127.0.0.1:8788）。
"""
from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest
import requests

from tools import mobile_api

SCHEMA = """
CREATE TABLE account (
    id INTEGER PRIMARY KEY, initial_cash REAL, cash REAL, frozen_cash REAL,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE daily_equity (
    trade_date TEXT PRIMARY KEY, cash REAL, market_value REAL,
    total_value REAL, pnl REAL, cumulative_return REAL
);
CREATE TABLE positions (
    code TEXT PRIMARY KEY, qty INTEGER, sellable_qty INTEGER, avg_cost REAL,
    last_price REAL, market_value REAL, buy_date TEXT, updated_at TEXT
);
CREATE TABLE trades (
    id INTEGER PRIMARY KEY, order_id INTEGER, code TEXT, side TEXT,
    price REAL, qty INTEGER, fee REAL, traded_at TEXT
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY, code TEXT, side TEXT, qty INTEGER, price REAL,
    filled_qty INTEGER, avg_fill_price REAL, fee REAL, status TEXT, reason TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE order_attempts (
    id INTEGER PRIMARY KEY, attempted_at TEXT, code TEXT, side TEXT, qty INTEGER,
    rejected_by TEXT, value REAL, threshold REAL, note TEXT
);
CREATE TABLE daily_universe (
    trade_date TEXT, code TEXT, score REAL, rank INTEGER,
    in_candidates INTEGER, buy_signal INTEGER, skip_reason TEXT
);
"""


def _make_ledger(path: Path) -> None:
    """三天、两只持仓的合成账本。数字刻意能口算：

    01-02 全现金 100,000 → 01-05 涨到 110,000 → 01-06 回到 100,000。
    于是当日涨跌 -10,000、当前回撤 -9.09%、峰值 110,000 出现在 01-05。
    """
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("INSERT INTO account VALUES (1, 100000.0, 40000.0, 0.0, '2026-01-01', '2026-01-06')")
    con.executemany("INSERT INTO daily_equity VALUES (?,?,?,?,?,?)", [
        ("2026-01-02", 100000.0, 0.0, 100000.0, 0.0, 0.0),
        ("2026-01-05", 40000.0, 70000.0, 110000.0, 10000.0, 0.10),
        ("2026-01-06", 40000.0, 60000.0, 100000.0, 0.0, 0.0),
    ])
    con.executemany("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?)", [
        ("600001", 1000, 1000, 20.0, 25.0, 25000.0, "2026-01-02", "2026-01-06"),
        ("300750", 1000, 0, 30.0, 35.0, 35000.0, "2026-01-05", "2026-01-06"),
    ])
    con.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)", [
        (2, 11, "300750", "BUY", 30.0, 1000, 5.0, "2026-01-05"),
        (1, 10, "600001", "BUY", 20.0, 1000, 5.0, "2026-01-02"),
    ])
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
        (11, "300750", "BUY", 1000, 30.0, 1000, 30.0, 5.0, "FILLED", None,
         "2026-01-05 09:31", "2026-01-05 09:35"),
        (12, "000001", "BUY", 500, 12.0, 0, None, 0.0, "NEW", None,
         "2026-01-06 09:31", "2026-01-06 09:31"),
    ])
    con.execute("INSERT INTO order_attempts VALUES (1, '2026-01-06 09:32', '000001', 'BUY', 500, "
                "'cash', 6000.0, 4000.0, '现金不足，差 2000')")
    con.executemany("INSERT INTO daily_universe VALUES (?,?,?,?,?,?,?)", [
        # 前一日：不该被 watchlist 取到
        ("2026-01-05", "600001", 0.10, 1, 1, 1, None),
        # 最新交易日
        ("2026-01-06", "600001", 0.90, 1, 1, 0, None),
        ("2026-01-06", "000001", 0.80, 2, 1, 0, None),
        ("2026-01-06", "300750", 0.70, 3, 0, 0, "已持有"),
    ])
    con.commit()
    con.close()


def _make_universe(path: Path) -> None:
    pd.DataFrame([
        {"code": "600001", "name": "邯郸钢铁"},
        {"code": "300750", "name": "宁德时代"},
        {"code": "000001", "name": "平安银行"},
    ]).to_parquet(path, index=False)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_SELF = object()          # 哨兵：区分"没传 token"与"故意传空 token"


class Env:
    """一套临时目录 + 一个真跑起来的 uvicorn。"""

    def __init__(self, root: Path, token: str = "test-token-123", settings=None):
        self.root = root
        self.token = token
        self.db = root / "aquant.db"
        self.paths = mobile_api.Paths(
            database=self.db,
            reports=root / "reports",
            logs=root / "logs",
            cache=root / "cache",
            day_log=root / "day_log.md",
            backup=root / "backup",
            universe=root / "universe.parquet",
            settings=settings,
        )
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self._server = None
        self._thread = None

    def start(self):
        import uvicorn
        app = mobile_api.build_app(self.paths, self.token)
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port,
                                log_level="warning", access_log=False)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 15
        while time.time() < deadline:
            if self._server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("uvicorn 没能在 15 秒内起来")

    def stop(self):
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)

    # 便捷方法：默认带 token；显式传 token="" 才是不带
    def get(self, path: str, token: str | None = _SELF):
        headers = {"X-Auth-Token": self.token if token is _SELF else token}
        headers = {k: v for k, v in headers.items() if v is not None}
        return requests.get(f"{self.base}{path}", headers=headers, timeout=10)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("mobile")
    _make_ledger(root / "aquant.db")
    _make_universe(root / "universe.parquet")
    (root / "reports" / "daily").mkdir(parents=True)
    (root / "reports" / "daily" / "2025-12-31.md").write_text(
        "# 日报\n\n- 滚动 IC（21 个截面）均值 **+0.113**\n- 同期基准 中证500：+3.27%　超额 **+3.41pp**\n"
        "- 当前回撤 -5.48%\n\n## 八、空仓归因\n正文\n",
        encoding="utf-8")
    (root / "logs").mkdir()
    (root / "runs.jsonl").write_text(
        json.dumps({"at": "2026-01-05T19:00:00+08:00", "status": "ok", "day": "2026-01-05"}) + "\n"
        + json.dumps({"at": "2026-01-06T19:00:00+08:00", "status": "ok", "day": "2026-01-06"}) + "\n",
        encoding="utf-8")
    (root / "shadow.jsonl").write_text(
        "\n".join(json.dumps({"status": "ok", "through": d}) for d in
                 ("2026-01-02", "2026-01-05", "2026-01-05", "2026-01-06")) + "\n",
        encoding="utf-8")
    (root / "day_log.md").write_text(
        "| 运行日 | 结果 | 备注 |\n| --- | --- | --- |\n"
        "| 2026-01-05 | 成功 | 账本 01-02 → 01-05 |\n"
        "| 2026-01-06 | 成功 | 账本 01-05 → 01-06 |\n",
        encoding="utf-8")

    instance = Env(root).start()
    yield instance
    instance.stop()


# ---------------------------------------------------------------- ① 鉴权

def test_health_is_open_but_says_token_is_needed(env):
    body = env.get("/api/health").json()
    assert body["ok"] is True
    assert body["requires_token"] is True


def test_data_endpoints_need_a_token(env):
    response = requests.get(f"{env.base}/api/summary", timeout=10)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "MOBILE-401"


def test_wrong_token_is_rejected(env):
    response = env.get("/api/summary", token="not-the-token")
    assert response.status_code == 401


def test_token_can_arrive_as_bearer(env):
    response = requests.get(f"{env.base}/api/summary",
                            headers={"Authorization": f"Bearer {env.token}"}, timeout=10)
    assert response.status_code == 200


def test_audit_log_records_requests_without_the_token(env):
    env.get("/api/summary")
    log = env.paths.logs / "mobile_api.jsonl"
    text = log.read_text(encoding="utf-8")
    assert "/api/summary" in text
    # 日志经常被复制粘贴出去，token 绝不能出现在里面
    assert env.token not in text
    assert json.loads(text.splitlines()[-1])["status"] == 200


# ---------------------------------------------------------------- ② 只读

def test_connection_refuses_writes(env):
    """`mode=ro` + `query_only` 的净效果：写操作在连接层就被拒。"""
    with mobile_api.read_only(env.db) as con:
        with pytest.raises(sqlite3.OperationalError):
            con.execute("DELETE FROM account")


def test_missing_ledger_is_503_not_an_empty_page(tmp_path):
    with pytest.raises(mobile_api.ApiError) as caught:
        with mobile_api.read_only(tmp_path / "nope.db"):
            pass
    assert caught.value.status == 503
    assert caught.value.code == "MOBILE-503"


def test_only_get_is_allowed(env):
    for method in ("post", "put", "patch", "delete"):
        response = getattr(requests, method)(f"{env.base}/api/summary",
                                            headers={"X-Auth-Token": env.token}, timeout=10)
        assert response.status_code == 405, method


def test_unknown_path_is_404_json(env):
    response = env.get("/api/nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MOBILE-404"


# ---------------------------------------------------------------- ③ 数字

def test_summary_is_the_ledger_not_a_recalculation(env):
    body = env.get("/api/summary").json()
    data = body["data"]
    assert body["meta"]["read_only"] is True

    equity = data["equity"]
    assert equity["trade_date"] == "2026-01-06"
    assert equity["prev_trade_date"] == "2026-01-05"
    assert equity["total_value"] == pytest.approx(100000.0)
    assert equity["pnl"] == pytest.approx(0.0)
    assert equity["cumulative_return_pct"] == pytest.approx(0.0)
    assert equity["day_change"] == pytest.approx(-10000.0)
    # 接口把百分比统一四舍五入到 4 位（-9.0909 而不是 -9.090909...），
    # 所以这里用 abs 容差，不用 rel——否则 1e-6 的相对误差反而比舍入更严。
    assert equity["day_change_pct"] == pytest.approx(-10000 / 110000 * 100, abs=1e-4)
    assert equity["peak_value"] == pytest.approx(110000.0)
    assert equity["peak_date"] == "2026-01-05"
    assert equity["drawdown_pct"] == pytest.approx(-10000 / 110000 * 100, abs=1e-4)
    assert equity["days"] == 3
    assert equity["since"] == "2026-01-02"

    assert data["account"]["initial_cash"] == pytest.approx(100000.0)
    assert data["account"]["cash"] == pytest.approx(40000.0)

    exposure = data["exposure"]
    assert exposure["positions"] == 2
    assert exposure["market_value"] == pytest.approx(60000.0)
    assert exposure["exposure_pct"] == pytest.approx(60.0)


def test_drawdown_uses_the_peak_known_at_that_time(env):
    """逐日回撤必须以**当时**的峰值为分母。

    这是最容易悄悄搞错的一处：拿最后才知道的峰值套回历史，看起来只是数字不同，
    实际是把"事后才知道的信息"写进了一条本该如实反映当天的序列。
    """
    series = [{"trade_date": f"d{i}", "total_value": v}
              for i, v in enumerate([100.0, 120.0, 90.0, 110.0, 60.0])]
    out = mobile_api._drawdown(series)
    assert [row["peak"] for row in out] == [100.0, 120.0, 120.0, 120.0, 120.0]
    assert out[0]["drawdown_pct"] == pytest.approx(0.0)
    assert out[2]["drawdown_pct"] == pytest.approx((90 / 120 - 1) * 100)
    assert out[4]["drawdown_pct"] == pytest.approx(-50.0)


def test_positions_carry_names_and_cost_basis(env):
    data = env.get("/api/positions").json()["data"]
    assert data["count"] == 2
    by_code = {item["code"]: item for item in data["items"]}
    hold = by_code["600001"]
    assert hold["name"] == "邯郸钢铁"          # 名字来自 universe.parquet
    assert hold["cost_value"] == pytest.approx(20000.0)
    assert hold["unrealized"] == pytest.approx(5000.0)
    assert hold["unrealized_pct"] == pytest.approx(25.0)
    # 300750 的 35 > 30，但卖出前不可卖：sellable_qty 必须原样透出
    assert by_code["300750"]["sellable_qty"] == 0


def test_names_are_decoration_not_a_dependency(tmp_path):
    """universe.parquet 缺失时接口照常工作，只是 name 为 null——不能因此 500。"""
    missing = tmp_path / "no-such-universe.parquet"
    assert mobile_api._names(missing) == {}


def test_equity_clips_to_the_requested_window(env):
    data = env.get("/api/equity?days=2").json()["data"]
    assert data["days"] == 2
    assert data["total_days"] == 3
    assert [row["trade_date"] for row in data["items"]] == ["2026-01-05", "2026-01-06"]
    assert "drawdown_pct" in data["items"][-1]


def test_equity_asks_for_more_than_it_has(env):
    data = env.get("/api/equity?days=500").json()["data"]
    assert data["days"] == 3


def test_trades_are_newest_first(env):
    data = env.get("/api/trades?limit=1").json()["data"]
    assert data["count"] == 1
    trade = data["items"][0]
    assert trade["traded_at"] == "2026-01-05"
    assert trade["name"] == "宁德时代"
    assert trade["amount"] == pytest.approx(30000.0)


def test_orders_split_pending_from_history(env):
    pending = env.get("/api/orders").json()["data"]
    assert [o["id"] for o in pending["orders"]] == [12]      # 只有 NEW 那张
    everything = env.get("/api/orders?state=all").json()["data"]
    assert {o["status"] for o in everything["orders"]} == {"FILLED", "NEW"}
    # 建仓被拒的原因要透出，否则"为什么没买"永远说不清
    assert everything["unfilled_attempts"][0]["rejected_by"] == "cash"


def test_watchlist_is_the_latest_day_and_marks_holdings(env):
    data = env.get("/api/watchlist?limit=10").json()["data"]
    assert data["trade_date"] == "2026-01-06"      # 不是 01-05
    by_code = {item["code"]: item for item in data["items"]}
    assert by_code["600001"]["held"] is True
    assert by_code["000001"]["held"] is False
    assert [item["rank"] for item in data["items"]] == [1, 2, 3]


# ---------------------------------------------------------------- ④ 调仓计划

ROOT = Path(__file__).resolve().parents[1]


def _plan_settings():
    """阈值一律取仓库里的 config.yaml——测试不自己编一套 7.6 / 8.2 的数。

    这也正是接口的做法（`Paths.from_settings`），差值只有一个：这里显式传进去，
    免得测试跟着"当前工作目录"漂。
    """
    from core.settings import load_settings
    return load_settings(str(ROOT / "config.yaml"))


def _make_plan_ledger(path: Path) -> None:
    """四个交易日、两只持仓的合成账本：

    - 600001 名次 1 → 候选内，留着；
    - 300002 名次 130（> sell_rank 120）→ 调仓日按缓冲区卖出；
    - 000001 名次 2、没有持仓 → 是唯一能买的空位。

    净值日 = 行情末日 = 2026-01-06，它在四天日历里的序号是 3——"还有几天"因此
    可以由 `rule.rebalance_days - 3` 算出来，与 config.yaml 的取值无关。
    """
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("INSERT INTO account VALUES (1, 50000.0, 4000.0, 0.0, '2026-01-01', '2026-01-06')")
    con.executemany("INSERT INTO daily_equity VALUES (?,?,?,?,?,?)", [
        ("2026-01-01", 50000.0, 0.0, 50000.0, 0.0, 0.0),
        ("2026-01-02", 44000.0, 6000.0, 50000.0, 0.0, 0.0),
        ("2026-01-05", 44000.0, 6000.0, 50000.0, 0.0, 0.0),
        ("2026-01-06", 4000.0, 46000.0, 50000.0, 0.0, 0.0),
    ])
    con.executemany("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?)", [
        ("600001", 1000, 1000, 20.0, 25.0, 25000.0, "2025-12-01", "2026-01-06"),
        ("300002", 500, 500, 40.0, 42.0, 21000.0, "2025-12-01", "2026-01-06"),
    ])
    con.executemany("INSERT INTO daily_universe VALUES (?,?,?,?,?,?,?)", [
        ("2026-01-06", "600001", 0.90, 1, 1, 0, None),
        ("2026-01-06", "000001", 0.80, 2, 1, 0, None),
        ("2026-01-06", "300002", 0.10, 130, 0, 0, None),
    ])
    con.commit()
    con.close()


def _make_plan_cache(cache: Path) -> None:
    """行情缓存：日历要 `date` 一列，候选预算要净值日的 `close_raw`。"""
    cache.mkdir(parents=True, exist_ok=True)
    days = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-05", "2026-01-06"])
    rows = [{"date": day, "code": code, "close": close, "close_raw": close}
            for day in days
            for code, close in (("600001", 25.0), ("000001", 12.0), ("300002", 42.0))]
    pd.DataFrame(rows).to_parquet(cache / "prices.parquet", index=False)
    pd.DataFrame({"date": days}).to_parquet(cache / "index.parquet", index=False)


@pytest.fixture(scope="module")
def plan_env(tmp_path_factory):
    root = tmp_path_factory.mktemp("mobile_plan")
    _make_plan_ledger(root / "aquant.db")
    _make_plan_cache(root / "cache")
    pd.DataFrame([
        {"code": "600001", "name": "邯郸钢铁"},
        {"code": "000001", "name": "平安银行"},
        {"code": "300002", "name": "某某高科"},
    ]).to_parquet(root / "universe.parquet", index=False)
    (root / "logs").mkdir()
    (root / "reports" / "daily").mkdir(parents=True)
    instance = Env(root, settings=_plan_settings()).start()
    yield instance
    instance.stop()


def test_plan_counts_down_in_trading_days_not_calendar_days(plan_env):
    body = plan_env.get("/api/plan").json()["data"]
    rule = body["rule"]
    assert body["day"] == "2026-01-06"                 # 锚点 = 净值日与行情末日里较晚的
    assert body["rank_day"] == "2026-01-06"
    assert body["is_today"] is False
    assert body["trading_days_left"] == rule["rebalance_days"] - 3
    assert body["next_day"] is not None and body["next_day"] > body["day"]
    assert body["calendar_days"] == 4
    assert body["missing"] is None


def test_plan_sells_carry_the_rule_that_triggers_them(plan_env):
    body = plan_env.get("/api/plan").json()["data"]
    assert [row["code"] for row in body["sells"]] == ["300002"]
    row = body["sells"][0]
    assert row["name"] == "某某高科"
    assert row["advice"] == "待调仓日卖出"
    assert row["sell_qty"] == 500                      # 整仓，不是只卖可卖那部分
    assert row["price"] == pytest.approx(42.0)
    assert "130" in row["reason"] and "缓冲区" in row["reason"]
    assert body["proceeds"] == pytest.approx(21000.0)  # 回款按最近收盘价估


def test_plan_buys_are_priced_from_the_close_and_sized_by_8_2(plan_env):
    body = plan_env.get("/api/plan").json()["data"]
    rule = body["rule"]
    assert body["slots"] == rule["max_holdings"] - 1   # 2 只持仓 − 卖出 1 只 + 无挂单
    assert [row["code"] for row in body["candidates"]] == ["000001"]
    row = body["candidates"][0]
    assert row["price"] == pytest.approx(12.0)
    assert row["qty"] % 100 == 0 and row["qty"] > 0    # 整手
    assert rule["amount_min"] <= row["amount"] <= rule["amount_max"]
    # `why` 空串是正常的：预算按 8.2 走通时没有额外话要说（桌面端这时显示"按 8.2 的整手预算"）
    assert row["round"] == "候选内" and row["why"] == ""


def test_plan_keeps_the_held_stock_that_is_still_in_the_candidate_band(plan_env):
    body = plan_env.get("/api/plan").json()["data"]
    keeps = {row["code"]: row for row in body["keeps"]}
    assert keeps["600001"]["advice"] == "持有·候选内"
    assert keeps["600001"]["reason"].startswith("名次 1")


def test_plan_carries_the_same_disclaimer_as_the_desktop(plan_env):
    """桌面端与手机端的那句话必须同源，否则改一边另一边就成了旧口径。"""
    from core.rebalance_plan import DISCLAIMER

    body = plan_env.get("/api/plan").json()["data"]
    assert body["disclaimer"] == DISCLAIMER
    assert DISCLAIMER.startswith("这两张表是顺序，不是名单")


def test_plan_without_settings_refuses_to_invent_thresholds(env):
    """没带 config.yaml 时回 503，而不是拿默认值凑一张看起来正常的计划。"""
    con = sqlite3.connect(env.paths.database)
    con.row_factory = sqlite3.Row
    try:
        with pytest.raises(mobile_api.ApiError) as caught:
            mobile_api.plan(con, env.paths)             # env 的 Paths 没有 settings
    finally:
        con.close()
    assert caught.value.status == 503
    assert caught.value.code == "MOBILE-503"


def test_plan_without_a_calendar_still_lists_the_book_and_says_what_is_missing(tmp_path, plan_env):
    """行情缓存没了：调仓日算不出来（-1），但"卖什么"是账本事实，照样给。"""
    empty = tmp_path / "no_cache"
    empty.mkdir()
    paths = mobile_api.Paths(
        database=plan_env.paths.database, reports=plan_env.paths.reports,
        logs=plan_env.paths.logs, cache=empty,
        day_log=plan_env.paths.day_log, backup=plan_env.paths.backup,
        universe=plan_env.paths.universe, settings=_plan_settings())
    con = sqlite3.connect(paths.database)
    con.row_factory = sqlite3.Row          # 与接口里的 `read_only()` 同一个行工厂
    try:
        body = mobile_api.plan(con, paths)
    finally:
        con.close()
    assert body["trading_days_left"] == -1
    assert body["day"] == "2026-01-06"                 # 锚点退回净值日，不编一个"今天"
    assert body["next_day"] is None
    assert "交易日历" in body["missing"]
    assert any("没有交易日历" in note for note in body["notes"])
    assert [row["code"] for row in body["sells"]] == ["300002"]


# ---------------------------------------------------------------- 参数校验

@pytest.mark.parametrize("query", ["days=abc", "days=0", "days=99999", "days=1.5"])
def test_bad_days_is_400(env, query):
    response = env.get(f"/api/equity?{query}")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "MOBILE-400"


@pytest.mark.parametrize("query", ["limit=0", "limit=501", "limit=x"])
def test_bad_limit_is_400(env, query):
    assert env.get(f"/api/trades?{query}").status_code == 400


# ---------------------------------------------------------------- /status 与 /report

def test_status_reads_the_day_log_not_a_guess(env):
    data = env.get("/api/status").json()["data"]
    assert data["database"]["exists"] is True
    assert data["paper_day"]["ran_on"] == "2026-01-06"
    assert data["paper_day"]["result"] == "成功"
    assert set(data) >= {"database", "paper_day", "reports"}


def test_status_survives_missing_inputs(tmp_path):
    paths = mobile_api.Paths(
        database=tmp_path / "aquant.db", reports=tmp_path / "reports", logs=tmp_path / "logs",
        cache=tmp_path / "cache", day_log=tmp_path / "no-log.md",
        backup=tmp_path / "no-backup", universe=tmp_path / "no-universe.parquet")
    data = mobile_api.status(paths)
    assert data["database"]["exists"] is False
    assert data["paper_day"]["available"] is False
    assert data["reports"]["available"] is False


def test_report_admits_how_stale_it_is(env):
    data = env.get("/api/report").json()["data"]
    assert data["date"] == "2025-12-31"
    expected = (date.today() - date(2025, 12, 31)).days
    assert data["stale_days"] == expected
    assert expected > 300          # 日报确实停更了近一年，接口要照实说
    joined = " ".join(data["highlights"])
    assert "滚动 IC" in joined and "超额" in joined


def test_no_daily_report_says_so_instead_of_pretending(tmp_path):
    data = mobile_api._report(tmp_path / "reports", date(2026, 1, 1))
    assert data["available"] is False
    assert "日报" in data["reason"]


# ---------------------------------------------------------------- 启动条件

def test_refuses_to_start_without_a_token(tmp_path, monkeypatch):
    monkeypatch.delenv("AQUANT_MOBILE_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)              # 默认 token 文件不存在
    code = mobile_api.main(["--port", "0"])
    assert code == 2
