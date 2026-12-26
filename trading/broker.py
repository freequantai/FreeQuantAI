# Copyright https://aquantai.hongsu.top/

"""10.3 撮合与 10.4 费用：把一张挂单换成"成交了什么价、多少股、多少费"。

撮合只做**判定**，不动账户：`match()` 拿到成交日（T+1）的那根 bar，返回一个
不可变的 `MatchResult`；过账由调用方交给 `AccountState`。分开的理由是"错在判定"
与"错在记账"必须能分开测——把它们揉成一个函数之后，一次失败要同时怀疑两个地方。

## 价格与费用的四条口径

1. **成交价来自 T+1 开盘价，不是 T 日收盘价**（10.3）。用 T 日收盘价成交是最典型的
   未来函数：收盘价要到收盘后才知道，而信号也是收盘后才产生。
2. **滑点体现在成交价上，不进费率表**（10.4）。买入 `×(1+0.08%)`、卖出 `×(1−0.08%)`，
   取整到 0.01 且夹在涨跌停之间。
3. **费用按成交额算，最低佣金 5 元**。单笔 8,333 元时佣金只有 2.5 元，被 5 元地板托住——
   这是 10.4 里"单笔金额越小、固定成本占比越高"那条曲线的来源，也是 8.2 单只金额
   下限 5,333 元的理由。
4. **买入要检查钱够不够，卖出不用。** 卖出增加了现金；买入在资金不足时按整手向下
   减一手，减到 0 就撤单，不"借用"冻结资金。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from core.settings import CostConfig, Settings, TradingRules
from trading import rules

__all__ = ["MatchResult", "match", "estimate_fee", "affordable_qty", "order_amount"]


@dataclass(frozen=True)
class MatchResult:
    """一次撮合的结论。`filled=False` 时 `reason` 必有值，原样写进订单/风控事件。"""

    filled: bool
    qty: int = 0
    price: float | None = None
    fee: float = 0.0
    reason: str = ""
    limited: bool = False
    at_limit: str | None = None

    @property
    def amount(self) -> float:
        return round(self.qty * float(self.price or 0.0), 2)


def order_amount(qty: int, price: float) -> float:
    return round(int(qty) * float(price), 2)


def estimate_fee(side: str, amount: float, cost: CostConfig) -> float:
    """按成交额估费用。买/卖用不同的费率组合（印花税只在卖出收）。"""
    if str(side).upper() == "BUY":
        return round(cost.buy_fee(amount), 2)
    return round(cost.sell_fee(amount), 2)


def affordable_qty(qty: int, price: float, available_cash: float, cost: CostConfig,
                   lot: int = 100) -> int:
    """资金不足时按整手向下减，返回**买得起**的手数×lot。减到 0 返回 0。"""
    lots = int(qty) // int(lot)
    while lots > 0:
        amount = lots * int(lot) * float(price)
        if amount + cost.buy_fee(amount) <= float(available_cash) + 1e-9:
            return lots * int(lot)
        lots -= 1
    return 0


def match(side: str, qty: int, bar: Mapping[str, Any] | None, *,
          settings: Settings, code: str = "", is_st: bool = False,
          board: str | None = None, available_cash: float | None = None,
          when=None, limit_price: float | None = None) -> MatchResult:
    """9.2 的成交判定 + 10.3 的滑点 + 10.4 的费用，一次算完。

    `available_cash` 给了就在买入方向做资金约束（`affordable_qty`）；不给就按委托
    数量撮合——卖出方向与"核对该不该成交"的场景不需要它。

    `is_st` 保留但**不再由调用方决定**：候选带里本来就同时含 10% 与 5%（见
    `rules.limit_ratios()`），命中哪一档由开盘价自己说。这样"ST 的 5% 带"不再依赖
    一个源端从来没有的标记（7.2）。

    `when` 是**成交日**。涨跌幅比例随板块与时代变（创业板 2020-08-24 由 10% 变 20%），
    所以候选带不能只按代码定；不传按现行制度算，回测必须传。

    `limit_price` 是 10.3a 的开关：给了就按可成交限价单判（成交价 = 开盘价或限价，
    滑点不参与），不给就是 10.3 的"开盘价 ± 滑点"。调用方只在 `trading.limit_orders`
    打开时才传，所以默认路径逐字节不变。
    """
    trading: TradingRules = settings.trading
    cost: CostConfig = settings.cost
    side = str(side).upper()

    prev_close = None
    if bar is not None:
        raw = bar.get("prev_close_raw") if hasattr(bar, "get") else None
        if raw is not None and not (isinstance(raw, float) and math.isnan(raw)):
            prev_close = float(raw)
    ratio = rules.limit_ratio(code, trading, is_st=is_st, board=board)

    decision = rules.decide_fill(
        side, bar,
        prev_close_raw=prev_close,
        ratio=ratio,
        ratios=rules.limit_ratios(code, trading, board=board, when=when),
        slippage_rate=cost.slippage_rate,
        tick=trading.price_tick,
        limit_tolerance=trading.limit_tolerance,
        lot=trading.board_lot,
        limit_price=limit_price,
    )
    if not decision.fillable:
        return MatchResult(False, reason=decision.reason, at_limit=decision.at_limit)

    price = float(decision.price)
    filled_qty = int(qty)
    if side == "BUY" and available_cash is not None:
        filled_qty = affordable_qty(filled_qty, price, available_cash, cost, trading.board_lot)
        if filled_qty <= 0:
            return MatchResult(
                False,
                reason=f"资金不足：可用 {float(available_cash):,.2f} 买不起 1 手"
                       f"（{price:.2f} 元 × {trading.board_lot} 股）",
                limited=decision.limited,
            )

    fee = estimate_fee(side, order_amount(filled_qty, price), cost)
    return MatchResult(
        True, qty=filled_qty, price=price, fee=fee,
        limited=decision.limited, at_limit=decision.at_limit,
    )
