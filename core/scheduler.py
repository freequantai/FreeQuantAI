# Copyright https://aquantai.hongsu.top/

"""第十三章：自动任务调度。

**这个模块只做一件事：决定"今天这一项要不要做、做没做成"。** 具体怎么做（算因子、
撮合、写报告）全部在 `strategy/`、`trading/`、`core/daily_report.py` 里。把两者混
在一起，任何一个任务的失败都会长成另一种形状，而调度器首先要能回答的是
"今天是哪一步停的"。

第十三章的四条硬要求，逐条落在这里：

1. **幂等**：任务开始前查 `task_runs`（11.14），当天已 DONE 就直接跳过。
2. **互斥**：进程启动时抢一个文件锁（`ProcessLock`）。抢不到说明另一个调度进程
   还活着，直接退出——两个调度器同时跑，比不跑更糟。
3. **不无限重试**：失败记原因，`attempts` 到 3 就是当日终局，下游全部 BLOCKED。
4. **依赖显式**：`Task.deps` 是数据，不是注释。上游没成功，下游一行都不许跑——
   以残缺数据跑完全流程，产出的是一份"看起来正常"的候选名单，事后极难发现。

再加两条本项目自己的约定：

- **`SKIPPED` 与 `BLOCKED` 必须分开**。前者是"今天不需要做"（非调仓日、AI 关闭），
  下游照常；后者是"上游挂了"，下游必须一起停。
- **交易日由数据决定**。`is_trading_day()` 查缓存里的交易日历，不查 wall clock：
  周六手动跑一次回放，不该被当成"今天休市"。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import pandas as pd

from core.clock import Clock
from core.data_portal import DataPortal, DataPortalError
from core.settings import Settings
from data.cache import ParquetStore
from data.update import (exchange_update, gap as cache_gap, last_cached,
                         resolve_codes, single_weekday, weekdays_between)
from database.db import Database
from database.repository import Repository, RepositoryError
from strategy import engine as strategy_engine
from strategy.universe import ScreenRules, build_universe_history
from trading import engine as trading_engine

__all__ = ["Task", "TASKS", "StepResult", "SchedulerLocked", "ProcessLock",
           "Scheduler", "MAX_ATTEMPTS", "TASK_BY_NAME"]

# 13 章：失败重试上限。到 3 次就停当日的后续依赖任务，不再无限重试。
MAX_ATTEMPTS = 3

# 行情滞后多少天算"数据没更新"。与界面上的横幅同一个口径（5 个交易日 + 春节）。
STALE_DAYS = 10

# `--fetch` 允许在 15:10 的 close_data 里现场补几天。超过这个天数就不是"漏了一天"，
# 而是很久没跑——回填要跑几十分钟到几小时，塞进每日任务里会把调度卡死一整晚，
# 而且它本来就是个该单独跑、看得见进度的活儿。取 14 天：覆盖春节长假（最长约 9 天）
# 加上几天停机，足够；再多就该人来决定。
MAX_AUTO_FETCH_DAYS = 14

# 收盘行情登记的来源名（11.5 的 source 列）。取数换了通道就换这个名字，
# "这一天的行情是哪儿来的"必须能从库里查出来。
SOURCE_CACHE = "parquet-cache"


@dataclass(frozen=True)
class Task:
    """一项定时任务。`deps` 必须是**已经出现过的**任务名——顺序即执行顺序。"""

    name: str
    at: str
    title: str
    deps: tuple[str, ...] = ()
    note: str = ""


# 时间与内容逐条对应第十三章的表。顺序就是执行顺序：deps 只能往前指。
TASKS: tuple[Task, ...] = (
    Task("system", "08:30", "检查系统和数据服务"),
    Task("calendar", "09:00", "检查交易日历与行情准备", ("system",)),
    Task("close_data", "15:10", "获取收盘行情", ("calendar",)),
    Task("screen", "15:20", "股票池 → 因子 → 横截面排名", ("close_data",),
         note="含 13.4 的池宽检查：入池数低于前 20 日均值 90% 判为数据缺失"),
    Task("candidates", "15:40", "Top 40 候选名单与持仓排名诊断", ("screen",)),
    Task("regime", "16:00", "更新市场环境档位（中证500 vs MA60）", ("screen",)),
    Task("orders", "16:20", "撮合与订单计划", ("candidates", "regime"),
         note="买单只在调仓日生成；开盘撮合与顺延补位必须每天都跑（10.3 / 9.2）"),
    Task("ai_shadow", "16:40", "AI 影子模式分析", ("candidates",)),
    Task("account", "17:00", "更新账户报告", ("orders",)),
    Task("daily_report", "18:00", "生成每日复盘与因子健康度", ("account",)),
    Task("backup", "18:20", "数据库备份（保留 30 天）", ("daily_report",),
         note="14.3 的要求，不在 13 章的时间里，但不做就没有「程序异常恢复」的底"),
)

TASK_BY_NAME: dict[str, Task] = {t.name: t for t in TASKS}


class SchedulerLocked(RuntimeError):
    """另一个**写进程**还没退出：可能是调度器，也可能是 `tools/paper_step.py`。"""


@dataclass
class StepResult:
    task: str
    title: str
    status: str          # DONE / FAILED / SKIPPED / BLOCKED
    detail: str = ""
    seconds: float = 0.0


class ProcessLock:
    """跨进程的写者锁。Windows 用 `msvcrt`，其它平台退回 `fcntl`。

    锁必须由**文件句柄**持有：进程被杀时操作系统会释放它，所以"上次是不是崩了"
    不需要额外的过期时间判断。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._handle = None

    @property
    def owner_path(self) -> Path:
        """持有者那一行的落脚处：锁文件旁边加一个 `.owner`。"""
        return self.path.with_name(self.path.name + ".owner")

    def owner(self) -> str:
        """持有者是谁（`PID 时间 进程名`）。空串＝没记下或者读不到。

        **为什么不直接写在锁文件里**：Windows 的字节锁让被锁的那段连本进程的其它句柄
        都读不了（`msvcrt.locking` 就是这规矩），于是 PID 写在锁文件里，恰恰在抢不到
        锁、最需要它的时候读不出来。实测过：`owner()` 返回空串。所以锁文件只留一个
        可锁的字节，身份写在旁边这个文件里。

        它是**给人看的**，不承担互斥：崩掉的进程会留下一行过时的记录，判"谁在写"
        仍然只能看锁本身抢不抢得到。
        """
        try:
            return self.owner_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _stamp_owner(self) -> None:
        """记下这一行。写不进去不影响互斥——诊断信息不许让主流程失败。"""
        name = Path(sys.argv[0] or "python").name
        if name.startswith("-"):       # `python -c ...` 时 argv[0] 是 "-c"，认不出人
            name = "python"
        try:
            self.owner_path.write_text(
                f"{os.getpid()} {datetime.now():%Y-%m-%d %H:%M:%S} {name}\n",
                encoding="utf-8")
        except OSError:
            pass

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            handle.seek(0)
            handle.write("0")          # 至少要有一个字节可锁
            handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:                      # pragma: no cover - 本项目只跑 Windows
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            owner = self.owner()
            handle.close()
            raise SchedulerLocked(
                f"{self.path} 已被另一个写进程持有（{exc}）"
                + (f"，里面写着 `{owner}`" if owner else "")
                # 这两句都是踩过才写的：锁挂在**文件句柄**上，持有者退出时由操作系统
                # 释放。删文件不会释放那一把，只会让下一个进程顺利建出一把新锁——
                # 两个写者同时以为自己是唯一的那一个。
                + "。等它跑完再来，不要删这个文件：锁挂在文件句柄上，进程退出才会释放，"
                  "删掉文件只会让下一个进程拿到一把没人真正持有的锁"
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write("0")              # 锁文件里只留那个被锁的字节，身份写在 `.owner`
        handle.flush()
        self._handle = handle
        self._stamp_owner()

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:                      # pragma: no cover
                import fcntl
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


class Scheduler:
    """把一个交易日按 13 章的顺序跑完。所有写库动作都发生在这一侧（2.3）。"""

    def __init__(self, settings: Settings, db: Database, store: ParquetStore,
                 *, log: Callable[[str], None] | None = None,
                 fetch: bool = False, lock_path: str | Path | None = None) -> None:
        self.settings = settings
        self.db = db
        self.store = store
        self.repo = Repository(db)
        self.clock = Clock.live(tz=settings.clock.timezone,
                                close_time=settings.clock.close_time,
                                open_time=settings.clock.open_time)
        self.portal = DataPortal(store, con=db.conn, clock=self.clock,
                                 benchmark_code=settings.benchmark.code,
                                 tz=settings.clock.timezone)
        self.log = log or (lambda message: None)
        self.fetch = bool(fetch)
        self.lock = ProcessLock(lock_path or (Path(settings.paths.data_store) / "scheduler.lock"))
        self._calendar_cache: dict[str, list[date]] = {}

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs) -> "Scheduler":
        settings.paths.ensure_dirs()
        db = Database.open(settings.paths.database)
        store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
        return cls(settings, db, store, **kwargs)

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "Scheduler":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ================================================================ 交易日历
    def calendar(self, as_of) -> list[date]:
        """到 `as_of` 为止的交易日历。缓存一次：一次运行里窗口不会变。"""
        key = str(pd.Timestamp(as_of).date())
        if key not in self._calendar_cache:
            self._calendar_cache[key] = self.portal.trading_days(as_of=as_of)
        return self._calendar_cache[key]

    def is_trading_day(self, day) -> bool:
        stamp = pd.Timestamp(day).date()
        return stamp in set(self.calendar(day))

    # ================================================================ 跑一天
    def run_day(self, day, *, force: bool = False, only: Sequence[str] | None = None,
                wait: bool = False, now: datetime | None = None) -> list[StepResult]:
        """跑完 `day` 这一天的全部任务。返回每一步的结果（顺序同 `TASKS`）。

        `wait=True` 是实盘模式：到点才跑（08:30 之前不做 15:10 的事）。
        `wait=False` 是回放/补跑模式：立刻按顺序跑完，时间列只用来排序。
        """
        trade_date = pd.Timestamp(day).date()
        if not self.is_trading_day(trade_date):
            return self._mark_all(trade_date, "SKIPPED", f"{trade_date} 不在交易日历里（休市）")

        results: list[StepResult] = []
        for task in TASKS:
            if only and task.name not in only:
                continue
            if wait:
                self._wait_until(task.at, now)
            results.append(self._run_task(task, trade_date, force=force))
        return results

    def run_range(self, start, end, *, force: bool = False, wait: bool = False,
                  only: Sequence[str] | None = None) -> list[StepResult]:
        """按自然日区间跑每个交易日（回放/补跑）。返回全部步骤，按日期顺序。"""
        days = [d for d in self.calendar(end) if pd.Timestamp(start).date() <= d <= pd.Timestamp(end).date()]
        out: list[StepResult] = []
        for day in days:
            self.log(f"=== {day} ===")
            out.extend(self.run_day(day, force=force, wait=wait, only=only))
        return out

    def _wait_until(self, hhmm: str, now: datetime | None) -> None:
        """到点才跑。`clock.now()` 带时区，比较前统一去掉（时间表是本地钟点）。"""
        current = (now or self.clock.now()).replace(tzinfo=None)
        target = datetime.combine(current.date(), dtime.fromisoformat(hhmm))
        if current < target:
            seconds = (target - current).total_seconds()
            self.log(f"  等到 {hhmm}（{seconds / 60:.0f} 分钟）")
            time.sleep(seconds)

    def _mark_all(self, day: date, status: str, detail: str) -> list[StepResult]:
        """整日跳过/阻塞：每一项都留一行，界面才不会显示成"什么都没发生"。"""
        out: list[StepResult] = []
        for task in TASKS:
            self.repo.start_task(day, task.name)
            self.repo.finish_task(day, task.name, status, detail=detail)
            out.append(StepResult(task.name, task.title, status, detail))
        return out

    # ================================================================ 单步
    def _run_task(self, task: Task, day: date, *, force: bool) -> StepResult:
        record = self.repo.task_run(day, task.name)

        if record and record["status"] == "DONE" and not force:
            return StepResult(task.name, task.title, "DONE",
                              f"已完成于 {record['finished_at']}，跳过（幂等）")
        if (record and record["status"] == "FAILED"
                and int(record["attempts"]) >= MAX_ATTEMPTS and not force):
            detail = (f"已失败 {record['attempts']} 次，当日终局（13 章：不无限重试）："
                      f"{record['detail'] or ''}")
            return StepResult(task.name, task.title, "FAILED", detail)

        unmet = [name for name in task.deps if not self._dep_ok(day, name)]
        if unmet:
            detail = "上游未完成：" + "、".join(unmet)
            self.repo.start_task(day, task.name)
            self.repo.finish_task(day, task.name, "BLOCKED", detail=detail)
            return StepResult(task.name, task.title, "BLOCKED", detail)

        attempts = self.repo.start_task(day, task.name)
        started = time.perf_counter()
        try:
            status, detail = getattr(self, f"_task_{task.name}")(day)
        except Exception as exc:  # noqa: BLE001 - 任何异常都要变成一条可读的失败记录
            elapsed = time.perf_counter() - started
            message = f"{type(exc).__name__}: {exc}"
            self.repo.finish_task(day, task.name, "FAILED",
                                  detail=f"第 {attempts} 次失败 · {message}")
            self.log(f"  [失败] {task.title}：{message}")
            return StepResult(task.name, task.title, "FAILED", message, elapsed)

        elapsed = time.perf_counter() - started
        self.repo.finish_task(day, task.name, status, detail=detail)
        # 日志只用 ASCII 标记：Windows 控制台默认 GBK，塞不进 ✓/✗ 就会把整次运行打断。
        mark = {"DONE": "[完成]", "SKIPPED": "[跳过]"}.get(status, f"[{status}]")
        self.log(f"  {mark} {task.title}：{detail}")
        return StepResult(task.name, task.title, status, detail, elapsed)

    def _dep_ok(self, day: date, name: str) -> bool:
        """依赖算不算满足：DONE 与 SKIPPED 都算（今天不需要做 ≠ 上游坏了）。"""
        record = self.repo.task_run(day, name)
        return bool(record) and record["status"] in ("DONE", "SKIPPED")

    # ================================================================ 任务实现
    def _task_system(self, day: date) -> tuple[str, str]:
        need = [name for name in ("prices", "index", "universe", "fundamentals")
                if not self.store.has(name)]
        if need:
            raise RuntimeError(f"缓存缺表：{'、'.join(need)}（先跑第零阶段取数）")
        missing_cols = []
        for name in ("prices", "index"):
            try:
                self.portal.columns(name)
            except Exception as exc:  # noqa: BLE001
                missing_cols.append(f"{name}: {exc}")
        if missing_cols:
            raise RuntimeError("；".join(missing_cols))
        last = last_cached(self.store)
        if last is None:
            raise RuntimeError("prices 是空的，没有行情就没有交易日")
        if last < day:
            raise RuntimeError(
                f"行情只到 {last}，缺 {day}（滞后 {(day - last).days} 天）："
                "先更新数据（python -m data.update），不要拿旧行情当今天"
            )
        tables = len(self.db.tables())
        return "DONE", f"配置 v{self.settings.version}，库 {tables} 张表，行情到 {last}"

    def _task_calendar(self, day: date) -> tuple[str, str]:
        bars = self.portal.bars(start=day, end=day, as_of=day, fields=["close_raw"])
        if bars.empty:
            raise RuntimeError(f"{day} 在缓存里一行行情都没有：交易日历与行情不一致")
        index = self.portal.benchmark(end=day, as_of=day)
        return "DONE", (f"{day} 是交易日：{bars['code'].nunique():,} 只有行情，"
                        f"基准 {len(index):,} 行")

    def _task_close_data(self, day: date) -> tuple[str, str]:
        last = last_cached(self.store)
        note = ""
        if last is None or last < day:
            if not self.fetch:
                raise RuntimeError(
                    f"缓存最后一天 {last}，缺 {day}；"
                    f"运行 `python -m data.update --end {day}`，或给调度器加 --fetch"
                )
            span = cache_gap(self.store, day) or (day, day)
            # 缺口大到这个程度就不是"昨天漏了一天"，而是很久没跑。这种回填要跑几十分钟
            # 到几小时，塞进 15:10 那个任务里等于让调度器卡死一整晚、还没有进度可看。
            # 明确拒绝，并把那条真正该跑的命令打出来。
            if (span[1] - span[0]).days + 1 > MAX_AUTO_FETCH_DAYS:
                raise RuntimeError(
                    f"缓存最后一天 {last}，缺到 {day}（{(span[1] - span[0]).days + 1} 天，"
                    f"超过自动回填上限 {MAX_AUTO_FETCH_DAYS} 天）："
                    f"先运行 `python -m data.update --end {day}` 补数据，再跑调度"
                )
            from data.sources import listing
            self.log(f"  行情缺 {last} → {day}，开始增量更新")
            # 交易所通道一次只能补一天（沪市云行情只回最近一个时段）。自动补多日的后果
            # 不是"少几天"，而是"沪市那几天静默缺行"——宽度检查看不出来，要等到回测凭空
            # 少了一半候选股才发现。所以与 `data.update` 同一条规矩：多日缺口只人工补。
            target_day = single_weekday(span[0], span[1])
            if target_day is None:
                raise RuntimeError(
                    f"缓存最后一天 {last}，缺到 {day}（{weekdays_between(span[0], span[1])} 个"
                    f"工作日）：交易所通道一次只补一天。先人工按 `--end` 逐日运行 "
                    f"`python -m data.update`，补到只剩一天，再跑调度"
                )
            # 先并池再取数：新股不在旧清单里，不并就取不到它，而且不报错。
            # 名录只加不改（交易所只列在册的票），已有行的退市日不会被抹掉。
            added = listing.refresh(self.store, listing.fetch())
            if added:
                self.log(f"  新上市股票 {added} 只并入 universe.parquet")
            result = exchange_update(self.store, self.store.dir,
                                     resolve_codes(self.store), target_day)
            note = f"（增量更新 {result.rows:,} 行）"
            if last_cached(self.store) < day:
                raise RuntimeError(f"增量更新后仍缺 {day}：{result.note or '源端没有这一天'}")

        bars = self.portal.bars(start=day, end=day, as_of=day, fields=["close_raw"])
        today = int(bars["code"].nunique())
        if today == 0:
            raise RuntimeError(f"{day} 没有任何一只股票的行情")
        previous = [d for d in self.calendar(day) if d < day]
        ratio = None
        if previous:
            prev_bars = self.portal.bars(start=previous[-1], end=previous[-1], as_of=day,
                                         fields=["close_raw"])
            prev = int(prev_bars["code"].nunique())
            if prev:
                ratio = today / prev
                if ratio < 0.9:
                    # 13.4 的同一条判据：宽度不会一天收缩 10%，收缩了就是数据缺失。
                    raise RuntimeError(
                        f"{day} 只有 {today:,} 只有行情，前一日 {previous[-1]} 有 {prev:,} 只"
                        f"（{ratio:.1%} < 90%）：判为数据缺失，当日任务终止"
                    )
        self.repo.record_market_data(
            "prices", day, str(self.store.table_path("prices")), SOURCE_CACHE, len(bars),
        )
        spread = "" if ratio is None else f"，为前一日 {ratio:.1%}"
        return "DONE", f"{day} 收盘行情 {today:,} 只 / {len(bars):,} 行{spread}{note}"

    def _task_screen(self, day: date) -> tuple[str, str]:
        rules = ScreenRules.from_settings(self.settings)
        written = build_universe_history(self.portal, self.repo, [day], rules)
        pool = self._pool_width(day)
        result = strategy_engine.compute_day(self.portal, day, self.settings)
        if result.empty:
            raise RuntimeError(f"{day} 因子面板为空：入池 {result.pool} 只，无法排名")
        rows = self.repo.save_daily_universe(result.frame)
        return "DONE", (f"{day} 入池 {result.pool:,} 只（写 {written:,} 行），"
                        f"有名次 {result.ranked:,} 只，候选 {result.candidates} 只{pool}")

    def _pool_width(self, day: date) -> str:
        """13.4：当日入池数 vs **前一个交易日**。返回一句可读的说明。

        判的是"一天之内收缩 10%"——13.4 的原文与 `_task_close_data` 的行情宽度检查
        都是这个口径。**不是**相对 20 日均值收缩 10%。两者差得很远，实测：

        - 2010-01-29~2013-12-20 建池 941 天：对前一日 <90% 的 **0** 天，
          对 20 日均值 <90% 的 **260** 天；
        - 旧库 16 年 3,867 天：对前一日 <90% 的 1 天（2015-07-08 千股停牌），
          对 20 日均值 <90% 的 477 天（12.3%）。

        原因是熊市里池子是**连续**变窄的（成交额萎缩 → 20 日均额不达标、跌停次数上升），
        20 日均值永远滞后于它，于是整段年份都会被判成"数据缺失"：screen 记 FAILED、
        下游全 BLOCKED，回测里那些日子直接没有名次。那不是数据坏了，是规则在起作用。
        慢速漂移仍然要盯，但盯它的地方是 `core/alerts.py` 的红灯（只告警、不阻断），
        不是这里。
        """
        rows = self.db.conn.execute(
            "SELECT trade_date, SUM(in_universe) AS n FROM universe_history"
            " WHERE trade_date <= ? GROUP BY trade_date ORDER BY trade_date DESC LIMIT 21",
            (str(day),),
        ).fetchall()
        if len(rows) < 2:
            return "" if not rows else "（没有前一日可比，不判定）"
        today = int(rows[0]["n"] or 0)
        base_rows = [int(r["n"] or 0) for r in rows[1:]]
        prev = base_rows[0]
        if prev <= 0:
            return "（前一日池宽为 0，冷启动不判定）"
        ratio = today / prev
        drift = today / (sum(base_rows) / len(base_rows))
        if ratio < strategy_engine.POOL_WIDTH_FLOOR:
            # 已经算完并提交了，所以这里抛错会让 screen 记成 FAILED，下游全部 BLOCKED。
            raise RuntimeError(
                f"{day} 入池 {today:,} 只，前一日 {rows[1]['trade_date']} 是 {prev:,} 只"
                f"（{ratio:.1%} < {strategy_engine.POOL_WIDTH_FLOOR:.0%}）：判为数据缺失（13.4）"
            )
        return f"，池宽为前一日的 {ratio:.0%}／20 日均值的 {drift:.0%}"

    def _task_candidates(self, day: date) -> tuple[str, str]:
        rows = self.repo.daily_universe(day)
        if not rows:
            raise RuntimeError(f"{day} 的 daily_universe 没有行：screen 没写进去")
        ranked = [r for r in rows if r["rank"] is not None]
        top = [r for r in ranked if int(r["rank"]) <= self.settings.strategy.buy_rank]
        sub = [r for r in ranked
               if self.settings.strategy.buy_rank < int(r["rank"]) <= self.settings.strategy.sub_rank]
        if not top:
            raise RuntimeError(f"{day} 候选名单为空（前 {self.settings.strategy.buy_rank} 名一只都没有）")
        holdings = self._holding_ranks(day)
        detail = {
            "top": len(top),
            "sub": len(sub),
            "best": int(top[0]["rank"]),
            "holdings": holdings,
        }
        return "DONE", json.dumps(detail, ensure_ascii=False)

    def _holding_ranks(self, day: date) -> list[dict[str, Any]]:
        """持仓诊断：每只的近 20 日排名轨迹。回答"这只还能拿多久"（12.2 第 2 视图）。"""
        try:
            account = self.repo.account()
        except RepositoryError:
            return []
        codes = [str(p["code"]) for p in self.repo.positions(int(account["id"]))]
        if not codes:
            return []
        marks = ",".join("?" for _ in codes)
        rows = self.db.conn.execute(
            f"SELECT trade_date, code, rank FROM daily_universe"
            f" WHERE code IN ({marks}) AND trade_date <= ?"
            f" ORDER BY trade_date DESC LIMIT ?",
            (*codes, str(day), len(codes) * 20),
        ).fetchall()
        track: dict[str, list[Any]] = {code: [] for code in codes}
        for row in rows:
            track.setdefault(str(row["code"]), []).append(row["rank"])
        return [
            {"code": code, "rank": ranks[0] if ranks else None,
             "worst_20d": max([r for r in ranks if r is not None], default=None),
             "days": len(ranks)}
            for code, ranks in sorted(track.items())
        ]

    def _task_regime(self, day: date) -> tuple[str, str]:
        st = self.settings.strategy
        series = self.portal.benchmark(end=day, as_of=day)
        window = series.tail(int(st.timing_ma))
        if len(window) < int(st.timing_ma):
            return "SKIPPED", f"基准只有 {len(window)} 天，MA{st.timing_ma} 算不出来"
        last = float(window.iloc[-1])
        ma = float(window.mean())
        tier = "正常" if last >= ma else "防御"
        drop = float(series.iloc[-1] / series.iloc[-min(21, len(series))] - 1.0)
        if tier == "防御" and drop <= float(st.timing_extreme_drop):
            tier = "极端"
        # 7.8.1 实测三档都不达标，所以 timing_enabled=false：这里只记档位，不改仓位。
        posture = "不改仓位（7.8 默认关闭）" if not st.timing_enabled else "按档位折算持仓数"
        return "DONE", (f"中证500 {last:,.2f} vs MA{st.timing_ma} {ma:,.2f} → {tier}；"
                        f"20 日 {drop:+.2%}；{posture}")

    def _task_orders(self, day: date) -> tuple[str, str]:
        self.repo.ensure_account(self.settings.account.initial_cash, day)
        result = trading_engine.run_session(self.portal, self.repo, day, self.settings,
                                            calendar=self.calendar(day))
        equity = result.equity
        kinds = []
        if result.rebalance:
            kinds.append("调仓日")
        if result.killed:
            kinds.append("Kill Switch")
        detail = (f"成交 {len(result.executed)} 笔，下单 {len(result.planned)} 张，"
                  f"撤单 {len(result.cancelled)}，拒绝 {len(result.rejected)}；"
                  f"总资产 {equity.get('total_value', 0):,.2f}"
                  f"（{equity.get('cumulative_return', 0):+.2%}）"
                  + (f"｜{'/'.join(kinds)}" if kinds else ""))
        if result.rejected:
            detail += f"｜首条拒绝：{result.rejected[0].get('code')} {result.rejected[0].get('by')}"
        return "DONE", detail

    def _task_ai_shadow(self, day: date) -> tuple[str, str]:
        if not self.settings.ai.enabled:
            return "SKIPPED", "AI 未启用（ai.enabled=false，5.0 的可回测模式）"
        return "SKIPPED", "影子模式在第七阶段接入（5.0 的 120 个交易日验证）"

    def _task_account(self, day: date) -> tuple[str, str]:
        row = self.db.conn.execute(
            "SELECT total_value, cash, market_value, cumulative_return FROM daily_equity"
            " WHERE trade_date = ? ORDER BY account_id LIMIT 1", (str(day),),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"{day} 没有 daily_equity：orders 没写净值，账户报告无从谈起")
        month = str(day)[:7]
        month_trades = self.db.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(fee), 0) AS fee FROM trades"
            " WHERE substr(traded_at, 1, 7) = ?", (month,),
        ).fetchone()
        total = self.db.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(fee), 0) AS fee,"
            " COALESCE(SUM(CASE WHEN side = 'BUY' THEN qty * price ELSE 0 END), 0) AS bought"
            " FROM trades"
        ).fetchone()
        cash0 = float(self.settings.account.initial_cash)
        detail = {
            "total_value": round(float(row["total_value"]), 2),
            "cumulative_return": round(float(row["cumulative_return"]), 4),
            "month_trades": int(month_trades["n"]),
            "month_fee": round(float(month_trades["fee"]), 2),
            "total_trades": int(total["n"]),
            "cost_ratio": round(float(total["fee"]) / cash0, 4) if cash0 else None,
            "turnover_used": int(total["n"]) // 2,
            "turnover_cap": 80,
        }
        return "DONE", json.dumps(detail, ensure_ascii=False)

    def _task_daily_report(self, day: date) -> tuple[str, str]:
        from core.daily_report import write_daily_report

        # 必须把 portal 传进去：没有它，报告第七章的滚动 IC 与滚动超额只能写"未算出"，
        # 而 12.8 的核心数字正是这两项——一份每天都说"未算出"的报告等于没有。
        path = write_daily_report(self.settings, self.db.conn, day, portal=self.portal)
        return "DONE", f"报告 {path}（{path.stat().st_size:,} 字节）"

    def _task_backup(self, day: date) -> tuple[str, str]:
        source = Path(self.settings.paths.database)
        target_dir = Path(self.settings.paths.data_store) / "backup"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{source.stem}-{day}.db"
        size = source.stat().st_size if source.exists() else 0
        free = shutil.disk_usage(target_dir).free
        if free < size * 1.5 + 200 * 1024 * 1024:
            raise RuntimeError(
                f"磁盘只剩 {free / 1024 ** 3:.1f} GB，库 {size / 1024 ** 3:.1f} GB："
                "备份不写，先清空间（备份失败比没有备份更糟：它会让人以为有）"
            )
        tmp = target.with_name(target.name + ".tmp")
        # 必须显式 close：`with sqlite3.connect(...)` 只提交事务、**不关连接**，
        # 在 Windows 上会留下一个打开着的 .tmp，随后的 os.replace 直接 PermissionError。
        src = sqlite3.connect(str(source))
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)                  # 走 SQLite 自己的备份接口，WAL 下也安全
        finally:
            dst.close()
            src.close()
        try:
            os.replace(tmp, target)
        except OSError as exc:
            tmp.unlink(missing_ok=True)      # 半个备份比没有备份更糟：它会被当成备份
            raise RuntimeError(f"备份落盘失败（{exc}），先查是否有进程占着备份目录") from exc
        removed = self._prune_backups(target_dir, keep_days=30, today=day, keep=target)
        return "DONE", (f"{target.name}（{target.stat().st_size / 1024 ** 2:,.1f} MB）"
                        f"，清理过期 {removed} 个")

    def _prune_backups(self, folder: Path, *, keep_days: int, today: date | None = None,
                       keep: Path | None = None) -> int:
        """按文件名里的日期删，不按 mtime：mtime 会被复制/同步工具改掉。

        基准日取**本次运行的交易日**，不是 wall clock。回放 2025-12-31 时若按今天
        剪枝，刚写出来的那份备份会被当场删掉——然后 `target.stat()` 报"文件不存在"。
        """
        cutoff = pd.Timestamp(today or date.today()).normalize() - pd.Timedelta(days=keep_days)
        removed = 0
        for path in folder.glob("*.db"):
            if keep is not None and path.resolve() == keep.resolve():
                continue                     # 刚写的那份永远留着
            parts = path.stem.split("-")
            if len(parts) < 4:
                continue
            try:
                stamp = pd.Timestamp("-".join(parts[-3:]))
            except ValueError:
                continue
            if stamp < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    # ================================================================ 状态
    def status(self, day) -> list[dict[str, Any]]:
        """今天的任务表：时间、标题、状态、尝试次数、说明。给界面和 CLI 共用。"""
        records = {r["task"]: r for r in self.repo.task_runs(day)}
        out = []
        for task in TASKS:
            record = records.get(task.name)
            out.append({
                "task": task.name,
                "at": task.at,
                "title": task.title,
                "status": record["status"] if record else "未运行",
                "attempts": int(record["attempts"]) if record else 0,
                "detail": (record["detail"] if record else None) or "",
                "finished_at": record["finished_at"] if record else None,
            })
        return out
