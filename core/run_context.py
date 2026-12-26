# Copyright https://aquantai.hongsu.top/

"""RunContext：把"这一次运行"需要的东西装在一起。

一个 RunContext 就是一份可复现的运行现场：配置、时钟、数据入口、数据库、日志。
`main.py` 建一个、走完流程、关掉；回测（第四阶段）建一个、用同一条链路跑历史。
两者唯一的区别是时钟模式与数据源，这也是 2.2 想要的"回测与实盘同一套代码"。

刻意不做的事：
- **不做全局单例。** 全局单例在 Streamlit 里会被反复 import 但只初始化一次，
  于是"今天的"上下文被昨天的进程留在内存里（2.3 说明过调度器为什么不能放进去，
  同一个道理）。要共享就显式传参。
- **不在这里读数据。** 建上下文只准备对象，不预热行情——否则 `main.py --check`
  会为了打印一行状态把 308 MB 的 parquet 全读进来。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable

from core.clock import Clock
from core.data_portal import DataPortal
from core.settings import Settings, load_settings
from data.cache import FrameStore, ParquetStore
from database.db import Database
from database.repository import Repository

__all__ = ["RunContext", "build_context", "setup_logging"]


@dataclass
class RunContext:
    settings: Settings
    clock: Clock
    portal: DataPortal
    db: Database
    repo: Repository
    run_id: str
    started_at: datetime
    log: logging.Logger

    # ------------------------------------------------------------ 生命周期
    def close(self) -> None:
        try:
            self.db.close()
        finally:
            _detach_file_handlers(self.log)

    def __enter__(self) -> "RunContext":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------ 便捷
    def account_id(self) -> int:
        return self.repo.ensure_account(self.settings.account.initial_cash, self.clock.now())

    @property
    def is_backtest(self) -> bool:
        return self.clock.is_backtest

    def __repr__(self) -> str:
        return (
            f"RunContext(run_id={self.run_id}, {self.clock!r}, "
            f"db={self.db.path.name}, cache={self.portal.store.__class__.__name__})"
        )


def build_context(
    settings: Settings | None = None,
    mode: str = "live",
    calendar: Iterable | None = None,
    store: FrameStore | ParquetStore | None = None,
    db_path: str | Path | None = None,
) -> RunContext:
    """建一个运行上下文。

    参数
    ----
    mode : "live" | "backtest"
        `backtest` 必须同时给 `calendar`——日历不从数据里反推，因为"用行情数据
        拼出交易日历"这件事本身就可能把未来的日期带进来。
    store : 不给就用 `paths.raw_cache`（第零阶段缓存），没有则用 `paths.data_store`
    db_path : 不给就用 `paths.database`；测试传 `":memory:"`
    """
    settings = settings or load_settings()
    if db_path is None:
        settings.paths.ensure_dirs()
        db_path = settings.paths.database

    db = Database.open(db_path)
    repo = Repository(db)

    if store is None:
        cache_dir = settings.paths.raw_cache or settings.paths.data_store
        store = ParquetStore(cache_dir)

    log = setup_logging(settings, run_id_prefix=f"{mode}")
    run_id = f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"

    if mode == "backtest":
        if calendar is None:
            raise ValueError("回测模式必须给出交易日历（不从数据里反推，2.2）")
        clock = Clock.backtest(
            calendar,
            tz=settings.clock.timezone,
            close_time=settings.clock.close_time,
            open_time=settings.clock.open_time,
        )
    elif mode == "live":
        clock = Clock.live(
            tz=settings.clock.timezone,
            close_time=settings.clock.close_time,
            open_time=settings.clock.open_time,
        )
    else:
        raise ValueError(f"未知的运行模式 {mode!r}；只能是 live / backtest")

    portal = DataPortal(
        store,
        clock=clock,
        con=db.conn,
        benchmark_code=settings.benchmark.code,
        tz=settings.clock.timezone,
    )
    log.info("运行上下文已建立：mode=%s run_id=%s %r", mode, run_id, clock)
    return RunContext(
        settings=settings,
        clock=clock,
        portal=portal,
        db=db,
        repo=repo,
        run_id=run_id,
        started_at=datetime.now(),
        log=log,
    )


# ---------------------------------------------------------------- 日志
def setup_logging(settings: Settings, run_id_prefix: str = "run", level: int | None = None) -> logging.Logger:
    """控制台 + 文件双写。中文必须走 UTF-8，不能用 PowerShell 的 `>` 重定向重编码。"""
    logger = logging.getLogger("aquant")
    logger.setLevel(level or getattr(logging, str(settings.logging.get("level", "INFO")).upper(), logging.INFO))
    logger.propagate = False

    # 重复建上下文时不要叠加 handler，否则一行日志印三遍。
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(console)

    rel = settings.logging.get("file")
    if rel:
        path = Path(rel)
        path = path if path.is_absolute() else settings.paths.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(fmt)
        file_handler.set_name("aquant_file")
        logger.addHandler(file_handler)
    return logger


def _detach_file_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
