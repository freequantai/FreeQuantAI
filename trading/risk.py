# Copyright https://aquantai.hongsu.top/

"""8.3 风控：按固定顺序执行的检查链，第一个失败即拒绝。

顺序是 8.3.4 明文规定的，不能改：

```
数据有效性 → 交易规则（停牌/涨跌停/T+1）→ 单只金额 → 单只权重
→ 总仓位 → 持仓数量 → 行业集中度 → 相关性 → 重复订单 → 账户一致性
```

**为什么顺序不能动。** 同一条信号在"数据缺一天"和"行业满了"两种情况下被拒，
对使用者的含义完全不同：前者是数据问题（今天该不该交易都要打折看），后者是
策略约束（这是设计内的成本）。顺序固定之后，`order_attempts.rejected_by` 的分布
才能当成诊断用——如果"数据有效性"占了 40%，那就该去查数据，而不是调参数。
若顺序随机，同一组信号在不同时间会因不同规则先触发，拒绝原因的统计就没有意义了
（8.3.4 原话）。

**每一条都留痕。** 拒绝返回 `Rejection`（含 `check` / 数值 / 阈值），调用方把它
写进 11.12 的 `order_attempts`。不写理由的拒绝等于没有拒绝——三个月后没人记得
"2025-12-30 那只 40 名的票为什么没买"。

**拿不到数据的规则写"未生效"，不写"通过"。** 行业分类（11.10）现在是空的，
相关性在缺 60 日历史时也算不出来。这两种情况的正确写法是 `skipped`，
它在报告里单独占一行；把它们并进"通过"会让 8.3.2 看上去已经在工作。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Mapping

import pandas as pd

from core.settings import Settings
from database.repository import Repository
from trading import broker, rules
from trading.account import Holding

__all__ = [
    "CHECK_ORDER", "BUY_ONLY_CHECKS", "Rejection", "Verdict", "Intent", "RiskContext",
    "check", "check_buy", "check_sell", "kill_switch", "resume", "is_killed",
    "detect_data_anomaly", "BUY", "SELL",
]

BUY, SELL = "BUY", "SELL"

CHECK_ORDER = (
    "数据有效性", "交易规则", "单只金额", "单只权重", "总仓位",
    "持仓数量", "行业集中度", "相关性", "重复订单", "账户一致性",
)
# 这几条只对买入有意义：卖出没有"金额下限""行业上限"这些约束。
BUY_ONLY_CHECKS = frozenset({"单只金额", "单只权重", "总仓位", "持仓数量",
                             "行业集中度", "相关性"})


@dataclass(frozen=True)
class Rejection:
    check: str
    note: str
    value: float | None = None
    threshold: float | None = None


@dataclass
class Verdict:
    allowed: bool
    rejection: Rejection | None = None
    skipped: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self.allowed


@dataclass(frozen=True)
class Intent:
    """一张**想要**下的单。`reason` 记触发条件（7.7.2 的优先级编号）。"""

    code: str
    side: str
    qty: int
    price: float
    reason: str = ""

    @property
    def amount(self) -> float:
        return round(self.qty * float(self.price), 2)


@dataclass
class RiskContext:
    """一次检查需要的全部事实。全部是**当日收盘时**已知的东西。"""

    day: date
    total_value: float
    available_cash: float
    market_value: float
    holdings: dict[str, Holding]
    prices: Mapping[str, float]
    settings: Settings
    industry: Mapping[str, tuple[str | None, str | None]] = field(default_factory=dict)
    returns: pd.DataFrame | None = None
    pending: Mapping[tuple[str, str], int] = field(default_factory=dict)
    # 今天已经挂了卖单、明天开盘就会消失的持仓。只在**买入**检查里生效：
    # `持仓数量`别把它们算进去（7.6.1 先卖后买，同一根开盘价里位置已经腾出来了），
    # `总仓位`别把它们算进去（明天它们已经是现金，不是仓位），`行业集中度`与
    # `相关性`也一样——否则一次整只换手会被自己原来的仓位挡住。
    leaving: set[str] = field(default_factory=set)
    # 8.5 / 7.8 的降档：`caps` 是允许的持仓数上限，`exposure` 是总仓位上限。
    name_cap: int | None = None
    exposure: float = 1.0

    @property
    def holdings_cap(self) -> int:
        cap = int(self.settings.risk.max_holdings)
        return cap if self.name_cap is None else max(0, min(cap, int(self.name_cap)))


def _share(amount: float, total: float) -> float:
    """占比。**不能叫 `_weight`**：`_weight` 已经是 8.3.4 里"单只权重"那一步的名字，
    同名定义会把那一步覆盖成这个纯算术函数，于是"单只权重"这条检查被静默跳过——
    而"少做一条检查"在结果上看不出来。
    """
    return amount / total if total > 0 else 0.0


# ====================================================================== 各步检查
def _data(ctx: RiskContext, intent: Intent) -> Rejection | None:
    if intent.qty <= 0:
        return Rejection("数据有效性", f"委托数量 {intent.qty} 不合法")
    if not intent.price or float(intent.price) <= 0:
        return Rejection("数据有效性", f"委托价格 {intent.price!r} 不合法")
    price = ctx.prices.get(intent.code)
    if intent.side == BUY and (price is None or pd.isna(price) or float(price) <= 0):
        return Rejection(
            "数据有效性",
            f"{intent.code} 当日没有收盘价：停牌或不在股票池，不能买",
        )
    return None


def _trading_rules(ctx: RiskContext, intent: Intent) -> Rejection | None:
    """停牌与 T+1。

    **涨跌停不在这里拦。** 9.2 判的是成交日开盘价，而下单只发生在 T 日收盘后——
    这时候 T+1 的开盘价还不存在，能拿到的最接近的信息是 T 日收盘，但用它预判
    "明天开在涨停"既不准也不该：真封住了由撮合层放弃并顺延（7.7.2），
    没封住却在下单阶段被拦下，等于凭空少买一只。这条分工写在这里，避免以后
    有人"顺手补一条涨停检查"。
    """
    holding = ctx.holdings.get(intent.code)
    if intent.side == SELL:
        if holding is None:
            return Rejection("交易规则", f"没有 {intent.code} 的持仓，不能卖")
        if intent.qty > holding.sellable_available:
            return Rejection(
                "交易规则",
                f"{intent.code} 可卖 {holding.sellable_available} 股（持仓 {holding.qty}，"
                f"冻结 {holding.reserved}），委托 {intent.qty} 股——T+1（8.3 第 10 条）",
                value=float(intent.qty), threshold=float(holding.sellable_available),
            )
        return None

    price = ctx.prices.get(intent.code)
    if price is None or pd.isna(price) or float(price) <= 0:
        return Rejection("交易规则", f"{intent.code} 当日停牌，不能买")
    return None


def _band(ctx: RiskContext) -> tuple[float, float]:
    """8.1 的单只权重区间换算成金额，`(下限, 上限)`。与 `engine.sizing_band` 同式。

    8.3.4 把"单只金额"与"单只权重"排成两步，但它们约束的是同一个数。两处各写一份，
    迟早会分叉：曾经下限写死成 5,333（绝对）、上限写成 `max(9,000, 18% × 总资产)`，
    结果总资产 3.2 万时六份各 5,333 已经超过总资产，账户在 100% 现金里躺死。
    """
    risk = ctx.settings.risk
    total = float(ctx.total_value)
    return float(risk.weight_min) * total, float(risk.weight_max) * total


def _amount(ctx: RiskContext, intent: Intent) -> Rejection | None:
    risk = ctx.settings.risk
    amount = intent.amount
    floor, ceiling = _band(ctx)
    if amount < floor - 1e-6:
        return Rejection("单只金额",
                         f"单笔 {amount:,.2f} 低于下限 {floor:,.0f}"
                         f"（8.2 第 5 步；= {risk.weight_min:.1%} × 总资产 {ctx.total_value:,.0f}）",
                         value=amount, threshold=floor)
    # 上下限与 `engine.sizing_band()` 用同一个式子：8.1 的 10.7% / 18% 是**权重**，
    # 5,333 / 9,000 只是它们在 5 万本金上的取值。写死成绝对金额会在总资产的两端
    # 各造一个死区——高端 84,112 以上"≤ 9,000"与"≥ 10.7%"无解（2025 演练：6 月
    # 总资产 85,633 之后 7 个月零成交、拒单 8,419 条），低端 3.2 万以下六份各
    # 5,333 已经超过总资产（十六年回放：2020-06-18 冻结在 31,714 元全现金）。
    if amount > ceiling + 1e-6:
        return Rejection("单只金额",
                         f"单笔 {amount:,.2f} 高于上限 {ceiling:,.0f}"
                         f"（8.2 第 6 步；= {risk.weight_max:.0%} × 总资产 {ctx.total_value:,.0f}）",
                         value=amount, threshold=ceiling)
    return None


def _weight(ctx: RiskContext, intent: Intent) -> Rejection | None:
    risk = ctx.settings.risk
    share = _share(intent.amount, ctx.total_value)
    floor, ceiling = _band(ctx)
    # 与 `_amount` 判的是同一件事，用的是同一对数：相差 1e-6 元以内的舍入不该让
    # 第 3 步放行、第 4 步拒绝，那样 `order_attempts` 里会出现"金额合规但权重不合规"
    # 的鬼记录。
    if intent.amount < floor - 1e-6:
        return Rejection("单只权重",
                         f"权重 {share:.2%} 低于下限 {risk.weight_min:.2%}（8.1）",
                         value=share, threshold=risk.weight_min)
    if intent.amount > ceiling + 1e-6:
        return Rejection("单只权重",
                         f"权重 {share:.2%} 高于上限 {risk.weight_max:.2%}（8.1 硬约束）",
                         value=share, threshold=risk.weight_max)
    return None


def _leaving_value(ctx: RiskContext) -> float:
    """今天挂了卖单的那部分市值。明天开盘先卖后买（7.6.1），所以判断"成交后仓位"
    时它已经变成现金了，不能再算在仓位里。

    少了这一步，一次**整只换手**会被自己原来的仓位挡住：手上 1 只在卖、其余 5 只
    满仓时，第 6 笔买入被算成"88% + 16% = 104%"，于是每次换手都少买一只——一年
    12 次调仓就是 12 次少买一只，账面上只表现为"现金一直闲着"。
    """
    total = 0.0
    for code in ctx.leaving:
        holding = ctx.holdings.get(code)
        if holding is None:
            continue
        price = ctx.prices.get(code)
        if price is None or pd.isna(price):
            price = holding.last_price
        total += float(holding.qty) * float(price or 0.0)
    return total


def _exposure(ctx: RiskContext, intent: Intent) -> Rejection | None:
    after = ctx.market_value - _leaving_value(ctx) + intent.amount
    share = _share(after, ctx.total_value)
    cap = min(1.0, float(ctx.exposure))
    if share > cap + 1e-9:
        return Rejection("总仓位",
                         f"成交后仓位 {share:.2%} 超过上限 {cap:.0%}（8.3 第 2 条）",
                         value=share, threshold=cap)
    return None


def _count(ctx: RiskContext, intent: Intent) -> Rejection | None:
    cap = ctx.holdings_cap
    # 今天挂了卖单的不算：明天开盘先卖后买，位置已经腾出来了（7.6.1）。
    count = len([c for c in ctx.holdings if c not in ctx.leaving])
    if count + 1 > cap:
        return Rejection("持仓数量",
                         f"已有 {count} 只，上限 {cap} 只（8.3 第 3 条）",
                         value=float(count + 1), threshold=float(cap))
    return None


def _industry(ctx: RiskContext, intent: Intent) -> Rejection | None:
    """8.3.2：同一级 ≤ 2 只、同一二级 ≤ 1 只、同一级内创业板 ≤ 1 只。

    行业分类拿不到时返回 None（放行）并计入 `skipped`——调用方会把它写成
    "行业集中度(未生效)"。这是知情的缺口：11.10 的带日期分类数据还没有，
    拿静态快照回填十年等于用今天的分类解释十年前的持仓（第一阶段已记录）。
    """
    if not ctx.industry:
        return None
    mine = ctx.industry.get(intent.code, (None, None))
    sw1, sw2 = mine
    if not sw1 and not sw2:
        return None
    risk = ctx.settings.risk
    same_1 = same_2 = 0
    chinext_same_1 = 0
    is_chinext = rules.board_of(intent.code) == rules.BOARD_CHINEXT
    for code in ctx.holdings:
        if code in ctx.leaving:
            # 明天开盘就卖掉的仓位不占行业额度（7.6.1 先卖后买）。
            continue
        other = ctx.industry.get(code, (None, None))
        if sw1 and other[0] == sw1:
            same_1 += 1
            if is_chinext and rules.board_of(code) == rules.BOARD_CHINEXT:
                chinext_same_1 += 1
        if sw2 and other[1] == sw2:
            same_2 += 1
    if sw1 and same_1 + 1 > risk.max_per_industry_1:
        return Rejection("行业集中度",
                         f"{sw1} 已持有 {same_1} 只，再买会超过 {risk.max_per_industry_1}（8.3.2）",
                         value=float(same_1 + 1), threshold=float(risk.max_per_industry_1))
    if sw2 and same_2 + 1 > risk.max_per_industry_2:
        return Rejection("行业集中度",
                         f"{sw2} 已持有 {same_2} 只，上限 {risk.max_per_industry_2}（8.3.2）",
                         value=float(same_2 + 1), threshold=float(risk.max_per_industry_2))
    if is_chinext and sw1 and chinext_same_1 + 1 > risk.max_chinext_per_industry_1:
        return Rejection(
            "行业集中度",
            f"{sw1} 已有 {chinext_same_1} 只创业板，上限 {risk.max_chinext_per_industry_1}（8.3.2）",
            value=float(chinext_same_1 + 1), threshold=float(risk.max_chinext_per_industry_1),
        )
    return None


def _correlation(ctx: RiskContext, intent: Intent) -> Rejection | None:
    """8.3.3：60 日收益率相关系数 > 0.7 视为同一风险暴露。

    上市不满 60 日算不出相关系数时**按高相关处理（拒绝）**，不是放行——放行的
    方向恰好是"更容易买到新股"，而新股在这条策略里是最不确定的一段。
    """
    if ctx.returns is None or ctx.returns.empty:
        return None
    window = int(ctx.settings.risk.corr_window)
    limit = float(ctx.settings.risk.corr_max)
    columns = ctx.returns.columns
    if intent.code not in columns:
        return Rejection("相关性", f"{intent.code} 没有 {window} 日收益率，按高相关处理（8.3.3）")
    series = ctx.returns[intent.code]
    if int(series.notna().sum()) < window:
        return Rejection(
            "相关性",
            f"{intent.code} 只有 {int(series.notna().sum())} 个收益率观测，"
            f"不足 {window} 日，按高相关处理（8.3.3）",
        )
    worst_code, worst = None, -1.0
    for code in ctx.holdings:
        if code == intent.code or code in ctx.leaving or code not in columns:
            # 今天要卖掉的仓位明天就不再是暴露，不参与相关性判定。
            continue
        other = ctx.returns[code]
        if int(other.notna().sum()) < window:
            return Rejection("相关性", f"持仓 {code} 不足 {window} 日收益率，无法判定相关性（8.3.3）")
        pair = pd.concat([series, other], axis=1).dropna()
        if len(pair) < window:
            return Rejection("相关性", f"{intent.code} 与 {code} 的重叠窗口不足 {window} 日（8.3.3）")
        corr = float(pair.iloc[:, 0].corr(pair.iloc[:, 1]))
        if corr > worst:
            worst_code, worst = code, corr
    if worst_code is not None and worst > limit:
        return Rejection(
            "相关性",
            f"与持仓 {worst_code} 的 60 日相关系数 {worst:.2f} > {limit:.2f}（8.3.3）",
            value=worst, threshold=limit,
        )
    return None


def _duplicate(ctx: RiskContext, intent: Intent) -> Rejection | None:
    """8.3 第 14 条：同一标的同方向已经有未了结的单子，就不要再下一张。"""
    if (intent.code, intent.side) in ctx.pending:
        return Rejection("重复订单",
                         f"{intent.code} 已有一张 {intent.side} 挂单（8.3 第 14 条）")
    return None


def _account(ctx: RiskContext, intent: Intent) -> Rejection | None:
    if ctx.total_value <= 0:
        return Rejection("账户一致性", f"总资产 {ctx.total_value:,.2f} 不为正")
    if intent.side == BUY:
        need = intent.amount + broker.estimate_fee(BUY, intent.amount, ctx.settings.cost)
        if need > ctx.available_cash + 1e-6:
            return Rejection(
                "账户一致性",
                f"可用现金 {ctx.available_cash:,.2f} 不足，需要 {need:,.2f}（含费用）",
                value=need, threshold=ctx.available_cash,
            )
        return None
    holding = ctx.holdings.get(intent.code)
    if holding is None or intent.qty > holding.qty:
        return Rejection("账户一致性", f"{intent.code} 持仓 {0 if holding is None else holding.qty} 股，"
                                       f"却有 {intent.qty} 股的卖单")
    return None


_STEPS: tuple[tuple[str, Callable[[RiskContext, Intent], Rejection | None]], ...] = (
    ("数据有效性", _data),
    ("交易规则", _trading_rules),
    ("单只金额", _amount),
    ("单只权重", _weight),
    ("总仓位", _exposure),
    ("持仓数量", _count),
    ("行业集中度", _industry),
    ("相关性", _correlation),
    ("重复订单", _duplicate),
    ("账户一致性", _account),
)


def check(ctx: RiskContext, intent: Intent) -> Verdict:
    """按 8.3.4 的顺序跑一遍，返回第一个失败；不失败就是放行。"""
    skipped: list[str] = []
    for name, step in _STEPS:
        if intent.side != BUY and name in BUY_ONLY_CHECKS:
            skipped.append(name)
            continue
        if name in ("行业集中度", "相关性") and intent.side == BUY:
            # 数据缺失时这一步实际上没做事，要单独记，不能混进"通过"。
            if name == "行业集中度" and not ctx.industry:
                skipped.append(f"{name}(无行业数据)")
                continue
            if name == "相关性" and (ctx.returns is None or ctx.returns.empty):
                skipped.append(f"{name}(无收益率窗口)")
                continue
        rejection = step(ctx, intent)
        if rejection is not None:
            return Verdict(False, rejection, tuple(skipped))
    return Verdict(True, None, tuple(skipped))


def check_buy(ctx: RiskContext, intent: Intent) -> Verdict:
    return check(ctx, Intent(intent.code, BUY, intent.qty, intent.price, intent.reason))


def check_sell(ctx: RiskContext, intent: Intent) -> Verdict:
    return check(ctx, Intent(intent.code, SELL, intent.qty, intent.price, intent.reason))


# ====================================================================== 8.4 / 8.3.1
KILL_EVENT = "KILL_SWITCH"
KILL_RESUME = "KILL_SWITCH_RESUME"


def kill_switch(repo: Repository, when: date | str, reason: str,
                payload: Mapping[str, Any] | None = None) -> int:
    """8.4：停止新的买入与交易任务，**不自动清仓**，账户与订单状态保留。"""
    return repo.record_risk_event(KILL_EVENT, when, reason or "人工触发", action="停止新开仓",
                                  payload=payload)


def resume(repo: Repository, when: date | str, reason: str) -> int:
    """恢复必须人工确认（8.5.2）。恢复本身也是一条事件，否则"什么时候解除的"无从查。"""
    return repo.record_risk_event(KILL_RESUME, when, reason or "人工恢复", action="恢复交易")


def is_killed(repo: Repository) -> bool:
    """最近一条 Kill Switch 类事件是不是"触发"。没有事件就是未触发。"""
    rows = repo.db.conn.execute(
        "SELECT event_type FROM risk_events WHERE event_type IN (?, ?) "
        "ORDER BY triggered_at DESC, id DESC LIMIT 1",
        (KILL_EVENT, KILL_RESUME),
    ).fetchall()
    return bool(rows) and str(rows[0]["event_type"]) == KILL_EVENT


def detect_data_anomaly(prices: Mapping[str, float], prev_close: Mapping[str, float],
                        codes, threshold: float) -> list[str]:
    """8.3.1 末段：当日新开的股票**同时**跌幅超阈值，视为数据错误或全市场极端行情。

    这不是风控，是数据质量闸门：6 只同时跌 8% 以上，在正常市场里几乎不可能，
    更可能是复权口径变了、或者当天的价格整批贴错了。判据用"全部命中"而不是
    "平均下跌"——平均下跌 8% 在 2015 年那种日子是真实行情，全体同时 8% 才是异常。
    """
    hits = []
    for code in codes:
        price = prices.get(code)
        base = prev_close.get(code)
        if price is None or base is None or pd.isna(price) or pd.isna(base) or float(base) <= 0:
            continue
        if float(price) / float(base) - 1.0 <= float(threshold):
            hits.append(code)
    return hits
