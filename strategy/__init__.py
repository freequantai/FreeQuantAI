# Copyright https://aquantai.hongsu.top/

"""策略层（第七章）：股票池、因子、合成、调仓、择时。

这一层只做**计算**，不做 IO。数据从 `core.data_portal.DataPortal` 取、结果由
`database.repository.Repository` 落库——两条边界都留在外面，是因为同一套因子要能
在回测（Clock.backtest）与实盘（Clock.live）里跑出完全一样的结果，唯一的差别只该
是"谁的时钟"。一旦这里开始自己读文件或写库，那条差别就不再是唯一的了。

文件分工（2.4）：

- `universe.py`   7.2 的硬条件 + 11.9 的按日落库
- `factors.py`    7.4 的五个因子，纯函数，输入 as-of 宽表
- `composite.py`  7.5 的排名、winsorize、方向统一、加权合成
- `engine.py`     把上面三步串成"某一天算一遍并落库 `daily_universe`"

`rebalance.py`（7.6 缓冲带）与 `market_timing.py`（7.8 MA60）在第三阶段接进来：
它们需要"当前持仓"，而持仓是阶段三的产物。
"""

from __future__ import annotations

__all__: list[str] = []
