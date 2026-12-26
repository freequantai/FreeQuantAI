# Copyright https://aquantai.hongsu.top/

"""SQLite 连接与建库。

选择 SQLite 的理由在第十一章已经给出：单机、单用户、事务足够、零运维。
这里只补三条工程约定：

1. **WAL 模式。** 展示进程（Streamlit，2.3）只读、交易进程写，两者同时打开同一个
   库是常态。默认的 rollback journal 下"读的时候不能写"，界面每 60 秒刷新一次就会
   周期性卡住 `main.py` 的写入。WAL 让读不阻塞写。
2. **`foreign_keys=ON`。** SQLite 默认**不检查**外键，这个开关不打开，`orders` 里
   挂着一个不存在的 `account_id` 也不会报错，等发现时已经错了两周。
3. **建库是幂等的。** 用 `PRAGMA user_version` 记版本，0 表示空库，等于当前版本就
   什么都不做，高于当前版本说明代码比库旧——这种情况**必须报错**，不能让旧代码
   去写新结构的表。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from database.models import MIGRATIONS, SCHEMA_V1, SCHEMA_VERSION

__all__ = ["DatabaseError", "Database", "connect", "init_db", "SCHEMA_VERSION"]


class DatabaseError(RuntimeError):
    """库版本不匹配、文件不可写等。"""


def connect(path: str | Path, *, timeout: float = 5.0) -> sqlite3.Connection:
    """打开一个连接并设好 PRAGMA。不建表——建表是 `Database.init()` 的事。"""
    target = str(path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(target, timeout=timeout)
    except sqlite3.Error as exc:
        raise DatabaseError(f"无法打开数据库 {target}：{exc}") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")   # 读不阻塞写（2.3 的两个进程）
        conn.execute("PRAGMA synchronous = NORMAL")  # WAL 下 NORMAL 只丢最后一段，不坏库
    return conn


class Database:
    """一个库 = 一个连接。`main.py` 持有它，`app.py` 只读它。"""

    def __init__(self, conn: sqlite3.Connection, path: str | Path) -> None:
        self.conn = conn
        self.path = Path(path) if str(path) != ":memory:" else Path(":memory:")

    # ------------------------------------------------------------ 生命周期
    @classmethod
    def open(cls, path: str | Path) -> "Database":
        db = cls(connect(path), path)
        db.init()
        return db

    @classmethod
    def memory(cls) -> "Database":
        """内存库，测试用。"""
        return cls.open(":memory:")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------ 建库
    def init(self) -> int:
        """建表 + 迁移（幂等）。返回当前结构版本。

        两条路径必须通向同一个结构：空库一路建到 `SCHEMA_VERSION`，旧库按
        `MIGRATIONS` 逐级补。所以升级新表只允许"往后加 DDL"，永远不改旧脚本。
        """
        version = self.schema_version
        if version == SCHEMA_VERSION:
            return version
        if version > SCHEMA_VERSION:
            raise DatabaseError(
                f"数据库结构版本 {version} 高于代码支持的 {SCHEMA_VERSION}："
                "代码比库旧，拒绝写入（升级代码或换库文件）"
            )
        if version == 0:
            self.conn.executescript(SCHEMA_V1)
            version = 1
            self.conn.execute("PRAGMA user_version = 1")
        for step in range(version + 1, SCHEMA_VERSION + 1):
            script = MIGRATIONS.get(step)
            if script is None:
                # 缺一条迁移脚本比版本号高更危险：前者会让库"看起来升级成功"，
                # 实际上少几张表，直到某天调度器说"no such table: task_runs"。
                raise DatabaseError(f"缺少升到 v{step} 的迁移脚本")
            if script.strip():
                self.conn.executescript(script)
            self.conn.execute(f"PRAGMA user_version = {step}")
        self.conn.commit()
        return SCHEMA_VERSION

    @property
    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    # ------------------------------------------------------------ 查询小工具
    def tables(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [r["name"] for r in rows]

    def has_table(self, name: str) -> bool:
        return name in self.tables()

    def row_count(self, name: str) -> int:
        if not self.has_table(name):
            raise DatabaseError(f"表 {name} 不存在")
        return int(self.conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])

    def summary(self) -> dict[str, int]:
        return {name: self.row_count(name) for name in self.tables()}

    def __repr__(self) -> str:
        return f"Database({self.path}, schema v{self.schema_version}, {len(self.tables())} tables)"


def init_db(path: str | Path) -> Database:
    """便捷入口：打开并建库。"""
    return Database.open(path)
