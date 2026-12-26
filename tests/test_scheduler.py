# Copyright https://aquantai.hongsu.top/

"""调度器（`core/scheduler.py`）的五条硬要求。

第十三章的要求不是"能定时跑"，而是**跑错的时候能被发现**。所以这里不测算因子、
不测撮合——那些在各自的测试里。这里钉住的是调度器自己的判断：

1. 表结构与依赖必须能对上第十三章，且依赖只能往前指（否则顺序就是假的）；
2. 幂等：同一天第二次跑，一项都不许重复执行；
3. 依赖：上游失败，下游必须 BLOCKED，不能拿残缺数据往下算；
4. `SKIPPED` 不是失败：非调仓日、AI 关闭不能让后面的任务一起停；
5. 失败最多 3 次就当日终局，第 4 次不许再调实现。

全部用桩函数替换 `_task_*`：调度器的价值在判断，不在它调用了什么。
"""

from __future__ import annotations

import os
import threading
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest
import yaml

from core.scheduler import (MAX_ATTEMPTS, TASKS, ProcessLock, Scheduler,
                            SchedulerLocked)
from core.settings import load_settings
from data.cache import FrameStore
from database.db import Database

PROJECT = Path(__file__).resolve().parent.parent
REAL_CONFIG = PROJECT / "config.yaml"

# conftest 的合成行情：2020-01-02/03/06/07/08/09 六个交易日；01-04 是周六。
TRADING_DAY = date(2020, 1, 6)
SATURDAY = date(2020, 1, 4)


def _settings(tmp_path: Path):
    """真配置、假路径：库与报告进 tmp_path，缓存不碰（本测试用 FrameStore）。"""
    raw = yaml.safe_load(REAL_CONFIG.read_text(encoding="utf-8"))
    raw["paths"] = {
        "data_store": "data_store",
        "logs": "logs",
        "reports": "reports",
        "database": "data_store/aquant.db",
        "raw_cache": "cache",
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    settings = load_settings(path)
    settings.paths.ensure_dirs()
    return settings


class Harness:
    """把 `_task_*` 全换成桩，记录"谁真的被执行了"。"""

    def __init__(self, tmp_path: Path, frames) -> None:
        self.settings = _settings(tmp_path)
        self.db = Database.open(self.settings.paths.database)
        self.db.init()
        self.scheduler = Scheduler(self.settings, self.db, FrameStore(frames),
                                   lock_path=tmp_path / "scheduler.lock")
        self.calls: list[str] = []
        self.plan: dict[str, tuple[str, str] | Exception] = {}
        self._install()

    def _install(self) -> None:
        for task in TASKS:
            setattr(self.scheduler, f"_task_{task.name}", self._make(task.name))

    def _make(self, name: str):
        def impl(day):
            self.calls.append(name)
            action = self.plan.get(name, ("DONE", f"{name} 完成"))
            if isinstance(action, Exception):
                raise action
            return action
        return impl

    def run(self, day=TRADING_DAY, **kwargs):
        return self.scheduler.run_day(day, **kwargs)

    def close(self) -> None:
        self.db.close()


@pytest.fixture()
def harness(tmp_path, frames):
    h = Harness(tmp_path, frames)
    yield h
    h.close()


# ---------------------------------------------------------------- 1. 表与依赖
def test_the_timetable_matches_chapter_thirteen():
    assert [t.name for t in TASKS] == [
        "system", "calendar", "close_data", "screen", "candidates", "regime",
        "orders", "ai_shadow", "account", "daily_report", "backup",
    ]
    assert [t.at for t in TASKS] == sorted(t.at for t in TASKS)
    assert TASKS[0].at == "08:30" and TASKS[-2].at == "18:00"


def test_dependencies_only_point_backwards():
    seen: list[str] = []
    for task in TASKS:
        for dep in task.deps:
            assert dep in seen, f"{task.name} 依赖了后面（或不存在）的 {dep}"
        seen.append(task.name)


# ---------------------------------------------------------------- 2. 幂等
def test_second_run_on_the_same_day_executes_nothing(harness):
    first = harness.run()
    assert [r.status for r in first] == ["DONE"] * len(TASKS)
    assert harness.calls == [t.name for t in TASKS]

    harness.calls.clear()
    second = harness.run()
    assert [r.status for r in second] == ["DONE"] * len(TASKS)
    assert all("幂等" in r.detail for r in second)
    assert harness.calls == []          # 一项都没有再执行


def test_force_reruns_even_when_done(harness):
    harness.run()
    harness.calls.clear()
    harness.run(force=True)
    assert harness.calls == [t.name for t in TASKS]


def test_a_task_left_running_by_a_kill_is_rerun(harness):
    """13 章第 6 条：程序被杀之后要能从断点接着跑。

    现场是这样造出来的：跑到 15:10 时按 Stop-Process，库里留着
    `close_data / RUNNING / attempts=1`，然后同一条命令重启。
    重启时前面已 DONE 的一行都不许再跑，而这条 RUNNING 必须补跑——
    把 RUNNING 当成"做过了"，那一天的行情就永远缺一块，下游全是空名单。
    """
    day = TRADING_DAY
    harness.run()
    harness.calls.clear()

    conn = harness.scheduler.db.conn
    conn.execute("UPDATE task_runs SET status = 'RUNNING', finished_at = NULL, detail = NULL"
                 " WHERE trade_date = ? AND task = 'close_data'", (str(day),))
    conn.commit()

    results = harness.run()
    assert harness.calls == ["close_data"]                 # 只补跑断掉的那一项
    statuses = {r.task: r.status for r in results}
    assert statuses["close_data"] == "DONE"
    assert statuses["account"] == "DONE" and "幂等" in next(
        r.detail for r in results if r.task == "account")

    row = conn.execute("SELECT status, attempts FROM task_runs"
                       " WHERE trade_date = ? AND task = 'close_data'", (str(day),)).fetchone()
    assert row["status"] == "DONE"
    assert int(row["attempts"]) == 2                       # 被杀的那次算一次尝试


# ---------------------------------------------------------------- 3. 依赖
def test_upstream_failure_blocks_the_whole_chain(harness):
    harness.plan["close_data"] = RuntimeError("行情没到")
    results = {r.task: r for r in harness.run()}

    assert results["close_data"].status == "FAILED"
    for downstream in ("screen", "candidates", "regime", "orders",
                       "account", "daily_report", "backup"):
        assert results[downstream].status == "BLOCKED", downstream
        assert "上游未完成" in results[downstream].detail
    # 上游坏了，下游一行都不许跑
    assert "screen" not in harness.calls and "orders" not in harness.calls


def test_a_skipped_dependency_still_lets_downstream_run(harness):
    """非调仓日/基准不够都记 SKIPPED。若把 SKIPPED 当失败，撮合会天天停。"""
    harness.plan["regime"] = ("SKIPPED", "基准只有 3 天，MA60 算不出来")
    results = {r.task: r for r in harness.run()}

    assert results["regime"].status == "SKIPPED"
    assert results["orders"].status == "DONE"       # orders 依赖 regime
    assert "orders" in harness.calls


def test_blocked_is_recorded_in_the_database_not_only_in_memory(harness):
    harness.plan["screen"] = RuntimeError("入池只有 12 只")
    harness.run()
    rows = {r["task"]: r for r in harness.scheduler.repo.task_runs(TRADING_DAY)}
    assert rows["screen"]["status"] == "FAILED"
    assert rows["candidates"]["status"] == "BLOCKED"
    assert "screen" in rows["candidates"]["detail"]


# ---------------------------------------------------------------- 4. 重试上限
def test_three_attempts_then_give_up(harness):
    harness.plan["close_data"] = RuntimeError("一直失败")
    statuses = []
    for _ in range(MAX_ATTEMPTS + 1):
        results = {r.task: r for r in harness.run()}
        statuses.append(results["close_data"].detail)

    record = harness.scheduler.repo.task_run(TRADING_DAY, "close_data")
    assert record["status"] == "FAILED"
    assert int(record["attempts"]) == MAX_ATTEMPTS
    assert "当日终局" in statuses[-1]
    # 第 4 次没有再调实现：失败三次就是终局，不是"每分钟再试一次"
    assert harness.calls.count("close_data") == MAX_ATTEMPTS


# ---------------------------------------------------------------- 5. 休市
def test_a_market_holiday_marks_every_task_skipped_without_running(harness):
    results = harness.run(SATURDAY)
    assert len(results) == len(TASKS)
    assert {r.status for r in results} == {"SKIPPED"}
    assert harness.calls == []
    record = harness.scheduler.repo.task_run(SATURDAY, "screen")
    assert record["status"] == "SKIPPED" and "休市" in record["detail"]


# ---------------------------------------------------------------- 6. 进程锁
def test_the_lock_refuses_a_second_scheduler(tmp_path):
    path = tmp_path / "scheduler.lock"
    first = ProcessLock(path)
    first.acquire()
    try:
        with pytest.raises(SchedulerLocked):
            ProcessLock(path).acquire()
    finally:
        first.release()
    # 释放之后必须能再抢到，否则一次崩溃会让调度器永久起不来
    again = ProcessLock(path)
    again.acquire()
    again.release()


def test_the_lock_is_released_when_the_owner_dies(tmp_path):
    """进程被杀时操作系统释放文件句柄，所以不需要额外的过期时间。"""
    path = tmp_path / "scheduler.lock"
    result: list[str] = []

    def child() -> None:
        lock = ProcessLock(path)
        try:
            lock.acquire()
        except SchedulerLocked:
            result.append("locked")
            return
        result.append("acquired")

    thread = threading.Thread(target=child)
    thread.start()
    thread.join()
    # 子线程结束即释放：主线程随后能拿到锁
    lock = ProcessLock(path)
    lock.acquire()
    lock.release()
    assert result == ["acquired"]


def test_the_refusal_names_the_holder_and_never_suggests_deleting_the_file(tmp_path):
    """这锁现在守的是"这一本账有没有写者"，被 `tools/paper_step.py` 挡下也会走到这里。

    所以拒绝语里必须做两件事：把持有者是谁说出来（锁文件里那行 `PID 时间`），
    以及**明确不要删文件**——锁挂在文件句柄上，删文件不会释放那一把，只会让下一个
    进程顺利建出一把新锁，两个写者同时以为自己是唯一的那个。
    """
    path = tmp_path / "scheduler.lock"
    first = ProcessLock(path)
    first.acquire()
    try:
        assert first.owner().split()[0] == str(os.getpid())
        with pytest.raises(SchedulerLocked) as caught:
            ProcessLock(path).acquire()
    finally:
        first.release()
    message = str(caught.value)
    assert str(os.getpid()) in message          # 认人
    assert "不要删" in message                  # 别把锁当成残留文件
    again = ProcessLock(path)
    again.acquire()
    again.release()


def test_the_owner_stamp_survives_a_release_so_it_can_still_be_looked_up(tmp_path):
    """释放不清空那一行：事后要查"那一天是谁在写"，只能靠它。"""
    path = tmp_path / "scheduler.lock"
    lock = ProcessLock(path)
    lock.acquire()
    lock.release()
    assert ProcessLock(path).owner().split()[0] == str(os.getpid())


# ---------------------------------------------------------------- 7. 到点判断
def test_wait_until_does_not_sleep_when_the_time_has_passed(harness, monkeypatch):
    def boom(seconds):                      # pragma: no cover - 走到这里就是错
        raise AssertionError(f"不该睡 {seconds} 秒")

    monkeypatch.setattr("core.scheduler.time.sleep", boom)
    harness.scheduler._wait_until("08:30", datetime(2020, 1, 6, 9, 0))


# ---------------------------------------------------------------- 8. 状态表
def test_status_shows_every_task_even_before_it_ever_ran(harness):
    rows = harness.scheduler.status(TRADING_DAY)
    assert [r["task"] for r in rows] == [t.name for t in TASKS]
    assert {r["status"] for r in rows} == {"未运行"}

    harness.run()
    rows = harness.scheduler.status(TRADING_DAY)
    assert {r["status"] for r in rows} == {"DONE"}
    assert all(r["finished_at"] for r in rows)


# ---------------------------------------------------------------- 9. 只跑指定项
def test_only_limits_the_run_without_touching_others(harness):
    results = harness.run(only=["system"])
    assert [r.task for r in results] == ["system"]
    assert harness.calls == ["system"]


# ---------------------------------------------------------------- 10. 大缺口
def test_close_data_refuses_to_backfill_a_huge_gap(tmp_path):
    """15:10 的任务不该偷偷跑一个小时的回填：明确拒绝，并把该跑的命令打出来。

    这条守的是"看起来在自动更新、其实卡死一整晚"——回填是个该单独跑、看得见
    进度的活儿，塞进每日任务里两个都不成立。
    """
    from data.cache import ParquetStore, atomic_write_frame

    settings = _settings(tmp_path)
    db = Database.open(settings.paths.database)
    db.init()
    store = ParquetStore(tmp_path / "cache")
    atomic_write_frame(pd.DataFrame([{
        "date": pd.Timestamp("2020-01-06"), "code": "000001", "open": 1.0,
        "high": 1.0, "low": 1.0, "close": 1.0, "amount": 1.0,
    }]), store.table_path("prices"))

    scheduler = Scheduler(settings, db, store, fetch=True,
                          lock_path=tmp_path / "scheduler.lock")
    with pytest.raises(RuntimeError) as exc:
        scheduler._task_close_data(date(2020, 3, 2))       # 缺口 56 天
    assert "超过自动回填上限" in str(exc.value)
    assert "python -m data.update --end 2020-03-02" in str(exc.value)
    db.close()


def test_the_auto_fetch_takes_the_exchange_channel(monkeypatch, tmp_path):
    """单日缺口的自动补，来源必须是交易所。

    2026-11-28 之前的实现直接走 `research/fetch.py` 那条子进程通道：调度器这一路
    绕开了 `data.update --source` 的默认值，于是"取数不再问第三方"只对命令行成立，
    白天自动补的那一跳还在问。这条用例钉住的是**走哪条通道**，不是取到几行。
    """
    import core.scheduler as scheduler_module
    from data.cache import ParquetStore, atomic_write_frame
    from data.sources import listing

    settings = _settings(tmp_path)
    db = Database.open(settings.paths.database)
    db.init()
    store = ParquetStore(tmp_path / "cache")
    atomic_write_frame(pd.DataFrame([{
        "date": pd.Timestamp("2020-01-03"), "code": "000001", "open": 1.0,
        "high": 1.0, "low": 1.0, "close": 1.0, "amount": 1.0,
    }]), store.table_path("prices"))
    atomic_write_frame(pd.DataFrame([{
        "code": "000001", "name": "平安银行", "list_date": pd.Timestamp("1991-04-03"),
        "delist_date": pd.NaT, "board": "主板",
    }]), store.table_path("universe"))

    class Done:
        rows = 12
        note = ""

    seen: dict = {}

    def fake_update(store_, target, codes, day):
        seen.update(target=target, codes=list(codes), day=day)
        return Done()

    monkeypatch.setattr(scheduler_module, "exchange_update", fake_update)
    monkeypatch.setattr(listing, "fetch", lambda **kw: pd.DataFrame([{"code": "000001"}]))
    monkeypatch.setattr(listing, "refresh", lambda store_, frame: 1)

    scheduler = Scheduler(settings, db, store, fetch=True,
                          lock_path=tmp_path / "scheduler.lock")
    # 取数之后缓存仍然缺口（假 update 没写行），所以任务必然失败——这里要的是它
    # **怎么失败**：失败在"补完还是缺"，而不是"没有 universe"或"问了别的来源"。
    with pytest.raises(RuntimeError, match="增量更新后仍缺"):
        scheduler._task_close_data(date(2020, 1, 6))
    assert seen["day"] == date(2020, 1, 6)
    assert seen["codes"] == ["000001"]
    assert seen["target"] == store.dir
    db.close()
