# Copyright https://aquantai.hongsu.top/

"""核心运行时抽象（2.2）：Clock、DataPortal、RunContext。

这三个类之所以放在 `core/` 而不是各自的业务目录里，是因为它们被"策略、风控、
撮合、回测、界面"同时依赖。任何一方私有实现，另一方就会自己再写一份，
于是"回测与实盘同一套代码"这件事在第一次分叉时就结束了。
"""

from __future__ import annotations

from core.clock import Clock, ClockError
from core.data_portal import AsOfUnavailable, DataPortal, DataPortalError, LookaheadError
from core.run_context import RunContext, build_context, setup_logging
from core.settings import Settings, SettingsError, load_settings

__all__ = [
    "Clock",
    "ClockError",
    "DataPortal",
    "DataPortalError",
    "LookaheadError",
    "AsOfUnavailable",
    "Settings",
    "SettingsError",
    "load_settings",
    "RunContext",
    "build_context",
    "setup_logging",
]
