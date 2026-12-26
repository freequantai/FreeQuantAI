# Copyright https://aquantai.hongsu.top/

"""10.1 模拟账户：现金、冻结、持仓、成本、已实现盈亏。

**这一层不碰数据库。** 它是"账本"，不是"存储"：`from_repo()` / `save()` 是唯一的
两个 IO 口，其余全是纯算术。这样做换来三件事：

1. 回测可以直接用一个内存账本跑十几年，不必每天写一次库（第四阶段要靠这个）。
2. 现金与持仓的一致性可以在**写库之前**检查——写进去再查要读回来，中间隔着一次
   提交，出了问题分不清是算错了还是写错了。
3. 账本本身可以被 `replay()` 从成交流水重放，这是 `--reconcile` 的依据：
   "现在的持仓"与"所有成交累出来的持仓"必须相等，不相等就说明有一次成交没有过账。

## 三个必须写下来的约定

**成本含买入费用。** `avg_cost = (原持仓成本 + 成交金额 + 买入费用) ÷ 新数量`。
卖出时的已实现盈亏因此是 `(卖出价 − 平均成本) × 数量 − 卖出费用`，两次费用各算
一次、不重不漏。若成本不含费用，账面盈亏会系统性少算 0.17%（10.4 的显性费用）。

**买入加仓不重置建仓日。** T+1 只看"这批股份是哪天买的"，而老仓位早就可以卖了。
把 `buy_date` 改成今天，会让一笔已经可卖的仓位凭空冻住一个交易日——这在回测里
表现为"某天突然卖不出去"，且只在下一次加仓之后出现，极难查。

**冻结金额单独记，不从现金里扣。** 10.1 要求账户同时记"可用现金"与"冻结资金"。
下单时把钱冻住、成交时解冻并按实际成交额扣款，两者之差（滑点、多冻的部分）自然
回到可用现金。若下单就直接扣现金，未成交撤单之后要"补回去"，而补回去的时机与
金额都容易错。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping

import pandas as pd

from database.repository import Repository
from trading import rules

__all__ = ["AccountError", "Holding", "AccountState", "ReplaySummary", "replay"]


class AccountError(RuntimeError):
    """账本层面的非法操作（卖超过可卖、现金不足、平仓后仍有成交）。"""


@dataclass
class Holding:
    code: str
    qty: int
    sellable_qty: int
    avg_cost: float
    buy_date: date | None = None
    last_price: float | None = None
    reserved: int = 0          # 已下卖单、还没成交的股数（防重复卖）

    @property
    def market_value(self) -> float:
        price = float(self.last_price or self.avg_cost)
        return round(self.qty * price, 2)

    @property
    def sellable_available(self) -> int:
        return max(0, int(self.sellable_qty) - int(self.reserved))

    def unrealized_pnl(self) -> float:
        if self.last_price is None:
            return 0.0
        return round((float(self.last_price) - float(self.avg_cost)) * self.qty, 2)


@dataclass
class ReplaySummary:
    """从成交流水重放出来的累计值。`positions` 是 `code → (qty, avg_cost)`。"""

    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    positions: dict[str, tuple[int, float]] = field(default_factory=dict)


@dataclass
class AccountState:
    account_id: int
    initial_cash: float
    cash: float
    frozen_cash: float = 0.0
    holdings: dict[str, Holding] = field(default_factory=dict)
    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    # 已挂出、还没成交的**卖出**预计回款。7.6.1：A 股 T+1 只限制股份不限制资金，
    # 卖出资金当日可用，所以同一天先卖后买可以完成换手。把这份"还没到账的钱"
    # 显式记下来，比把它偷偷加进 cash 好：cash 是事实，expected_inflow 是预期，
    # 两者混在一起之后，"现金为负"到底算不算错就说不清了。
    expected_inflow: float = 0.0

    # ------------------------------------------------------------ 估值
    @property
    def available_cash(self) -> float:
        return round(self.cash + self.expected_inflow - self.frozen_cash, 2)

    def market_value(self, prices: Mapping[str, float] | None = None) -> float:
        total = 0.0
        for code, holding in self.holdings.items():
            price = None if prices is None else prices.get(code)
            if price is not None and pd.notna(price) and float(price) > 0:
                holding.last_price = float(price)
            total += holding.market_value
        return round(total, 2)

    def total_value(self, prices: Mapping[str, float] | None = None) -> float:
        return round(self.cash + self.market_value(prices), 2)

    def weight(self, code: str, prices: Mapping[str, float] | None = None) -> float:
        total = self.total_value(prices)
        if total <= 0:
            return 0.0
        holding = self.holdings.get(code)
        if holding is None:
            return 0.0
        price = None if prices is None else prices.get(code)
        if price is not None and pd.notna(price) and float(price) > 0:
            holding.last_price = float(price)
        return holding.market_value / total

    # ------------------------------------------------------------ 记账
    def mark(self, prices: Mapping[str, float]) -> None:
        """按收盘价给持仓重新估值。没有价格的（停牌）保留上一次的价格，不补 0。"""
        for code, holding in self.holdings.items():
            price = prices.get(code)
            if price is not None and pd.notna(price) and float(price) > 0:
                holding.last_price = float(price)

    def reserve(self, amount: float) -> None:
        if amount < 0:
            raise AccountError(f"冻结金额不能为负：{amount}")
        if amount > self.available_cash + 1e-9:
            raise AccountError(
                f"可用现金 {self.available_cash:,.2f} 不足，无法冻结 {amount:,.2f}"
            )
        self.frozen_cash = round(self.frozen_cash + float(amount), 2)

    def release(self, amount: float) -> None:
        self.frozen_cash = round(max(0.0, self.frozen_cash - float(amount)), 2)

    def expect(self, amount: float) -> None:
        """挂出卖单时登记预计回款（净额：已扣卖出费用）。"""
        self.expected_inflow = round(self.expected_inflow + float(amount), 2)

    def settle_expected(self, amount: float) -> None:
        """卖出成交或撤单时冲销这一笔预计回款。只冲销、不加减现金——现金由撮合结果决定。"""
        self.expected_inflow = round(self.expected_inflow - float(amount), 2)
        if abs(self.expected_inflow) < 0.005:
            self.expected_inflow = 0.0

    def apply_buy(self, code: str, qty: int, price: float, fee: float,
                  day: date, *, lot: int = 100) -> None:
        """买入过账。现金减少 `成交额 + 费用`，持仓按含费成本加权。"""
        if qty <= 0:
            raise AccountError(f"买入数量必须为正：{qty}")
        if qty % int(lot) != 0:
            raise AccountError(f"买入必须是 {lot} 股的整数倍（第九章第 2 条）：{qty}")
        amount = round(qty * float(price), 2)
        outlay = round(amount + float(fee), 2)
        if outlay > self.cash + 1e-6:
            raise AccountError(
                f"现金不足：需要 {outlay:,.2f}，可用 {self.cash:,.2f}（含冻结也不够就说明这里有错）"
            )
        holding = self.holdings.get(code)
        if holding is None:
            self.holdings[code] = Holding(
                code=code, qty=int(qty), sellable_qty=0,
                avg_cost=round(outlay / qty, 4), buy_date=day, last_price=float(price),
            )
        else:
            total_qty = holding.qty + int(qty)
            total_cost = holding.avg_cost * holding.qty + outlay
            holding.avg_cost = round(total_cost / total_qty, 4)
            holding.qty = total_qty
            holding.last_price = float(price)
            # `buy_date` 不动：老仓位不该因为加仓而重新冻结（见模块文档）。
        self.cash = round(self.cash - outlay, 2)
        self.fees_paid = round(self.fees_paid + float(fee), 2)

    def apply_sell(self, code: str, qty: int, price: float, fee: float,
                   day: date) -> float:
        """卖出过账，返回这笔的已实现盈亏。卖出可含零股（第九章第 2 条）。"""
        if qty <= 0:
            raise AccountError(f"卖出数量必须为正：{qty}")
        holding = self.holdings.get(code)
        if holding is None:
            raise AccountError(f"没有持仓却要卖出：{code}")
        if qty > holding.sellable_available:
            raise AccountError(
                f"{code} 可卖 {holding.sellable_available} 股（持仓 {holding.qty}，"
                f"冻结 {holding.reserved}），卖不出 {qty} 股——T+1 只限制卖出，不制造股份"
            )
        proceeds = round(qty * float(price), 2)
        realized = round((float(price) - holding.avg_cost) * qty - float(fee), 2)
        holding.qty -= int(qty)
        holding.sellable_qty = max(0, holding.sellable_qty - int(qty))
        holding.reserved = max(0, holding.reserved - int(qty))
        if holding.qty == 0:
            del self.holdings[code]
        self.cash = round(self.cash + proceeds - float(fee), 2)
        self.realized_pnl = round(self.realized_pnl + realized, 2)
        self.fees_paid = round(self.fees_paid + float(fee), 2)
        return realized

    def apply_dividend(self, code: str, per_share: float) -> float:
        """现金分红过账（9.3a）：现金增加 `股数 × 每股红利`，股数不变。

        成本价要一起下调：分红之后同样的市价对应更低的成本，否则这笔钱会被记成
        "将来卖出时的已实现亏损"，而它已经在现金里了——那样总资产不错，但每笔
        交易的成本口径全错。下调幅度正好等于每股红利，所以"持股市值 + 收到的现金"
        在除权前后不变。

        为什么只处理**现金**：送转要改股数，而交易所给的除权参考价里现金与股份
        是混在一起的（`rules.cash_dividend` 的文档写了为什么解不开）。分不清的
        那部分仍走 9.3 的强制卖出。
        """
        holding = self.holdings.get(code)
        if holding is None or float(per_share) <= 0:
            return 0.0
        amount = round(float(holding.qty) * float(per_share), 2)
        if amount <= 0:
            return 0.0
        holding.avg_cost = round(max(0.0, float(holding.avg_cost) - float(per_share)), 4)
        self.cash = round(self.cash + amount, 2)
        return amount

    def unreserve(self, code: str, qty: int) -> None:
        """撮合**之前**解冻这张卖单自己占用的股数。

        `reserved` 的用途是防重复卖（挂着的单不让再挂一张），但它在成交时必须先
        让开：留着的话"可卖 = 可卖数量 − 冻结"会把这张单自己排除在外，于是一张
        正常成交的卖单会被判成"卖超过可卖"。这是内存状态与它自己的记账打架，
        和买入侧的 `release(冻结金额)` 是同一件事。
        """
        holding = self.holdings.get(code)
        if holding is not None:
            holding.reserved = max(0, int(holding.reserved) - max(0, int(qty)))

    def refresh_sellable(self, day: date, t_plus: int = 1) -> None:
        """每个交易日开盘前调一次：满足 T+1 的持仓全部解锁。"""
        for holding in self.holdings.values():
            holding.sellable_qty = rules.sellable_qty(
                holding.qty, holding.sellable_qty, holding.buy_date, day, t_plus
            )

    # ------------------------------------------------------------ 一致性（8.3 第 15 条）
    def consistency(self, prices: Mapping[str, float] | None = None,
                    *, tolerance: float = 0.02) -> dict[str, Any]:
        """账户一致性检查。返回一份可打印的核对表，不抛错——判断留给调用方。

        三项：现金不为负、持仓市值与逐笔求和相等、可卖不超过持仓。
        第一项能抓住"卖出成交了但现金没加"这类错；第二项抓"某个持仓没更新价格"；
        第三项抓"T+1 被绕过"。都是只要发生就会一直错下去的类型。
        """
        issues: list[str] = []
        if self.cash < -tolerance:
            issues.append(f"现金为负：{self.cash:,.2f}")
        if self.frozen_cash < -tolerance:
            issues.append(f"冻结资金为负：{self.frozen_cash:,.2f}")
        computed = 0.0
        for holding in self.holdings.values():
            computed += holding.market_value
            if holding.sellable_qty > holding.qty:
                issues.append(f"{holding.code} 可卖 {holding.sellable_qty} > 持仓 {holding.qty}")
        market = self.market_value(prices)
        if abs(computed - market) > max(tolerance, 1e-6):
            issues.append(f"持仓市值 {market:,.2f} 与逐笔求和 {computed:,.2f} 不一致")
        return {
            "ok": not issues,
            "issues": issues,
            "cash": self.cash,
            "frozen_cash": self.frozen_cash,
            "expected_inflow": self.expected_inflow,
            "available_cash": self.available_cash,
            "market_value": market,
            "total_value": round(self.cash + market, 2),
            "holdings": len(self.holdings),
        }

    # ------------------------------------------------------------ 落库 / 读库
    @classmethod
    def from_repo(cls, repo: Repository, initial_cash: float | None = None) -> "AccountState":
        """从库里读账户与持仓。空库时按 `initial_cash` 建账户（8.1 的 50,000 元）。"""
        account = repo.account()
        state = cls(
            account_id=int(account["id"]),
            initial_cash=float(account["initial_cash"]),
            cash=float(account["cash"]),
            frozen_cash=float(account["frozen_cash"] or 0.0),
        )
        if initial_cash is not None and abs(state.initial_cash - float(initial_cash)) > 0.5:
            raise AccountError(
                f"库里的初始资金 {state.initial_cash:,.2f} 与配置 {initial_cash:,.2f} 不一致；"
                "换库文件或改配置，不要直接覆盖（会毁掉历史净值的参照）"
            )
        for row in repo.positions(state.account_id):
            state.holdings[str(row["code"])] = Holding(
                code=str(row["code"]),
                qty=int(row["qty"]),
                sellable_qty=int(row["sellable_qty"]),
                avg_cost=float(row["avg_cost"]),
                buy_date=pd.Timestamp(row["buy_date"]).date() if row["buy_date"] else None,
                last_price=None if row["last_price"] is None else float(row["last_price"]),
            )
        return state

    def save(self, repo: Repository, now: date | str) -> None:
        """把现金与持仓写回库里。

        持仓的写法是"先 upsert 再删多余"：库是唯一事实来源，内存里没有的持仓必须
        从库里消失，否则清仓之后界面上会一直挂着一个数量为 0 的仓位。
        """
        repo.update_cash(self.account_id, self.cash, self.frozen_cash, now)
        keep = set(self.holdings)
        for holding in self.holdings.values():
            repo.upsert_position(
                self.account_id, holding.code, holding.qty, holding.sellable_qty,
                holding.avg_cost, holding.buy_date or now, holding.last_price, now,
            )
        for row in repo.positions(self.account_id):
            if str(row["code"]) not in keep:
                repo.delete_position(self.account_id, str(row["code"]))

    def rows(self) -> list[dict[str, Any]]:
        """给界面/报告用的一行一只。"""
        return [
            {
                "code": h.code,
                "qty": h.qty,
                "sellable": h.sellable_qty,
                "reserved": h.reserved,
                "avg_cost": round(h.avg_cost, 4),
                "last_price": h.last_price,
                "market_value": h.market_value,
                "unrealized": h.unrealized_pnl(),
                "weight": self.weight(h.code),
            }
            for h in sorted(self.holdings.values(), key=lambda x: x.code)
        ]


# ====================================================================== 重放
def replay(trades: Iterable[Mapping[str, Any]]) -> ReplaySummary:
    """按成交流水重算持仓与已实现盈亏（平均成本法，与 `apply_buy/sell` 同口径）。

    这是 `--reconcile` 的第二条腿：库里的 `positions` 是"过账之后的结果"，
    重放是"从流水推出来的结果"。两者不相等只有两种可能——有一次成交没写进 positions，
    或者 positions 被人手动改过。两种都必须当场发现，而不是等到某天下单才发现
    账上有一只看不见的股票。
    """
    summary = ReplaySummary()
    book: dict[str, list[float]] = {}   # code -> [qty, avg_cost]
    for trade in trades:
        code = str(trade["code"])
        side = str(trade["side"]).upper()
        qty = int(trade["qty"])
        price = float(trade["price"])
        fee = float(trade["fee"] or 0.0)
        summary.fees_paid += fee
        slot = book.setdefault(code, [0, 0.0])
        if side == "BUY":
            outlay = qty * price + fee
            total = slot[0] + qty
            slot[1] = (slot[1] * slot[0] + outlay) / total
            slot[0] = total
        else:
            if qty > slot[0]:
                raise AccountError(f"成交流水里 {code} 卖出 {qty} 股，但只买过 {slot[0]} 股")
            summary.realized_pnl += (price - slot[1]) * qty - fee
            slot[0] -= qty
            if slot[0] == 0:
                book.pop(code, None)
    summary.realized_pnl = round(summary.realized_pnl, 2)
    summary.fees_paid = round(summary.fees_paid, 2)
    summary.positions = {c: (v[0], round(v[1], 4)) for c, v in book.items() if v[0] > 0}
    return summary
