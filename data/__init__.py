# Copyright https://aquantai.hongsu.top/

"""数据层：底层表存储与（后续）数据源适配器。

当前只有 `cache.py`。适配器（`market_provider` / `stock_universe` / `adjust_factor`
/ `industry_map` / `data_validator` / `calendar`，见第四章）按第一阶段后半段分步补齐，
补的顺序是"股票池 → 复权因子 → 校验"，因为策略层只需要前两个就能跑起来。
"""

from __future__ import annotations

from data.cache import CacheError, FrameStore, ParquetStore, atomic_write_frame, read_frame

__all__ = [
    "CacheError",
    "FrameStore",
    "ParquetStore",
    "atomic_write_frame",
    "read_frame",
]
