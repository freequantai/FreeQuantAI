# Copyright https://aquantai.hongsu.top/

"""数据库与仓储层：建库幂等、订单状态机、外键、行业版本化。

这几条不是"覆盖率测试"，每一条都对应一次真实会发生的账对不上：

- 建库不幂等 → 第二次启动把表重建，账户清零；
- 状态机不校验 → 已成交的单子被改回挂单，重复成交；
- 外键没开 → 成交挂在不存在的订单上，事后核对找不到源头；
- 行业不版本化 → 用 2026 年的行业分类解释 2015 年的持仓集中度。
"""

from __future__ import annotations

import sqlite3
from datetime import date

import pandas as pd
import pytest

from database.db import Database, DatabaseError
from database.models import SCHEMA_V1, SCHEMA_VERSION
from database.repository import OrderStateError, Repository, RepositoryError, new_id

EXPECTED_TABLES = {
    "account", "positions", "orders", "trades", "market_data", "ai_analysis",
    "daily_equity", "risk_events", "universe_history", "industry_map",
    "daily_universe", "order_attempts", "fundamental_pit",
    # v2 加的那一张：第十三章的调度器没有别的地方记"今天做过了没有"（11.14）。
    "task_runs",
    # v3 加的那一张：7.7.4 第 4 条的禁买令要跨进程记住（11.15）。
    "trade_bans",
}


@pytest.fixture()
def db():
    database = Database.memory()
    yield database


@pytest.fixture()
def repo(db) -> Repository:
    return Repository(db)


# ---------------------------------------------------------------- 建库
def test_all_fifteen_tables_exist(db):
    assert set(db.tables()) == EXPECTED_TABLES
    assert db.schema_version == SCHEMA_VERSION


def test_init_is_idempotent(tmp_path):
    path = tmp_path / "aquant.db"
    first = Database.open(path)
    first.close()
    second = Database.open(path)          # 第二次打开不能再建表
    try:
        assert set(second.tables()) == EXPECTED_TABLES
    finally:
        second.close()


def test_v1_database_upgrades_to_v2_without_losing_rows(tmp_path):
    """v1 的库要能原地升到 v2。这条守的是"账号里有 16 年回放"的那些库文件：
    迁移写错不会报错，只会让老库少一张表，直到调度器第一次跑起来才炸。"""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V1)
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO account (initial_cash, cash, created_at, updated_at)"
        " VALUES (50000, 50000, '2020-01-02 15:00:00', '2020-01-02 15:00:00')"
    )
    conn.commit()
    conn.close()

    upgraded = Database.open(path)
    try:
        assert upgraded.schema_version == SCHEMA_VERSION
        assert set(upgraded.tables()) == EXPECTED_TABLES
        assert upgraded.row_count("account") == 1      # 迁移不许清表
        assert upgraded.row_count("task_runs") == 0    # 新表必须是空的，不是重建的
    finally:
        upgraded.close()


def test_newer_schema_is_refused(tmp_path):
    path = tmp_path / "aquant.db"
    database = Database.open(path)
    database.conn.execute("PRAGMA user_version = 999")
    database.conn.commit()
    database.close()
    with pytest.raises(DatabaseError):
        Database.open(path)


# ---------------------------------------------------------------- 账户
def test_ensure_account_is_stable_and_guards_initial_cash(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02 15:00:00")
    assert repo.ensure_account(50_000.0, "2020-01-03 15:00:00") == aid
    with pytest.raises(RepositoryError):
        repo.ensure_account(100_000.0, "2020-01-04 15:00:00")   # 不许静默改初始资金
    assert repo.account()["cash"] == pytest.approx(50_000.0)


def test_update_cash_rounds_to_cents(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    repo.update_cash(aid, 41_666.6666, 0.0, "2020-01-03")
    assert repo.account()["cash"] == pytest.approx(41_666.67)


# ---------------------------------------------------------------- 持仓
def test_position_upsert_and_t_plus_one_guard(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    repo.upsert_position(aid, "600000", qty=800, sellable_qty=0, avg_cost=10.0,
                         buy_date="2020-01-02", last_price=10.3, now="2020-01-02")
    row = repo.position(aid, "600000")
    assert row["qty"] == 800 and row["sellable_qty"] == 0
    assert row["market_value"] == pytest.approx(8_240.0)

    # 次日解禁
    repo.upsert_position(aid, "600000", qty=800, sellable_qty=800, avg_cost=10.0,
                         buy_date="2020-01-02", last_price=10.6, now="2020-01-03")
    assert repo.position(aid, "600000")["sellable_qty"] == 800

    with pytest.raises(RepositoryError):
        repo.upsert_position(aid, "600000", qty=800, sellable_qty=900, avg_cost=10.0,
                             buy_date="2020-01-02")

    repo.delete_position(aid, "600000")
    assert repo.positions(aid) == []


# ---------------------------------------------------------------- 订单状态机（10.2）
def test_order_state_machine_rejects_illegal_transitions(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    oid = new_id("O")
    repo.insert_order(oid, aid, "600000", "BUY", 800, 10.0, "2020-01-02")
    with pytest.raises(OrderStateError):
        repo.update_order_status(oid, "FILLED", "2020-01-02")     # NEW 不能直接成交
    repo.update_order_status(oid, "PENDING", "2020-01-02")
    repo.update_order_status(oid, "FILLED", "2020-01-02")
    with pytest.raises(OrderStateError):
        repo.update_order_status(oid, "PENDING", "2020-01-02")    # 终态不能回退


def test_repeating_the_same_status_is_idempotent(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    oid = new_id("O")
    repo.insert_order(oid, aid, "600000", "BUY", 800, 10.0, "2020-01-02")
    repo.update_order_status(oid, "PENDING", "2020-01-02")
    repo.update_order_status(oid, "PENDING", "2020-01-02")        # 重试不报错
    assert repo.order(oid)["status"] == "PENDING"


def test_duplicate_order_id_is_refused(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    oid = new_id("O")
    repo.insert_order(oid, aid, "600000", "BUY", 800, 10.0, "2020-01-02")
    with pytest.raises(RepositoryError):
        repo.insert_order(oid, aid, "600001", "BUY", 300, 20.0, "2020-01-02")


def test_has_open_order_supports_duplicate_protection(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    assert not repo.has_open_order("600000", "BUY")
    oid = new_id("O")
    repo.insert_order(oid, aid, "600000", "BUY", 800, 10.0, "2020-01-02")
    assert repo.has_open_order("600000", "BUY")
    assert not repo.has_open_order("600000", "SELL")
    repo.update_order_status(oid, "REJECTED", "2020-01-02", reason="资金不足")
    assert not repo.has_open_order("600000", "BUY")


# ---------------------------------------------------------------- 成交与部分成交
def test_partial_fills_accumulate_and_flip_to_filled(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    oid = new_id("O")
    repo.insert_order(oid, aid, "600000", "BUY", 800, 10.0, "2020-01-02")
    repo.update_order_status(oid, "PENDING", "2020-01-02")

    repo.apply_fill(oid, price=10.0, qty=500, fee=5.0, traded_at="2020-01-03")
    row = repo.order(oid)
    assert row["status"] == "PARTIALLY_FILLED" and row["filled_qty"] == 500

    repo.apply_fill(oid, price=10.1, qty=300, fee=5.0, traded_at="2020-01-03")
    row = repo.order(oid)
    assert row["status"] == "FILLED"
    assert row["avg_fill_price"] == pytest.approx((10.0 * 500 + 10.1 * 300) / 800)
    assert row["fee"] == pytest.approx(10.0)
    assert len(repo.trades(oid)) == 2

    with pytest.raises(OrderStateError):
        repo.apply_fill(oid, price=10.2, qty=100, fee=5.0, traded_at="2020-01-04")


def test_fill_cannot_exceed_the_order(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    oid = new_id("O")
    repo.insert_order(oid, aid, "600000", "BUY", 800, 10.0, "2020-01-02")
    repo.update_order_status(oid, "PENDING", "2020-01-02")
    with pytest.raises(RepositoryError):
        repo.apply_fill(oid, price=10.0, qty=900, fee=5.0, traded_at="2020-01-03")


def test_trade_requires_an_existing_order(repo):
    # foreign_keys=ON 是显式打开的：SQLite 默认不检查外键，
    # 不打开的话这条会静默写进去，两个月后核对不上账。
    with pytest.raises(RepositoryError):
        repo.insert_trade(new_id("T"), "不存在的订单", "600000", "BUY", 10.0, 100, 5.0, "2020-01-03")


# ---------------------------------------------------------------- 净值 / 风控 / 尝试
def test_equity_series(repo):
    aid = repo.ensure_account(50_000.0, "2020-01-02")
    repo.record_equity("2020-01-02", aid, 50_000.0, 0.0, 50_000.0, 0.0, 0.0)
    repo.record_equity("2020-01-03", aid, 41_666.67, 8_400.0, 50_066.67, 66.67, 0.001333)
    repo.record_equity("2020-01-03", aid, 41_666.67, 8_500.0, 50_166.67, 66.67, 0.003333)
    series = repo.equity_series(aid)
    assert len(series) == 2                                   # 同日覆盖，不是两条
    assert series.iloc[-1] == pytest.approx(50_166.67)


def test_risk_events_and_order_attempts(repo):
    repo.record_risk_event("回撤降档", "2020-03-02 15:00:00", "回撤 21.4% ≥ 20%",
                           codes=["600000"], action="降为 1 只", payload={"dd": 0.214})
    events = repo.risk_events("回撤降档")
    assert len(events) == 1 and "21.4" in events[0]["reason"]
    assert repo.risk_events("行业上限拒绝") == []

    repo.record_order_attempt("2020-03-02 15:05:00", "600000", "BUY", 800,
                              rejected_by="单只权重", value=0.192, threshold=0.18)
    attempts = repo.order_attempts()
    assert attempts[0]["rejected_by"] == "单只权重"
    assert attempts[0]["value"] == pytest.approx(0.192)


# ---------------------------------------------------------------- 行业（11.10）
def test_industry_snapshot_versioning(repo):
    old = pd.DataFrame([
        {"code": "600001", "industry_1": "钢铁", "industry_2": "普钢"},
        {"code": "600000", "industry_1": "银行", "industry_2": "国有银行"},
    ])
    assert repo.load_industry_snapshot(old, valid_from=date(2010, 1, 1), source="t") == 2
    assert {r["code"]: r["industry_1"] for r in repo.industry_as_of("2014-06-30")}["600001"] == "钢铁"

    new = pd.DataFrame([
        {"code": "600001", "industry_1": "有色", "industry_2": "工业金属"},
        {"code": "600000", "industry_1": "银行", "industry_2": "国有银行"},
    ])
    repo.load_industry_snapshot(new, valid_from=date(2015, 1, 1), source="t")

    assert {r["code"]: r["industry_1"] for r in repo.industry_as_of("2014-12-31")}["600001"] == "钢铁"
    assert {r["code"]: r["industry_1"] for r in repo.industry_as_of("2015-01-01")}["600001"] == "有色"
    # 每只股票任一时点只能命中一条
    assert len(repo.industry_as_of("2020-01-01")) == 2


# ---------------------------------------------------------------- 财务时点（11.13）
def test_fundamental_pit_keeps_every_version(repo, frames):
    # 主键含 ann_date：首发与更正必须并存，否则"当时只看到首版"这件事就无从复现。
    assert repo.load_fundamental_pit(frames["fundamentals"], source="test") == 3

    early = repo.fundamental_pit("2020-04-01", codes="600000")
    assert len(early) == 1
    assert early[0]["roe_ttm"] == pytest.approx(0.100)
    assert early[0]["is_restated"] == 0

    later = repo.fundamental_pit("2020-07-01", codes="600000")
    assert [r["ann_date"] for r in later] == ["2020-03-31", "2020-06-30"]
    assert later[1]["is_restated"] == 1                 # 更正版被标出来，不是被覆盖
    assert later[1]["roe_ttm"] == pytest.approx(0.080)


def test_fundamental_pit_is_strict_about_the_announcement_date(repo, frames):
    repo.load_fundamental_pit(frames["fundamentals"])
    assert repo.fundamental_pit("2020-03-30") == []      # 差一天都不行
    rows = repo.fundamental_pit("2020-04-30")
    assert {r["code"] for r in rows} == {"600000", "600001"}   # 600001 在 04-28 才公告


def test_fundamental_pit_reload_is_idempotent(repo, frames):
    repo.load_fundamental_pit(frames["fundamentals"])
    repo.load_fundamental_pit(frames["fundamentals"])
    assert repo.db.row_count("fundamental_pit") == 3


# ---------------------------------------------------------------- 演练库
def test_prepare_drops_the_stale_wal_of_a_previous_run(tmp_path):
    """重建演练库时 `-wal` / `-shm` 必须跟着主库文件一起删。

    2026-11-12 的十六年回放跑到第八百天炸在 `database disk image is malformed`：
    `--prepare-from` 只 unlink 了主库文件，新复制进来的库顶着**上一次被中断的进程
    留下的 WAL** 打开，SQLite 拿旧 WAL 里的页覆盖新库的页——页号仍然合法，内容
    已经不是原来那几页，报出来的就是"库坏了"。这条钉的是"prepare 之后目标路径上
    只剩主库文件"，而不是"复制成功了"。
    """
    import sqlite3

    from tools.account_report import prepare

    source = tmp_path / "src.db"
    origin = Database.open(source)                 # 建表；prepare 之后源库必须一行不动
    Repository(origin).ensure_account(50_000.0, date(2020, 1, 1))
    origin.close()
    target = tmp_path / "dst.db"
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"dst.db{suffix}").write_bytes(b"stale")

    assert prepare(source, target, force=True, quiet=True) == 0
    assert target.exists()
    assert not (tmp_path / "dst.db-wal").exists()
    assert not (tmp_path / "dst.db-shm").exists()
    copied = sqlite3.connect(target)
    try:
        assert copied.execute("SELECT COUNT(*) FROM account").fetchone()[0] == 0
    finally:
        copied.close()
    origin = Database.open(source)
    try:
        assert origin.row_count("account") == 1      # 源库一行不动
    finally:
        origin.close()

    # 对照组：源库与目标库是同一个文件必须拒绝，否则演练会毁掉真实账户。
    assert prepare(source, source, force=True, quiet=True) == 2
    assert source.exists()
