# Copyright https://aquantai.hongsu.top/

"""数据库层：建库（db）、表结构（models）、读写（repository）。

第十一章的十三张表已经全部建好，但第一阶段只会往其中四张写：
`account` / `positions` / `orders` / `trades`；`daily_universe` 要等因子层（第二阶段），
`universe_history` 要等股票池落库，`ai_analysis` 在 AI 关闭时永远是空表。
"""

from __future__ import annotations

from database.db import Database, DatabaseError, SCHEMA_VERSION, connect, init_db
from database.repository import (
    ALLOWED_TRANSITIONS,
    ORDER_STATES,
    TERMINAL_STATES,
    OrderStateError,
    Repository,
    RepositoryError,
    new_id,
)

__all__ = [
    "Database",
    "DatabaseError",
    "SCHEMA_VERSION",
    "connect",
    "init_db",
    "Repository",
    "RepositoryError",
    "OrderStateError",
    "ORDER_STATES",
    "TERMINAL_STATES",
    "ALLOWED_TRANSITIONS",
    "new_id",
]
