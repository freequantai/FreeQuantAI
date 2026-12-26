# Copyright https://aquantai.hongsu.top/

"""每日一循环：撮合昨日挂单 → 估值记净值 → 收盘后按信号生成新单。

这个文件是 10.3 的落地，也是第三阶段五条验收的公共入口：

```
run_session(portal, repo, day)
  ├─ 开盘：把昨天挂的单拿去 T+1 开盘价撮合   ← "能够模拟成交"
  ├─ 过账：现金、持仓、可卖数量             ← "能够更新现金和持仓"
  ├─ 收盘：按 daily_universe 的排名生成新单 ← "能够自动生成模拟订单"
  ├─ 风控：8.3.4 的十条链，拒绝写 order_attempts
  └─ 交易限制：涨跌停/停牌/T+1/整手/除权     ← "能够正确处理交易限制"
```

## 为什么是"一天一次"，不是"一次跑完整个历史"

第三阶段建的是**引擎**，不是回测（第四阶段才是）。一天一次的好处是每一步都
能在库里查到：`orders` 有单、`trades` 有成交、`daily_equity` 有净值、`risk_events`
有失效与降档。一次跑十年只会留下一个总收益数字，出了问题无从归因。第四阶段
的回测会按同样的顺序循环调用这里的函数，只换时钟与数据源。

## 顺序里三条不能改的约定

1. **先撮合、再估值、最后生成新单。** 反过来会让"今天的净值"包含"今天收盘才下的单"，
   于是利用率虚高、回撤虚小——这是回测虚高最常见的写法之一。
2. **卖出先于买入。** A 股 T+1 只限制股份、不限制资金，卖出资金当日可用（7.6.1），
   所以同一天里先卖后买可以完成换手；反过来会因为"钱还没到"少买一只。
3. **买入只在调仓日做，卖出每天都可以。** 非调仓日只处理强制离场事件（7.6.1），
   而事件止损（7.7.2 优先级 3）如果拖到下一个调仓日，等于把 15% 的单日跌幅
   再放大 20 个交易日。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from core.data_portal import DataPortal, DataPortalError
from core.settings import Settings
from database import repository as repo_module
from database.repository import Repository
from strategy.universe import is_st_name
from trading import broker, risk, rules
from trading.account import AccountError, AccountState, Holding

__all__ = [
    "SessionResult", "TradePlan", "run_session", "is_rebalance_day", "trading_index",
    "price_map", "position_sizing", "EXIT_REASONS", "LOOKBACK_CALENDAR_DAYS",
    "CASH_SHORT", "SELL_FAILED", "TRADE_BAN", "ST_BAN", "DIVIDEND",
]

# 除权强制卖出在 7.7.2 里的编号是"优先级 1 的特殊情形"（9.3 末段）。
EXIT_REASONS = {
    "kill": "1 风控停止",
    "exrights": "1 除权（9.3 数据口径）",
    "event": "3 事件止损",
    "buffer": "4 跌出缓冲区",
    "time": "5 强制换仓",
    "tier": "6 环境降档",
}

# 相关性要 60 个交易日，取 120 个自然日做窗口；再多的历史这里用不到。
LOOKBACK_CALENDAR_DAYS = 120

SELL_FAILED = "卖单失效"
# 20.7.1 第 9 条：买单在**成交那一刻**被现金挡住。它和 `order_attempts` 里计划阶段
# 的"钱不够"是两件事：前者是"下单时够、成交时不够"（冻结按 T 日收盘价算、成交按
# T+1 开盘价付，一跳空就冻不住），后者是"下单前就知道不够"。10.3b 结算时这个区别
# 说不清，因为两种都没落库，只能靠分布反推——所以从这一版起各记各的。
CASH_SHORT = "资金不足"
# 9.3a：小除权事件按纯现金分红计入时记一条。它的用处是**接线与对账**——
# 第 1 条判据"事件数 = 小事件数"，第 2 条判据"现金增量 = 股数 × 每股红利"，
# 两条都要求这件事在库里看得见，而不是只能从净值曲线反推。
DIVIDEND = "现金分红"
# 7.7.4 第 4 条的禁买令。与 `SELL_FAILED` 分开记：前者是"今天没卖掉"，后者是
# "卖掉之后 20 个交易日不许再买"，两件事的处置完全不同，混成一个事件类型会
# 让 11.8 的事件分布失去分辨力。
TRADE_BAN = "禁买令"
# 7.2.7（2026-12-06 立规）：**风险警示股（ST / *ST）一律不买**。
#
# 它不进 8.3.4 的十条链：那条链的顺序是规格定的，插一环就把
# `order_attempts.rejected_by` 的分布改掉了，11.12 的归因会跟着漂。所以处理方式与
# `TRADE_BAN` 同层——先跳过、再记一条拒绝，仍然数得到，只是不占链上的位置。
#
# 名字取自**当日快照**，回放不追溯；理由与代价见 `strategy.universe` 模块注释。
ST_BAN = "ST禁买"

# 7.6.1a：算"掉出一个位置"的离场理由。时间止损与离场缓冲只在调仓日触发，
# 列全是为了口径完整——调仓日那一侧的补位由 7.6.1 的先卖后买负责。
REFILL_EXITS = tuple(EXIT_REASONS[k] for k in ("event", "time", "buffer", "exrights"))
# 补位单在 `orders.reason` 上打的头，用来回答"这个周期补过没有"。不能用内存
# 变量：回测逐日重放，进程重启后内存里是空的（10.1 的落盘原则同理）。
REFILL_TAG = "7.6.1a 补位"


@dataclass
class TradePlan:
    """一张待下的单（还没进库）。`note` 是拒绝原因或成交结果，用于打印。"""

    code: str
    side: str
    qty: int
    price: float
    reason: str = ""
    note: str = ""


@dataclass
class SessionResult:
    day: date
    executed: list[dict[str, Any]] = field(default_factory=list)
    deferred: list[dict[str, Any]] = field(default_factory=list)
    cancelled: list[dict[str, Any]] = field(default_factory=list)
    planned: list[TradePlan] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    equity: dict[str, float] = field(default_factory=dict)
    killed: bool = False
    rebalance: bool = False
    # 今天按 9.3 在收盘价上卖掉、当天就成交的代码。买入计划要把它们跳过：卖在
    # 除权前、买回在除权后，等于白拿一次除权，而库里没有分红数据。
    exrights_sold: list[str] = field(default_factory=list)
    # 今天按 9.3a 计进来的现金分红：`{code, per_share, qty, amount, k}`。
    dividends: list[dict[str, Any]] = field(default_factory=list)

    @property
    def filled(self) -> int:
        return len(self.executed)


# ====================================================================== 小工具
def trading_index(calendar: Sequence, day) -> int:
    """某日在交易日历里的序号。找不到返回 -1（而不是抛错，调用方要能优雅降级）。"""
    stamp = pd.Timestamp(day).normalize()
    for index, item in enumerate(calendar):
        if pd.Timestamp(item).normalize() == stamp:
            return index
    return -1


def is_rebalance_day(calendar: Sequence, day, every: int) -> bool:
    """7.6.1 每 N 个交易日调仓一次。

    锚点是**交易日历的第一天**，不是"今天往前数"。写成后者，同一天在两次运行里
    会得出不同结论（因为 `today` 变了），回测与实盘就不可能对齐；而日历的起点
    是行情数据的第一天，擦不掉也就不会漂。`every <= 1` 时每天都是调仓日（诊断用）。
    """
    if every <= 1:
        return True
    index = trading_index(calendar, day)
    return index >= 0 and index % int(every) == 0


def price_map(bars: pd.DataFrame, day=None, column: str = "close_raw") -> dict[str, float]:
    """长表 → `{code: 价格}`。`day` 给了就只看那一天。"""
    if bars is None or bars.empty:
        return {}
    frame = bars
    if day is not None:
        frame = frame[pd.to_datetime(frame["date"]).dt.normalize() == pd.Timestamp(day).normalize()]
    if frame.empty:
        return {}
    use = column if column in frame.columns else "close"
    out: dict[str, float] = {}
    for code, value in zip(frame["code"].astype(str), frame[use]):
        if pd.notna(value) and float(value) > 0:
            out[str(code)] = float(value)
    return out


def sizing_band(total_value: float, settings: Settings) -> tuple[float, float]:
    """8.1 的权重区间换算成金额：`(下限, 上限)`。

    8.1 把 10.7% / 18% 与 5,333 / 9,000 写在同一张表里，8.2 又给 5,333 / 9,000 配了
    "低于就放弃、高于就减一手"的硬规则。**两套写法在总资产等于 5 万时是同一句话**
    （配置校验强制 `amount_min / initial_cash == weight_min`），离开 5 万就不是了：

    - 总资产 **84,112**（= 9,000 ÷ 10.7%）以上，"≤ 9,000"与"≥ 10.7%"无解；
    - 总资产 **31,998**（= 6 × 5,333）以下，六个仓位各 5,333 就要超过总资产。

    两个死区都实测过。前一个：2025 演练 6 月总资产 85,633，此后 7 个月零成交、拒单
    8,419 条。后一个：十六年回放跑到 2020-06-18，`cash 31,714.67 / market_value 0.00`，
    账户在 100% 现金里躺死，110,103 条"价格盲区"——**任何一个价位都凑不出合法单**，
    因为 [5,333, 5,708] 这个窗口只覆盖 53.33~57.08 元这一小段股价。

    8.1.1 已经给了答案："风险预算的计量单位从'元'换成'权重百分比'"。所以**生效的是
    权重区间，5,333 / 9,000 是它在 5 万本金上的取值**。7.9 的成本预算也对得上：
    10.7% 这条下限存在的理由是"低于此值最低佣金占比急剧恶化"，10.7% 本身就把
    "单笔至少占一成"和"5 元佣金摊薄"绑在同一件事上。
    """
    risk_cfg = settings.risk
    total = float(total_value)
    return (float(risk_cfg.weight_min) * total, float(risk_cfg.weight_max) * total)


def position_sizing(total_value: float, price: float, settings: Settings) -> tuple[int, float, str]:
    """8.2 的七个步骤，返回 `(股数, 金额, 说明)`。

    目标金额用**总资产 ÷ 持仓数**，不是"初始本金 × 16.7%"：本金涨到 6 万之后仍按
    8,333 下单，仓位永远填不满（利用率掉到 83%），而利用率每掉 1pp 约损失 0.2pp 年化
    （20.3.1）。

    上下限走 `sizing_band()`：10.7% 与 18% 是权重，5,333 / 9,000 只是它们在 5 万本金
    上的取值。写死成绝对金额会在总资产的两端各造一个死区（见 `sizing_band`），
    账户在 100% 现金里冻结——十六年回放和 2025 演练各撞了一次。
    **10.7% / 18% / 16.7% / 5,333 / 9,000 这五个数一个都没动。**
    """
    risk_cfg = settings.risk
    lot = int(settings.trading.board_lot)
    floor, ceiling = sizing_band(total_value, settings)
    target = float(total_value) / max(1, int(settings.strategy.n_hold))
    # 1/6 = 16.67% 恒在 10.7%~18% 之间，所以这两个 clamp 走不到；留着是因为
    # 改 `n_hold` 或改权重区间之后它们会立刻变成真约束，而"目标金额落在区间外"
    # 不该表现为一个看不懂的拒绝。
    target = min(max(target, floor), ceiling)

    lots = rules.lots_for(target, price, lot)
    nearest = getattr(risk_cfg, "size_rule", "floor") == "nearest"
    if nearest:
        # 8.2.1（2026-11-14 登记的一次性实验）：不动任何数字，只在**已经合法的
        # 区间**内挑最接近目标金额的那一档。floor 只用到了区间的下沿，实测把
        # 每只仓位压在目标的 93.9%，十六年平均利用率因此掉到 88.45%（20.3.1）。
        # 区间内一手都放不下（下限 > 上限或价格太高）时返回 0，与 floor 同义。
        if not (price and math.isfinite(price) and price > 0):
            lots = 0
        else:
            lo_lots = int(math.ceil(floor / (price * lot) - 1e-9))
            hi_lots = int(math.floor(ceiling / (price * lot) + 1e-9))
            if lo_lots > hi_lots:
                lots = 0
            else:
                want = int(round(target / (price * lot)))
                lots = min(max(want, lo_lots), hi_lots)
    if lots <= 0:
        step = "8.2.1 区间内无合法手数" if nearest else "8.2 第 3 步"
        return 0, 0.0, f"目标 {target:,.0f} 元 ÷ {price:.2f} 元 ÷ {lot} 股 = 0 手（{step}）"
    amount = rules.notional(lots, price, lot)
    # 第 6 步：超过 18% 上限就减一手。floor 取整下走不到这里，留着防"改成四舍五入"。
    while lots > 0 and amount > ceiling + 1e-9:
        lots -= 1
        amount = rules.notional(lots, price, lot)
    if lots <= 0 or amount < floor - 1e-9:
        # 唯一能让合法目标金额落到下限之下的机制是 100 股整手取整：目标 16.67%，
        # 一手取整后掉到 10.7% 以下，说明这个价位上"一手太大、零手不够"。
        return 0, amount, (f"{lots} 手 = {amount:,.0f} 元，不在权重区间 "
                           f"{risk_cfg.weight_min:.1%}～{risk_cfg.weight_max:.1%} × 总资产 "
                           f"{total_value:,.0f} = {floor:,.0f}～{ceiling:,.0f} 元之内"
                           "（8.2 第 5 步，价格盲区）")
    return lots * lot, amount, ""


def _fit_cash(qty: int, price: float, cash: float, floor_amount: float,
              settings: Settings) -> tuple[int, float]:
    """把一笔买单砍到**现金付得起**（整手往下砍），砍不到下限就返回 0。

    8.2 的仓位公式只看总资产，不知道这笔钱在不在手上；而"挂一张必然被
    `账户一致性`拒掉的单"有两个副作用：空位一直空着（现金躺到下一个调仓日），
    以及 `order_attempts` 里堆满同一条拒绝理由，把拒绝原因的分布算歪。

    **下限必须与 `position_sizing` 同一个式子（10.7% × 总资产），不能是绝对值。**
    这个函数只回答一件事："手上这点现金够不够把这笔单接下来"。它一旦自己叠一条
    更严的金额规则，就会出现"现金 3.4 万却说买不起一张合规单"——2010-12-30 那次
    调仓卖了 4 只只买了 1 只、年末只剩 3 只持仓 57.9% 现金，就是这么来的。反过来
    叠一条更松的也不行：5,400 元在总资产 6 万时只占 9%，`_weight` 会在下一步拒掉它，
    `order_attempts` 里就多一条必然被拒的记录。
    """
    lot = int(settings.trading.board_lot)
    qty = int(qty) // lot * lot
    while qty > 0:
        amount = rules.notional(qty // lot, price, lot)
        need = amount + broker.estimate_fee("BUY", amount, settings.cost)
        if amount >= floor_amount - 1e-9 and need <= cash + 1e-9:
            return qty, amount
        qty -= lot
    return 0, 0.0


def _limit_down(close_raw: float | None, prev_close_raw: float | None, code: str,
                settings: Settings, when=None) -> bool:
    """今天收盘是不是**跌停价**。判据是价格，不是涨跌幅比例。

    原先写的是 `close/prev - 1 <= -(ratio - tol)`，`ratio` 由代码前缀推出（主板 10%）。
    主板 ST 的 5% 带因此一天都不算：`000638` 在 2026-01 连吃 25 根 −5% 跌停，
    `_consecutive_limit_downs` 报出的一直是 0，"连续跌停 ≥ 2 就卖"这条从头到尾没响过，
    一路拿到 −53%。交易所的限价是 `round(前收 × (1 − r), 2)`，盘口自己会说停在哪一档；
    候选带由 `rules.limit_ratios()` 给，认定在这里逐个比。

    比法是**两侧都卡**的 `stops_at_limit`（价格"停在"限价上），不是 `<=`：候选带一旦
    有多档，`close <= 5% 跌停价` 对一根 −9% 的普通下跌也成立，那会把普通下跌算成跌停。
    """
    if close_raw is None or prev_close_raw is None:
        return False
    prev = float(prev_close_raw)
    close = float(close_raw)
    if prev <= 0 or close <= 0:
        return False
    trading = settings.trading
    tick = float(trading.price_tick)
    for ratio in rules.limit_ratios(code, trading, when=when):
        if rules.stops_at_limit(close, prev, ratio, up=False, tick=tick,
                                limit_tolerance=float(trading.limit_tolerance)):
            return True
    return False


def _check_data_anomaly(repo: Repository, account: AccountState, window: pd.DataFrame,
                        day_ts: pd.Timestamp, settings: Settings,
                        result: SessionResult) -> None:
    """8.3.1 末段：今天新开的**整仓**同时大跌，先怀疑数据，再怀疑行情。

    条件是"今天恰好开满一整仓"且"每一只都跌超阈值"。放宽成"跌的多就算"会把
    2015 年那种真实普跌也当成数据错误，从而在真正的风险来临时停止交易；收紧成
    "必须 6 只"又会在只买到 5 只时永远不触发——所以判据是"今天开的数量等于满仓
    数量"，数量从配置来，不写死。
    """
    today = [h for h in account.holdings.values() if h.buy_date == day_ts.date()]
    if len(today) < int(settings.strategy.n_hold) or window is None or window.empty:
        return
    closes = {h.code: float(h.last_price) for h in today if h.last_price}
    if len(closes) < int(settings.strategy.n_hold):
        return
    frame = window[pd.to_datetime(window["date"]).dt.normalize() == day_ts]
    frame = frame[frame["code"].astype(str).isin(set(closes))]
    prev = {str(r["code"]): float(r["prev_close_raw"]) for r in frame.to_dict("records")
            if r.get("prev_close_raw") is not None and float(r["prev_close_raw"]) > 0}
    hits = risk.detect_data_anomaly(closes, prev, list(closes), settings.risk.data_anomaly_drop)
    if len(hits) < len(closes):
        return
    threshold = abs(float(settings.risk.data_anomaly_drop))
    risk.kill_switch(repo, day_ts.date(),
                     f"当日新开的 {len(hits)} 只同时下跌超过 {threshold:.0%}，"
                     "按数据异常暂停（8.3.1）",
                     payload={"codes": hits, "close": closes, "prev_close": prev})
    result.notes.append(f"8.3.1 数据异常：{len(hits)} 只新开仓同时跌超 {threshold:.0%}，"
                        "Kill Switch 已触发，只允许卖出")


# ====================================================================== 主入口
def _refill_hole(repo: Repository, calendar: Sequence, day_ts: pd.Timestamp,
                 settings: Settings) -> str:
    """7.6.1a：今天能不能补一个空位。返回补位理由（空串 = 不补）。

    三个条件都在这里，且都从落盘读：

    1. **昨天是交易日、昨天不是调仓日、昨天挂了强制离场的卖单**。卖单是昨天收盘
       挂的，今天开盘成交——所以"昨天掉的洞"就是"今天开盘空出来的位置"，今天
       收盘在这个位置上下一张买单，正好是登记里写的"下一个交易日"。
    2. **这个周期还没补过**。周期起点取上一个调仓日：补位不许退化成每天调仓，
       否则 7.6.1 的调仓节奏就被自己废掉了。
    3. 空位是否存在交给 `_plan_buys` 自己算（它已经会减掉 `ctx.leaving` 与挂单），
       这里再算一遍只会有两个口径。
    """
    every = int(settings.strategy.rebalance_days)
    index = trading_index(calendar, day_ts)
    if index <= 0:
        return ""
    prev = calendar[index - 1]
    if is_rebalance_day(calendar, prev, every):
        # 调仓日掉的洞，当天 `_plan_buys` 已经用"先卖后买"补过了（7.6.1），
        # 再补一次就是在调仓日之后又调一次仓。
        return ""
    forced = [o for o in repo.orders_between(prev, prev, side=risk.SELL)
              if str(o.get("reason") or "") in REFILL_EXITS]
    if not forced:
        return ""
    anchor = calendar[index - (index % every)] if every > 0 else day_ts
    done = [o for o in repo.orders_between(anchor, day_ts, side=risk.BUY)
            if str(o.get("reason") or "").startswith(REFILL_TAG)]
    if done:
        return ""
    reasons = sorted({str(o["reason"]) for o in forced})
    return (f"昨天（{pd.Timestamp(prev).date()}）有 {len(forced)} 笔强制离场"
            f"（{'、'.join(reasons)}），今天补一个空位")


def _name_map(portal: DataPortal, day_ts: pd.Timestamp) -> dict[str, str]:
    """当日证券简称表 `{代码: 简称}`，7.2.7 判 ST 用。

    取的是**当前快照**（`universe` 表的 `name` 列，随每日同步覆盖），不是历史值：
    源端没有历史 ST 标记，这一点在 `strategy.universe` 的模块注释里写着。所以这张
    表只在"今天买什么"时有意义，绝不能被回测拿去当十年前的简称用。

    拿不到就返回空表，而不是抛异常把整场交易打断：那时的表现是**每只候选都因为
    查不到简称被拒**（宁可不买），而不是悄悄放行——后者会让"禁止买 ST"变成一句
    只在数据齐全时才成立的话。
    """
    try:
        frame = portal.universe(as_of=day_ts)
    except (DataPortalError, ValueError):   # 缓存缺 universe 不该炸掉整个交易日
        return {}
    if "name" not in frame.columns:
        return {}
    return {_sec_code(c): str(n) for c, n in zip(frame["code"], frame["name"])}


def _sec_code(value) -> str:
    """代码归一成 6 位。简称表与候选表来自两处，`1` 与 `000001` 不归一就永远对不上，
    而"对不上"在 7.2.7 里等于漏拦。"""
    return str(value).strip().zfill(6)


def run_session(portal: DataPortal, repo: Repository, day, settings: Settings, *,
                calendar: Sequence | None = None,
                dry_run: bool = False,
                forbid_st: bool = True) -> SessionResult:
    """跑一个交易日。写库；`dry_run=True` 只算不写（给测试与预览用）。

    `forbid_st` 是 7.2.7 的开关，**默认开**：风险警示股一律不买。历史回放必须显式
    关掉（`tools/run_backtest.py` 就是这么调的），因为简称表是今天的快照，拿它去
    筛十年前的池子等于未来函数——会把当年还没被 ST 的票凭空剔掉，把旧结果改掉。
    """
    day_ts = pd.Timestamp(day).normalize()
    result = SessionResult(day=day_ts.date())
    if calendar is None:
        calendar = portal.trading_days(as_of=day_ts)
    result.rebalance = is_rebalance_day(calendar, day_ts, settings.strategy.rebalance_days)

    account = AccountState.from_repo(repo, settings.account.initial_cash)
    account.refresh_sellable(day_ts.date(), settings.trading.t_plus)
    open_orders = repo.open_orders(account.account_id)
    # 空账户第一次建仓不等调仓日（7.6.1 只规定"每 20 个交易日调仓一次"，没有规定
    # 第一笔买入要等下一次调仓）。回测里日历第一天本来就是调仓日（index 0），所以
    # 这条只在实盘从周期中间起步时起作用——否则新账户要捧着现金白等最多 19 天。
    if not result.rebalance and not account.holdings and not open_orders:
        result.rebalance = True
        result.notes.append("空账户首次建仓，不等调仓日（7.6.1）")
    for order in open_orders:
        if str(order["side"]) == "SELL":
            holding = account.holdings.get(str(order["code"]))
            if holding is not None:
                # 重启之后内存里的冻结会丢，从头挂单重建一次，防重复卖。
                holding.reserved = min(holding.qty, holding.reserved + int(order["qty"]))
            # 预计回款同样要重建：它是"可用现金"的一部分，丢了会导致当天少买。
            account.expect(_sell_net(order, settings))

    # ---- 需要的标的：持仓 + 挂单 + 排名靠前的候选（顺延到 sub_rank） ----
    rows = repo.daily_universe(day_ts.date())
    # 7.2.7：简称表只有开关打开时才读——关掉时（历史回放）连这次 parquet 都不碰，
    # 免得多出来的 I/O 让人误以为回测路径也被规则影响了。
    names = _name_map(portal, day_ts) if forbid_st else {}
    rank_map = {str(r["code"]): (None if r["rank"] is None else int(r["rank"])) for r in rows}
    candidate_rows = [r for r in rows
                      if r["rank"] is not None and int(r["rank"]) <= settings.strategy.sub_rank]
    needed = (list(account.holdings)
              + [str(o["code"]) for o in open_orders]
              + [str(r["code"]) for r in candidate_rows])
    window = _window_bars(portal, day_ts, sorted(set(needed)))
    today_bars = _bars_by_code(window, day_ts)

    # ---- 0. 除权日的现金分红先入账（9.3a） ----
    # 分红在除权日当天到账，所以放在开盘撮合**之前**：那笔钱当天就能用来买。
    # 只有小事件（`k ≥ 0.95`）走这里；大事件的持仓在上一交易日收盘就已经卖掉了。
    if _corporate_mode(settings) == "dividend":
        for item in _dividends_today(window, account.holdings, day_ts, settings):
            amount = account.apply_dividend(str(item["code"]), float(item["per_share"]))
            if amount <= 0:
                continue
            item["amount"] = round(amount, 2)
            result.dividends.append(item)
            if not dry_run:
                repo.record_risk_event(
                    DIVIDEND, day_ts.date(),
                    f"除权日计现金分红 {float(item['per_share']):.4f} 元/股 × "
                    f"{int(item['qty'])} 股 = {amount:,.2f} 元"
                    f"（k={float(item['k']):.4f}，9.3a）",
                    codes=[str(item["code"])], action="计现金红利",
                    payload={k: v for k, v in item.items() if k != "amount"})

    # ---- 1. 开盘撮合 ----
    _execute_open_orders(repo, account, open_orders, today_bars, window, calendar, settings,
                         day_ts, result, dry_run=dry_run)

    # ---- 2. 收盘估值与净值 ----
    closes = price_map(window, day_ts)
    account.mark(closes)
    total = account.total_value()
    equity = {
        "cash": round(account.cash, 2),
        "frozen": round(account.frozen_cash, 2),
        "market_value": round(account.market_value(), 2),
        "total_value": total,
        "pnl": round(total - account.initial_cash, 2),
        "cumulative_return": round(total / account.initial_cash - 1.0, 8)
        if account.initial_cash else 0.0,
    }
    result.equity = equity
    if not dry_run:
        repo.record_equity(day_ts.date(), account.account_id, equity["cash"],
                           equity["market_value"], equity["total_value"], equity["pnl"],
                           equity["cumulative_return"])

    # ---- 3. 收盘后生成新单 ----
    if not dry_run:
        _check_data_anomaly(repo, account, window, day_ts, settings, result)
    killed = risk.is_killed(repo)
    result.killed = killed
    open_orders = repo.open_orders(account.account_id)     # 刚成交的要重新读
    pending = {(str(o["code"]), str(o["side"])): int(o["qty"]) for o in open_orders}
    industry = _industry_map(repo, day_ts)
    ctx = risk.RiskContext(
        day=day_ts.date(),
        total_value=total,
        available_cash=account.available_cash,
        market_value=equity["market_value"],
        holdings=account.holdings,
        prices=closes,
        settings=settings,
        industry=industry,
        returns=_returns(window, sorted(set(needed))),
        pending=pending,
        exposure=1.0,
    )

    _plan_sells(repo, account, ctx, rank_map, window, day_ts, settings, result,
                exrights=_exrights_next(portal, closes, day_ts, sorted(account.holdings),
                                        only_large=(_corporate_mode(settings) == "dividend")),
                today_bars=today_bars, killed=killed, dry_run=dry_run)
    # 卖单挂出去的那一刻，那笔回款就算可用了（7.6.1：T+1 只限制股份，不限制资金）。
    # 这里不刷新，`ctx` 里还是"卖之前"的余额，先卖后买就换不了手——空位会一直空到
    # 下一个调仓日。明天开盘卖单排在买单前面：卖成了钱就到账，卖不成下面的
    # `_execute_open_orders` 会把回款冲销并按真实现金砍手数，不会拿没到账的钱成交。
    ctx.available_cash = account.available_cash
    # 9.2 / 7.7.2：开盘涨停买不到的票要**当天收盘**就顺延到下一位候选，而不是等到
    # 下一个调仓日——等 20 个交易日等于这段时间一直少一只，利用率白白掉 2.8pp。
    # 刚失败的那几只要排除掉，否则补位的还是同一只，明天再失败一次。
    blocked = {str(item["code"]) for item in result.cancelled
               if str(item.get("side")) == risk.BUY}
    if blocked:
        result.notes.append(f"顺延补位：{','.join(sorted(blocked))} 开盘涨停/资金不足，"
                            f"改买后面的候选（9.2）")
    # 除权卖出的票今天不许买回来：卖在除权前、买在除权后，这一来一回会凭空多出
    # 一批股数（成交价少了除权那一截），而库里没有分红数据来抵。跳过它们。
    skip = blocked | set(result.exrights_sold)
    # 7.7.4 第 4 条：开盘刚成交的卖单可能刚触发一条禁买令，所以要在撮合**之后**
    # 才读——放在 `run_session` 开头读的话，当天触发的这条要等明天才生效。
    bans = repo.active_trade_bans(account.account_id, day_ts.date())
    if (result.rebalance or blocked) and not killed:
        _plan_buys(repo, account, ctx, candidate_rows, closes, day_ts, settings, result,
                   blocked=skip, banned=bans, dry_run=dry_run,
                   names=names, forbid_st=forbid_st)
    elif killed:
        result.notes.append("Kill Switch 生效：只允许卖出，不生成买入单（8.4）")
    elif getattr(settings.strategy, "refill_after_exit", False):
        # 7.6.1a：非调仓日补位。**上限一个位置**，门槛/仓位/风控链一个字不改。
        why = _refill_hole(repo, calendar, day_ts, settings)
        if why:
            result.notes.append(f"{REFILL_TAG}：{why}")
            _plan_buys(repo, account, ctx, candidate_rows, closes, day_ts, settings, result,
                       blocked=skip, banned=bans, dry_run=dry_run,
                       names=names, forbid_st=forbid_st,
                       tag=REFILL_TAG, max_slots=1)

    if not dry_run:
        account.save(repo, day_ts.date())
    return result


# ====================================================================== 取数
def _window_bars(portal: DataPortal, day_ts: pd.Timestamp, codes: Sequence[str]) -> pd.DataFrame:
    """一段窗口的行情。只取需要的几十只，不整表读——每天 4,000 × 120 天没有意义。"""
    if not codes:
        return pd.DataFrame(columns=["date", "code"])
    have = set(portal.columns("prices"))
    # `high/low` 只为 10.3a 的限价单判"日内有没有回到限价"而取。开关关着的时候
    # 多取两列不影响任何判断——`_in_raw_prices()` 会把它们按同一根 bar 折回原始价。
    fields = [f for f in ("open", "high", "low", "close", "close_raw", "prev_close_raw",
                          "volume", "amount")
              if f in have]
    start = (day_ts - pd.Timedelta(days=LOOKBACK_CALENDAR_DAYS)).date()
    return portal.bars(codes=list(codes), start=start, end=day_ts, as_of=day_ts, fields=fields)


def _bars_by_code(window: pd.DataFrame, day_ts: pd.Timestamp) -> dict[str, dict[str, Any]]:
    if window is None or window.empty:
        return {}
    frame = window[pd.to_datetime(window["date"]).dt.normalize() == day_ts]
    return {str(r["code"]): _in_raw_prices(dict(r)) for r in frame.to_dict("records")}


def _in_raw_prices(bar: Mapping[str, Any]) -> dict[str, Any]:
    """把一根 bar 的开高低换回**原始价**（6.1.1 第 5 条）。

    `prices` 表里 `open/high/low/close` 是后复权、`close_raw/prev_close_raw` 不是。
    执行层必须两种口径都只用一个：涨跌停要拿开盘价跟 `prev_close_raw` 比，扣钱按真实
    价格，估值走 `close_raw`——所以这里一次性换成原始价。

    折算因子取**同一根 bar** 的 `close ÷ close_raw`：同一天的两个数，不跨日、不看明天，
    与 `_exrights_next()` 那种知情未来读不是一回事。

    这一条原来没有，靠的是"历史段的 `open` 恰好还没复权"这个数据巧合：2026 段重取
    之后 `open` 变成了后复权，同一个比较就成了"19.94 ≥ 10.08"，**228 张买单被误判成
    开盘涨停**（见 9.2 末段）。口径不能靠巧合。
    """
    out = dict(bar)
    try:
        close, close_raw = float(bar.get("close")), float(bar.get("close_raw"))
    except (TypeError, ValueError):
        return out
    if not (close > 0 and close_raw > 0):
        return out
    share = close_raw / close
    if abs(share - 1.0) < 1e-9:
        return out
    for column in ("open", "high", "low"):
        try:
            value = float(bar.get(column))
        except (TypeError, ValueError):
            continue
        if value > 0:
            out[column] = value * share
    return out


def _limit_sides(settings: Settings) -> frozenset[str]:
    """10.3a / 10.3b 的开关：返回**走限价的那几侧**，空集就是老路径。

    10.3a 是布尔（开 = 两侧），10.3b 把它拆成 `both` / `buy` / `sell`。做成集合
    而不是给 `_execute_open_orders` 加分支，是因为调用点只有一处、判据只有一句
    `side in sides`，两边不会走岔。
    """
    if not bool(getattr(settings.trading, "limit_orders", False)):
        return frozenset()
    mode = str(getattr(settings.trading, "limit_orders_sides", "both")).strip().lower()
    if mode == "buy":
        return frozenset({"BUY"})
    if mode == "sell":
        return frozenset({"SELL"})
    return frozenset({"BUY", "SELL"})


def _limit_reference(bar: Mapping[str, Any] | None, order: Mapping[str, Any]) -> float | None:
    """10.3a 的限价：取**成交日的前收盘价**，取不到就退回挂单时的价格。

    为什么不用 `orders.price`（挂单日的收盘）：买单失败会撤单、由当天的候选重挂，
    所以不存在陈旧价；但**卖单失败是原单次日重试**（7.7.4），挂单日的收盘就停在那里
    了。一只从 10.00 跌到 9.00 的票，限价还挂在 10.00，`open ≥ 限价` 永远不成立、
    `high ≥ 限价` 也不成立——它会一直卖不出去，而 8.3.4 的止损指令还在催。

    前收盘价在**首次试探**时正好等于挂单日的收盘（今天的前收就是昨天挂单时的收盘），
    重试时自动跟着新的前收走，两件事一句话说完。
    """
    if bar:
        try:
            prev = float(bar.get("prev_close_raw"))
        except (TypeError, ValueError):
            prev = 0.0
        if prev > 0:
            return prev
    try:
        ref = float(order.get("price"))
    except (TypeError, ValueError):
        return None
    return ref if ref > 0 else None


def _returns(window: pd.DataFrame, codes: Sequence[str]) -> pd.DataFrame | None:
    """60 日收益率宽表。窗口不满 60 行也返回，由 8.3.3 的检查自己判"样本不足"。"""
    if window is None or window.empty or not codes:
        return None
    frame = window[window["code"].astype(str).isin(set(codes))]
    if frame.empty:
        return None
    use = "close_raw" if "close_raw" in frame.columns else "close"
    wide = frame.pivot_table(index="date", columns="code", values=use, aggfunc="last")
    wide = wide.sort_index()
    if len(wide) < 2:
        return None
    return wide.pct_change(fill_method=None).dropna(how="all")


def _industry_map(repo: Repository, day_ts: pd.Timestamp) -> dict[str, tuple[str | None, str | None]]:
    """11.10 的 as-of 行业，取的是**当天落库的那一份**（universe_history.sw1/sw2）。

    拿不到（表为空，现在就是）时返回空字典，风控第 7 步记为"未生效"而不是"通过"。
    """
    rows = repo.universe_history(day_ts.date())
    out = {str(r["code"]): (r["sw1"], r["sw2"]) for r in rows if r.get("sw1") or r.get("sw2")}
    return out


# ====================================================================== 撮合
def _frozen_for(order: Mapping[str, Any], settings: Settings) -> float:
    """一张买单冻结了多少钱。订单里存的是委托价与委托量，所以可以精确重算。"""
    amount = broker.order_amount(int(order["qty"]), float(order["price"]))
    return round(amount + broker.estimate_fee("BUY", amount, settings.cost), 2)


def _sell_net(order: Mapping[str, Any], settings: Settings) -> float:
    """一张卖单的**预计净回款**（已扣卖出费用）。

    用委托价而不是成交价，因为挂单的那一刻还没有成交价。它只用于"今天还能买多少"
    这一个判断：真正到账多少由撮合决定，差额在成交时通过 `settle_expected()` 冲销掉。
    """
    remaining = int(order["qty"]) - int(order.get("filled_qty") or 0)
    amount = broker.order_amount(max(0, remaining), float(order["price"]))
    return round(amount - broker.estimate_fee("SELL", amount, settings.cost), 2)


def _cash_short(order: Mapping[str, Any], remaining: int, match: broker.MatchResult,
                bar: Mapping[str, Any] | None, own_cash: float,
                frozen: float) -> dict[str, Any] | None:
    """这张买单是不是被现金挡住的；是就返回要写进 `risk_events` 的那几个数。

    判据只有两条，都是"撮合说了算"：**整笔没成交且理由是钱不够**，或者**成交了
    但数量比委托少**（整手缩量）。后者包括 8.1 权重下限那一档——两者是同一件事的
    不同落点：冻结额按下单日收盘价算，成交按 T+1 开盘价付，中间隔着一个跳空。

    `frozen` 由调用方传进来，用的是与 `account.freeze()` 同一个式子（`_frozen_for`），
    不在这里另抄一份。
    """
    reason = str(match.reason or "")
    starved = (not match.filled) and ("资金不足" in reason or "权重下限" in reason)
    shrunk = bool(match.filled) and int(match.qty) < int(remaining)
    if not (starved or shrunk):
        return None
    order_price = float(order.get("price") or 0.0)
    open_price = None
    if bar is not None and getattr(bar, "get", None) is not None:
        try:
            open_price = float(bar.get("open"))       # type: ignore[arg-type]
        except (TypeError, ValueError):
            open_price = None
    gap = (open_price / order_price - 1.0) if (open_price and order_price) else None
    return {
        "order_id": str(order.get("id") or ""),
        "code": str(order["code"]),
        "qty": int(remaining),
        "filled_qty": int(match.qty or 0),
        "order_price": round(order_price, 4),
        "open": None if open_price is None else round(open_price, 4),
        "gap": None if gap is None else round(gap, 6),
        "frozen": round(float(frozen), 2),
        "available": None if own_cash is None else round(float(own_cash), 2),
        "reason": reason,
    }


def _record_cash_short(repo: Repository, short: Mapping[str, Any], day_ts: pd.Timestamp) -> None:
    """把 `_cash_short` 的读数落成一条风控事件。**只记录，不改判定。**"""
    gap = short["gap"]
    open_price = short["open"]
    reason = (
        f"买单被现金挡住：冻结 {float(short['frozen']):,.2f}、"
        f"可用 {float(short['available'] or 0.0):,.2f}、"
        f"委托 {int(short['qty'])} 股成交 {int(short['filled_qty'])} 股；"
        f"委托价 {float(short['order_price']):.2f}、"
        f"开盘 {'—' if open_price is None else f'{float(open_price):.2f}'}、"
        f"跳空 {'—' if gap is None else f'{float(gap):+.2%}'}"
    )
    repo.record_risk_event(
        CASH_SHORT, day_ts.date(), reason, codes=[str(short["code"])],
        action="缩量成交" if int(short["filled_qty"]) else "整笔撤销",
        payload={k: v for k, v in short.items() if k != "reason"},
    )


def _execute_open_orders(repo: Repository, account: AccountState,
                         open_orders: Sequence[Mapping[str, Any]],
                         today_bars: Mapping[str, Mapping[str, Any]], window: pd.DataFrame,
                         calendar: Sequence, settings: Settings,
                         day_ts: pd.Timestamp, result: SessionResult, *,
                         dry_run: bool) -> None:
    """把挂单拿去 T+1 开盘价撮合。卖单在前（7.6.1 先卖后买）。"""
    ordered = sorted(open_orders, key=lambda o: (0 if str(o["side"]) == "SELL" else 1,
                                                 str(o["created_at"])))
    for order in ordered:
        code = str(order["code"])
        side = str(order["side"])
        remaining = int(order["qty"]) - int(order["filled_qty"])
        if remaining <= 0:
            continue
        # 今天收盘后才下的单，只能明天开盘成交（10.3）。没有这一条，把同一天重跑
        # 一次就会拿**今天的开盘价**成交今天收盘才产生的信号——那是未来函数，
        # 而且是回测里最容易"看起来收益更高"的那种错。
        if pd.Timestamp(order["created_at"]).normalize() >= day_ts:
            result.notes.append(f"{code} {side} 是今天收盘后才下的单，等下一个交易日开盘（10.3）")
            continue
        bar = today_bars.get(code)
        # 这一张单自己能用的钱：**真实现金** − 别人的冻结。
        # 不能用 `available_cash`：它已经把本单的冻结扣掉了，再扣一次会让第二张买单
        # 因为"钱被自己冻住"而缩量；所以要把本单那一份加回来。
        # 也不能让它带 `expected_inflow`：那张卖单在**本轮循环里**已经撮合过了，
        # 没成交的顺延明天再来（7.7.4），回款今天到不了账。今天到账的卖出回款
        # 已经由 `apply_sell` 加进 `cash`，卖单又排在买单前面，所以这里只认 cash
        # 就已经把"先卖后买"算全了。2026-11-11 的 16 年回放就是在这里炸的：
        # 600145 跌停顺延，8,898.46 的预计回款还在账上，002384 拿它成交，
        # 过账时现金只剩 6,113.10，对不上。
        own_cash = None
        if side == "BUY":
            own_cash = round(account.cash - (account.frozen_cash
                                             - _frozen_for(order, settings)), 2)
        match = broker.match(
            side, remaining, bar, settings=settings, code=code, is_st=False, board=None,
            available_cash=own_cash, when=day_ts,
            limit_price=_limit_reference(bar, order) if side in _limit_sides(settings) else None,
        )
        # 资金只够买半张单时，按整手缩量的结果必须还在 8.1 的权重下限之上。缩到
        # 下限以下就不该成交：那不是"仓位轻一点"，是拿一笔连自己下限都不到的钱建了
        # 一个明天就要卖掉的仓——两趟费用换一个必然的换手（8.1 的权重区间是硬约束，
        # `_fit_cash` 在计划阶段就是按同一条规则砍的）。下限用**同一个式子**：写成
        # 绝对金额的话，总资产跌到 3 万时计划阶段合法的 3,400 元会被这里判成不合法。
        if match.filled and side == "BUY" and match.qty < remaining:
            amount = broker.order_amount(match.qty, float(match.price))
            floor = sizing_band(account.total_value(), settings)[0]
            if amount < floor - 1e-9:
                match = broker.MatchResult(
                    False, limited=match.limited,
                    reason=(f"只买得起 {match.qty} 股（{amount:,.2f} 元），不到 8.1 的"
                            f"权重下限 {floor:,.0f}，这一单放弃"),
                )
        # 20.7.1 第 9 条：钱不够这件事在这里落库——冻结额、可用额、跳空比，只有
        # 成交这一刻全都知道。10.3b 结算时缺的就是这几个数（只能靠分布反推）。
        short = None
        if side == "BUY":
            short = _cash_short(order, remaining, match, bar, own_cash,
                                _frozen_for(order, settings))
        if match.filled:
            try:
                if side == "BUY":
                    account.release(_frozen_for(order, settings))
                    account.apply_buy(code, match.qty, float(match.price), match.fee,
                                      day_ts.date(), lot=settings.trading.board_lot)
                else:
                    # 先解冻这张单自己占用的股数，否则"可卖"会把它自己排除在外。
                    account.unreserve(code, remaining)
                    account.apply_sell(code, match.qty, float(match.price), match.fee,
                                       day_ts.date())
                    account.settle_expected(_sell_net(order, settings))
            except AccountError as exc:
                # 账本与撮合不一致属于程序错误（钱/货是同一份状态算出来的），
                # 不在这里"修一下继续"，直接抛出去让这一天的运行失败。
                raise AccountError(f"{code} {side} 成交过账失败：{exc}") from exc
            if not dry_run:
                repo.apply_fill(str(order["id"]), float(match.price), match.qty, match.fee,
                                day_ts.date())
            result.executed.append({
                "order_id": str(order["id"]), "code": code, "side": side,
                "qty": match.qty, "price": match.price, "fee": match.fee,
                "amount": match.amount, "limited": match.limited,
                "reason": order.get("reason") or "",
            })
            if side == "BUY" and match.qty < remaining:
                # 开盘价高于委托价时 `affordable_qty` 会按整手缩量。缩掉的部分
                # **不再等第二天**：9.2 的顺延是给"涨停买不到"用的，而这里已经有
                # 一半成交了，留着半张单会让重复订单检查在明天误拦同一只票。
                if not dry_run:
                    repo.update_order_status(str(order["id"]), "CANCELLED", day_ts.date(),
                                             "资金不足，按整手缩量成交，余量撤销")
                    if short:
                        _record_cash_short(repo, short, day_ts)
                result.notes.append(
                    f"{code} 只买得起 {match.qty}/{remaining} 股（{match.price:.2f} 元开盘），"
                    "余量已撤"
                )
            elif side == "SELL":
                # 7.7.4 第 4 条：连续 2 个交易日跌停之后才卖出成功的标的，20 个交易日
                # 内禁止再买入。此前这条只写在规格里，`trading.limit_ban_days` 读进
                # Settings 之后没人用（2026-11-14 的配置审计查出来的第五处）。
                streak = _limit_down_streak_before(window, code, day_ts, settings)
                if streak >= 2:
                    until = _ban_until(calendar, day_ts, settings.trading.limit_ban_days)
                    if not dry_run:
                        repo.record_trade_ban(account.account_id, code, day_ts.date(), until,
                                              f"连续 {streak} 日跌停后才卖出成功")
                        repo.record_risk_event(
                            TRADE_BAN, day_ts.date(),
                            f"连续 {streak} 日跌停后才卖出成功，{until} 前禁止再买入",
                            codes=[code], action=f"禁买到 {until}",
                            payload={"order_id": str(order["id"]), "streak": streak,
                                     "banned_until": str(until)},
                        )
                    result.notes.append(
                        f"{code} 连续 {streak} 日跌停后才卖出，{until} 前禁止再买入（7.7.4）")
            continue

        # ---- 没成交 ----
        if side == "BUY":
            # 9.2：买不到就放弃这只，顺延下一位候选（7.7.2）。撤单并解冻。
            account.release(_frozen_for(order, settings))
            if not dry_run:
                repo.update_order_status(str(order["id"]), "CANCELLED", day_ts.date(),
                                         match.reason)
                if short:
                    _record_cash_short(repo, short, day_ts)
            result.cancelled.append({"code": code, "side": side, "reason": match.reason})
        else:
            # 7.7.4：卖单失效，持仓保留，下一交易日照同样规则重试。
            # 预计回款**当天冲销**：这张单刚刚被撮合过、没成交，钱今天到不了账，
            # 留在 `available_cash` 里就等于允许今天收盘后的买单拿一笔不存在的钱
            # 去下单。明天开盘重试时 `run_session` 会从还挂着的单子把它重建回来
            # （"这笔钱明天还要用来买"说的是跨日，不是跨过这次失败）。
            account.settle_expected(_sell_net(order, settings))
            if not dry_run:
                repo.record_risk_event(SELL_FAILED, day_ts.date(), match.reason, codes=[code],
                                       action="顺延次日重试",
                                       payload={"order_id": str(order["id"]),
                                                "qty": remaining})
            result.deferred.append({"code": code, "side": side, "reason": match.reason})


# ====================================================================== 卖出计划
def _plan_sells(repo: Repository, account: AccountState, ctx: risk.RiskContext,
                rank_map: Mapping[str, int | None], window: pd.DataFrame,
                day_ts: pd.Timestamp, settings: Settings,
                result: SessionResult, *, exrights: set[str] | None = None,
                today_bars: Mapping[str, Mapping[str, Any]] | None = None,
                killed: bool, dry_run: bool) -> int:
    """收盘后的卖出计划。返回提交的卖单数（按**只**计，不是按股）。

    `ctx.leaving` 会被填进"今天挂了卖单、明天开盘就会消失"的代码。买入计划要用它：
    换仓日满仓时，先卖出的位置当天就腾出来了（7.6.1 先卖后买），如果 `持仓数量`
    检查还把它们算在持仓里，一次完整的换手会连一只都买不进来。

    **除权卖出是唯一一个当天成交的卖单**（见 `_sell_at_close`），其余卖单照旧
    挂在收盘、次日开盘撮合。
    """
    st, rk = settings.strategy, settings.risk
    cap = ctx.holdings_cap
    held = list(account.holdings.values())
    # 环境降档/回撤降档时按**排名最差**的卖（7.8），不是按跌幅。
    ordered_holds = sorted(held, key=lambda h: (rank_map.get(h.code) is None,
                                                rank_map.get(h.code) or 10 ** 6, h.code))
    over = max(0, len(held) - cap)
    submitted = 0
    for holding in ordered_holds:
        code = holding.code
        if (code, risk.SELL) in ctx.pending:
            # 昨天挂的卖单还没了结（跌停卖不掉，或者同一天跑了两次）。不再下一张：
            # 重复的卖单只会把同一批股数卖两次，而账本只剩一份（8.3 第 14 条）。
            result.notes.append(f"{code} 已有卖单在挂，等它成交或失效（8.3 第 14 条）")
            continue
        rank = rank_map.get(code)
        held_days = _held_days(window, holding, day_ts)
        drop = _one_day_drop(window, code, day_ts)
        downs = _consecutive_limit_downs(window, code, day_ts, settings)
        exrights_today = bool(exrights and code in exrights)
        reason = ""
        if killed:
            reason = "kill"
        elif exrights_today:
            reason = "exrights"
        elif (drop <= rk.event_drop_chinext if rules.board_of(code) == rules.BOARD_CHINEXT
              else drop <= rk.event_drop_main) or downs >= 2:
            reason = "event"
        elif over > 0:
            reason = "tier"
            over -= 1
        elif result.rebalance and rank is not None and rank > st.sell_rank:
            # 缓冲区只对**当天有名次**的票生效。没有名次 = 当天不在池子里（停牌、
            # 跌破 2 元、流动性不够），那不是"排名下滑"；`research/evaluate.simulate()`
            # 的判据也是 `np.isfinite(r) and r > sell_rank`。把它当缓冲区卖掉，等于
            # 让"掉出池子"多换一笔手，第四阶段与脚本版对不上账。
            reason = "buffer"
        elif (result.rebalance and held_days >= st.time_stop_days
              and (rank is None or rank > st.buy_rank)):
            reason = "time"
        if not reason:
            continue

        qty = holding.sellable_available
        if qty <= 0:
            result.notes.append(f"{code} 命中 {EXIT_REASONS[reason]}，但 T+1 不可卖，顺延")
            continue
        price = float(ctx.prices.get(code) or holding.last_price or holding.avg_cost)
        intent = risk.Intent(code, risk.SELL, int(qty), price, EXIT_REASONS[reason])
        verdict = risk.check_sell(ctx, intent)
        if not verdict.allowed:
            _reject(repo, intent, verdict, day_ts, result, dry_run=dry_run)
            continue
        # 9.3 末段写的是"检测到事件就在**前一交易日收盘**强制卖出"。按 10.3 的通用
        # 口径挂成次日开盘成交，成交价就变成除权后的价格了——规则要躲的那笔缺口一分
        # 不少地落回账上。十六年回放里 65 笔除权卖出平均 -8.26%，其中约 6.7pp 就是
        # 缺口本身（= 1 − 除权比例），等于白送出去 4.5pp/年。所以这一支单独走
        # `_sell_at_close`：当天收盘价成交。
        if reason == "exrights" and _sell_at_close(repo, account, intent, today_bars, day_ts,
                                                  settings, result, dry_run=dry_run):
            submitted += 1
            # **不进 `ctx.leaving`**：那张位置在今天就真的没了（`apply_sell` 已经把它
            # 从持仓里删掉），`_plan_buys` 的 `len(account.holdings) - len(leaving)` 会
            # 把它减第二遍，于是凭空多出一个空位、一次买两只。
            result.exrights_sold.append(code)
            # 市值要跟着减：`ctx.market_value` 是收盘估值那一刻的数，位置已经不在
            # 持仓里了，8.3 第 2 步（总仓位）再把它加一遍就会拒掉一张合规的买单。
            ctx.market_value = round(ctx.market_value - intent.amount, 2)
            continue
        _submit(repo, account, intent, day_ts, settings, result, dry_run=dry_run)
        submitted += 1
        ctx.leaving.add(code)
        ctx.pending[(code, risk.SELL)] = int(qty)
    return submitted


def _sell_at_close(repo: Repository, account: AccountState, intent: risk.Intent,
                   today_bars: Mapping[str, Mapping[str, Any]] | None,
                   day_ts: pd.Timestamp, settings: Settings, result: SessionResult, *,
                   dry_run: bool) -> bool:
    """9.3 的除权强制卖出：**当天收盘价**成交，返回是否成交。

    为什么它不能走 10.3 的"T 收盘下单、T+1 开盘撮合"：触发条件是"明天除权"，而除权
    日的开盘价本身就是除权后的价格。挂成次日开盘成交，等于让持仓跨过那个缺口，9.3
    写这句话要避免的假亏损一分不少地留在账上。实测：十六年 65 笔除权卖出平均
    **-8.26%**，而脚本版（不复权、不判除权）同一批持仓没有这笔亏损。

    口径仍然是 10.3 的：成交价 = 收盘价 × (1 − 滑点)，费用按 10.4 算；跌停收盘时
    照样卖不掉（`decide_fill` 用当天的前收盘价算跌停区间），此时退回普通挂单，
    次日开盘再试——那时缺口已经发生，这是数据口径的代价，不是可以绕开的东西。
    """
    code = intent.code
    bar = dict((today_bars or {}).get(code) or {})
    # 用收盘价冒充"开盘价"喂给 `decide_fill`：它是"以什么价成交"的唯一入口，
    # 涨跌停区间、滑点、取整都在里面，抄一份就会有两份不一致的成交价公式。
    close_bar = {"open": float(intent.price),
                 "prev_close_raw": bar.get("prev_close_raw"),
                 "volume": bar.get("volume")}
    match = broker.match(risk.SELL, int(intent.qty), close_bar, settings=settings, code=code,
                         when=day_ts)
    if not match.filled:
        result.notes.append(f"{code} 除权前收盘卖不掉（{match.reason}），改挂次日开盘（9.3）")
        return False

    holding = account.holdings.get(code)
    if holding is not None:
        # 先冻结再解冻：`unreserve` 只保证"这份股数没被别处占用"，不走这一步就会
        # 在同样一笔股数上出现两张单（8.3 第 14 条）。
        holding.reserved = min(holding.qty, holding.reserved + int(intent.qty))
    account.unreserve(code, int(match.qty))
    account.apply_sell(code, int(match.qty), float(match.price), float(match.fee),
                       day_ts.date())
    order_id = ""
    if not dry_run:
        order_id = repo_module.new_id("O")
        repo.insert_order(order_id, account.account_id, code, risk.SELL, int(intent.qty),
                          float(intent.price), day_ts.date(), status="PENDING",
                          reason=intent.reason)
        # `traded_at = 当天`：这张单是当天成交的，不是次日。写成次日会让"除权前卖出"
        # 在库里去查不到——将来对账时只能看到一笔价格莫名跌了三成的成交。
        repo.apply_fill(order_id, float(match.price), int(match.qty), float(match.fee),
                        day_ts.date())
        repo.set_daily_decision(day_ts.date(), code, buy_signal=0,
                                skip_reason=intent.reason, only_if_unordered=False)
    result.executed.append({
        "order_id": order_id, "code": code, "side": risk.SELL,
        "qty": match.qty, "price": match.price, "fee": match.fee,
        "amount": match.amount, "limited": match.limited, "reason": intent.reason,
    })
    result.planned.append(TradePlan(code, risk.SELL, int(intent.qty), float(intent.price),
                                    intent.reason, note=order_id or "dry-run"))
    return True


def _held_days(window: pd.DataFrame, holding: Holding, day_ts: pd.Timestamp) -> int:
    """持有天数（**交易日**）。买入日当天算第 0 天，与 7.7.3 的"满 30 日"同口径。"""
    if holding.buy_date is None or window is None or window.empty:
        return 0
    frame = window[window["code"].astype(str) == holding.code]
    if frame.empty:
        return 0
    days = pd.DatetimeIndex(sorted(set(pd.to_datetime(frame["date"]).dt.normalize())))
    days = days[(days >= pd.Timestamp(holding.buy_date)) & (days <= day_ts)]
    return max(0, len(days) - 1)


def _one_day_drop(window: pd.DataFrame, code: str, day_ts: pd.Timestamp) -> float:
    """当日跌幅（用原始价）。**没有行情返回 0**，不返回 -1：停牌不是暴跌。"""
    rows = window[window["code"].astype(str) == code]
    if rows.empty:
        return 0.0
    rows = rows.assign(_d=pd.to_datetime(rows["date"]).dt.normalize()).sort_values("_d")
    today = rows[rows["_d"] == day_ts]
    if today.empty or "prev_close_raw" not in rows.columns:
        return 0.0
    prev = float(today.iloc[-1]["prev_close_raw"] or 0.0)
    close = float(today.iloc[-1].get("close_raw") or 0.0)
    if prev <= 0 or close <= 0:
        return 0.0
    return close / prev - 1.0


def _consecutive_limit_downs(window: pd.DataFrame, code: str, day_ts: pd.Timestamp,
                             settings: Settings) -> int:
    """最近连续跌停收盘的天数（7.7.2 优先级 3 的第二条）。"""
    rows = window[window["code"].astype(str) == code]
    if rows.empty:
        return 0
    rows = rows.assign(_d=pd.to_datetime(rows["date"]).dt.normalize())
    rows = rows[rows["_d"] <= day_ts].sort_values("_d")
    streak = 0
    for row in reversed(list(rows.to_dict("records"))):
        # 每一根 bar 用**它自己那天**的制度判：创业板 2020-08-24 前后是 10% 与 20%
        # 两套，用今天的比例回看十年前会把改革前的跌停一天都认不出（9.1）。
        if _limit_down(row.get("close_raw"), row.get("prev_close_raw"), code, settings,
                       when=row.get("_d")):
            streak += 1
        else:
            break
    return streak


def _limit_down_streak_before(window: pd.DataFrame, code: str, day_ts: pd.Timestamp,
                              settings: Settings) -> int:
    """截至**前一个交易日**收盘的连续跌停天数（7.7.4 第 4 条用）。

    与 `_consecutive_limit_downs` 只差一天，但这一天的方向不能错：成交当天若也
    跌停，卖单根本成交不了（`broker.match` 会判失效），所以"卖单被跌停挡了几天"
    要看的是成交日**之前**那一段。把成交日算进去，等于要求"卖掉那天还在跌停"，
    这条禁买令就永远不会触发——正是它此前二十年里一次也没生效的写法。
    """
    rows = window[window["code"].astype(str) == code]
    if rows.empty:
        return 0
    days = pd.to_datetime(rows["date"]).dt.normalize()
    earlier = days[days < day_ts]
    if earlier.empty:
        return 0
    return _consecutive_limit_downs(window, code, earlier.max(), settings)


def _ban_until(calendar: Sequence, day_ts: pd.Timestamp, days: int) -> date:
    """禁买令的最后一天：成交日之后第 `days` 个交易日（含当天）。

    用日历而不是自然日，因为"20 个交易日"在长假前后可以差出两周。日历不够长
    （回放跑到最后几天）时按 1.5 倍自然日外推——那种情况下回放已经结束了，
    取一个"不会提前解禁"的上界比取一个刚好卡住的日期安全。
    """
    index = trading_index(calendar, day_ts)
    if index >= 0 and index + days < len(calendar):
        return pd.Timestamp(calendar[index + days]).date()
    return (day_ts + pd.Timedelta(days=int(days * 1.5) + 5)).date()


def _exrights_next(portal: DataPortal, today_close: Mapping[str, float],
                   day_ts: pd.Timestamp, codes: Sequence[str], *,
                   only_large: bool = False) -> set[str]:
    """明天（或下次复牌那天）除权的代码（9.3 末段）。

    判据是"下一根的 `prev_close_raw` ≠ 今天的 `close_raw`"：`prev_close_raw` 是交易所
    给的**除权参考价**，所以事件本身是确定的。不确定的只是"多少是现金、多少是股份"，
    第一阶段的选择是强制卖出而不是猜拆分（理由见 `rules.exrights_ratio()`）。

    **为什么不能直接用窗口判断**：`_window_bars` 只取到 T 日，窗口里根本没有"下一根"，
    写成 `rows.iloc[index + 1]` 会永远越界、永远返回 False——除权卖出这条规则就变成
    死代码，而且死得看不出来（报告上只是"今年没有除权事件"）。所以这里显式向未来
    要一根 bar。

    **这是一次知情的未来数据**：除权除息日由董事会在几个月前公告，库里没有公告表，
    唯一能拿到"明天是除权日"的字段是下一根的 `prev_close_raw`。用它等于假设"公告
    一定能提前知道"，代价记在第九章 9.3 的说明里。不用它则持仓会跨过除权日：原始价
    一跳空，持仓市值凭空少一截，账面上就是一笔假亏损。
    """
    if not codes:
        return set()
    start = (day_ts + pd.Timedelta(days=1)).date()
    end = (day_ts + pd.Timedelta(days=45)).date()
    frame = portal.bars(codes=list(codes), start=start, end=end, as_of=end,
                        fields=["prev_close_raw"])
    if frame is None or frame.empty:
        return set()
    frame = frame.assign(_d=pd.to_datetime(frame["date"]).dt.normalize())
    frame = frame[frame["_d"] > day_ts].sort_values("_d")
    hits: set[str] = set()
    for code, group in frame.groupby(frame["code"].astype(str)):
        row = group.iloc[0]
        ratio = rules.exrights_ratio(row.get("prev_close_raw"), today_close.get(code))
        if ratio is None:
            continue
        # 9.3a：`only_large` 时小事件（分红 ≤ 5%）不算——它们改在除权日当天计
        # 现金分红（见 `_dividends_today`），持仓留在账上。
        if only_large and ratio >= rules.DIVIDEND_MIN_RATIO:
            continue
        hits.add(str(code))
    return hits


def _corporate_mode(settings: Settings) -> str:
    """9.3a 的开关读数：`sell`（现行）或 `dividend`（小事件按现金分红处理）。"""
    return str(getattr(settings.trading, "corporate_action", "sell") or "sell").strip().lower()


def _dividends_today(window: pd.DataFrame, holdings: Mapping[str, Any],
                     day_ts: pd.Timestamp, settings: Settings) -> list[dict[str, Any]]:
    """今天开盘前该计现金分红的持仓（9.3a）。

    判据与 `_exrights_next` 是**同一个事件的另一面**：那边在 T 日看"下一根的
    `prev_close_raw`"决定要不要卖，这边在除权日当天看"今天的 `prev_close_raw`
    与昨天的 `close_raw`"决定该派多少钱。两处都取交易所给的参考价，不自己算复权
    比值——下游永远比上游多一层错（6.1.1 修过一次口径）。

    每股分红 = `昨天的 close_raw − 今天的 prev_close_raw`，只在 `k ≥ 0.95` 时成立；
    大事件由 `rules.cash_dividend` 返回 None，仍走强制卖出。
    """
    if not holdings or window is None or window.empty:
        return []
    if "prev_close_raw" not in window.columns or "close_raw" not in window.columns:
        return []
    frame = window[window["code"].astype(str).isin(set(holdings))]
    if frame.empty:
        return []
    frame = frame.assign(_d=pd.to_datetime(frame["date"]).dt.normalize())
    out: list[dict[str, Any]] = []
    for code, group in frame.groupby(frame["code"].astype(str)):
        group = group.sort_values("_d")
        today = group[group["_d"] == day_ts]
        prior = group[group["_d"] < day_ts]
        if today.empty or prior.empty:
            continue
        ref = today.iloc[-1].get("prev_close_raw")
        base = prior.iloc[-1].get("close_raw")
        per = rules.cash_dividend(ref, base, tick=settings.trading.price_tick)
        if per is None:
            continue
        holding = holdings[code]
        out.append({
            "code": str(code), "per_share": float(per), "qty": int(holding.qty),
            "k": round(float(ref) / float(base), 6),
        })
    return out


# ====================================================================== 买入计划
def _plan_buys(repo: Repository, account: AccountState, ctx: risk.RiskContext,
               candidate_rows: Sequence[Mapping[str, Any]],
               closes: Mapping[str, float], day_ts: pd.Timestamp, settings: Settings,
               result: SessionResult, *, blocked: set[str] | None = None,
               banned: Mapping[str, str] | None = None,
               names: Mapping[str, str] | None = None, forbid_st: bool = True,
               tag: str = "7.6.2", max_slots: int | None = None,
               dry_run: bool) -> None:
    """7.6.2 的买入门槛 + 8.2 的仓位 + 8.3.4 的十条检查。

    两轮：第一轮只在前 `buy_rank` 名里选；还有空位时第二轮才顺延到 `sub_rank`。
    顺延只解决"买不到（涨停/买不起/买满了）"，不解决"觉得后面那只更好"（7.6.2）。
    第二轮**不重看第一轮已经试过的票**：那些票已经被拒绝或已经下单，再看一遍只会
    把同一条拒绝理由重复写进 `order_attempts`，把拒绝原因分布算歪。

    `blocked` 是**今天开盘刚失败**的票（涨停/资金不足）。补位时要跳过它们：同一天
    再买一次结果一样，而重复记一条拒绝会把拒绝统计灌水。

    `banned` 是 7.7.4 第 4 条的禁买令 `{代码: 禁买到哪天}`。它不进 8.3.4 的十条链：
    检查顺序是规格定的，多插一条就把 `order_attempts.rejected_by` 的分布改掉了。
    这里的处理与 `blocked` 同层——先跳过，再记一条 `禁买令` 的拒绝，这样它仍然
    能在 11.12 里被数到，只是不占十条链里的位置。

    `forbid_st` / `names` 是 7.2.7：**风险警示股（ST / *ST）一律不买**。判据是当日
    简称的**前缀**（`strategy.universe.is_st_name`）。简称表里查不到的票**同样不买**
    ——"查不到"不能当成"不是 ST"，那会让这条规则只在数据齐全时才成立。拒绝记成
    `ST禁买`（查不到记 `数据有效性`），与 `banned` 同层，不进十条链。

    `tag` 与 `max_slots` 只服务 7.6.1a 的补位：`tag` 进 `orders.reason`，用来回答
    "这个周期补过没有"；`max_slots` 把这一次的空位压到 1 个。默认值下这两行都不
    生效，调仓日的路径与以前逐字相同。
    """
    st = settings.strategy
    blocked = set(blocked or ())
    banned = dict(banned or {})
    # 7.2.7 跳过的风险警示股，循环结束后汇总成一条备注（逐只的拒绝已经落在
    # `order_attempts` 里，这里只是为了控制台能一眼看到"今天差点买了 ST"）。
    st_skipped: list[str] = []
    # 还挂着的买单也占位置：它们是"已经决定要买、只是还没成交"。不算进来，
    # 同一天跑第二次就会再下一轮买单，一只票变成两张单（8.3 第 14 条）。
    pending_buys = {code for (code, side) in ctx.pending if side == risk.BUY}
    # 今天挂了卖单的位置明天开盘就空出来了（7.6.1 先卖后买），所以要从持仓里减掉。
    slots = (ctx.holdings_cap - (len(account.holdings) - len(ctx.leaving))
             - len(pending_buys - set(account.holdings)))
    # 7.6.1a：补位一次只补一个位置。`max_slots` 只压上限，不抬高下限——
    # 没有空位时 `slots` 已经是 0，这里不会把它变成 1。
    if max_slots is not None:
        slots = min(slots, int(max_slots))
    if slots <= 0:
        return
    held = set(account.holdings)
    tried: set[str] = blocked | pending_buys
    for limit in (st.buy_rank, st.sub_rank):
        if slots <= 0:
            break
        for row in candidate_rows:
            if slots <= 0:
                break
            rank = row["rank"]
            if rank is None or int(rank) > limit:
                continue
            code = str(row["code"])
            if code in held or code in tried:
                continue
            tried.add(code)
            if code in banned:
                _reject_note(repo, code, TRADE_BAN,
                             f"7.7.4 第 4 条：{banned[code]} 前不得买入",
                             day_ts, result, dry_run=dry_run)
                continue
            # 7.2.7：风险警示股一律不买。放在价格与仓位之前——一只 ST 该不该买与
            # 它今天多少钱无关，先把结论定下来，后面的计算就不必再做。
            if forbid_st:
                label = (names or {}).get(_sec_code(code))
                if label is None:
                    _reject_note(repo, code, "数据有效性",
                                 "证券简称表里没有这只票，无法确认是否风险警示"
                                 "（7.2.7 宁可不买）",
                                 day_ts, result, dry_run=dry_run)
                    continue
                if is_st_name(label):
                    st_skipped.append(f"{label}({code})")
                    _reject_note(repo, code, ST_BAN,
                                 f"{label} 是风险警示股（ST/*ST），7.2.7 一律禁买",
                                 day_ts, result, dry_run=dry_run)
                    continue
            price = closes.get(code)
            if price is None:
                result.rejected.append({"code": code, "by": "数据有效性",
                                        "note": "当日无收盘价，买不了"})
                continue
            qty, amount, note = position_sizing(ctx.total_value, float(price), settings)
            if qty <= 0:
                _reject_note(repo, code, "单只金额", note, day_ts, result, dry_run=dry_run)
                continue
            # 8.2 的目标金额是"总资产 ÷ 6"，它不认识现金；现金不够时按**整手往下砍**
            # 到付得起为止，砍不到 8.1 的权重下限就不做。整笔放弃的代价是一个空位
            # 空到下一个调仓日（最多 20 个交易日），而 8.1 的权重区间本来就允许单笔
            # 小于目标——但**不允许**把 8.2 已经算合法的单再判成不合法。
            floor_amount = sizing_band(ctx.total_value, settings)[0]
            qty, amount = _fit_cash(qty, float(price), ctx.available_cash, floor_amount, settings)
            if qty <= 0:
                # 现金已经买不起这一档价格的票（不是这只票的错），下一只可能更便宜，
                # 所以是 continue 而不是 return——return 会把剩下的空位一起扔掉。
                #
                # 这一条以前只写进 `result.notes`，落盘里什么都没有，于是 20.3.1 的
                # 空仓归因只能从流水反推。**现在落成 `order_attempts` 的一条拒绝**
                # （`rejected_by = 现金不足`）：它不是 8.3.4 十条链里新插的一环——
                # 现金检查本来就在仓位计算之后、风控链之前，这里只是把已经发生的
                # 拒绝记下来。口径影响见规格 11.12 与 20.3.1。
                _reject_note(repo, code, "现金不足",
                             f"可用现金 {ctx.available_cash:,.2f} 买不起 {code} 一张合规单"
                             f"（下限 {floor_amount:,.0f}），换后面的候选",
                             day_ts, result, dry_run=dry_run)
                continue
            intent = risk.Intent(code, risk.BUY, qty, float(price), f"{tag} 排名 {int(rank)}")
            verdict = risk.check_buy(ctx, intent)
            if not verdict.allowed:
                _reject(repo, intent, verdict, day_ts, result, dry_run=dry_run)
                continue
            order_id = _submit(repo, account, intent, day_ts, settings, result,
                               dry_run=dry_run)
            held.add(code)
            slots -= 1
            # 现金会随每张买单减少（冻结），后面的单必须看到新的余额；
            # 市值要加上本单的金额，否则 8.3 第 2 条永远只看到"买之前"的仓位。
            ctx.available_cash = account.available_cash
            ctx.market_value = round(ctx.market_value + amount, 2)
            if not dry_run:
                repo.set_daily_decision(day_ts.date(), code, buy_signal=1, ordered=1,
                                        order_id=order_id, skip_reason=None)

    if st_skipped:
        result.notes.append(f"ST 禁买（7.2.7）：跳过 {'、'.join(st_skipped)}")


def _submit(repo: Repository, account: AccountState, intent: risk.Intent,
            day_ts: pd.Timestamp, settings: Settings, result: SessionResult, *,
            dry_run: bool) -> str:
    """下单：冻结资金/冻结股数 → 写 orders（PENDING） → 记一条计划。"""
    order_id = repo_module.new_id("O")
    frozen = 0.0
    if intent.side == risk.BUY:
        amount = broker.order_amount(intent.qty, intent.price)
        frozen = round(amount + broker.estimate_fee("BUY", amount, settings.cost), 2)
    plan = TradePlan(intent.code, intent.side, intent.qty, intent.price, intent.reason)
    if not dry_run:
        repo.insert_order(order_id, account.account_id, intent.code, intent.side,
                          intent.qty, intent.price, day_ts.date(), status="PENDING",
                          reason=intent.reason)
        if intent.side == risk.BUY:
            account.reserve(frozen)
        else:
            holding = account.holdings.get(intent.code)
            if holding is not None:
                holding.reserved = min(holding.qty, holding.reserved + intent.qty)
            # 卖单挂出去就把预计回款记上：T+1 限制的是股份不是资金，这笔钱今天
            # 就能用来买（7.6.1），只是要显式记账，不能凭空加进 cash。
            account.expect(_sell_net({"qty": intent.qty, "price": intent.price}, settings))
            repo.set_daily_decision(day_ts.date(), intent.code, buy_signal=0,
                                    skip_reason=intent.reason, only_if_unordered=False)
    plan.note = order_id if not dry_run else "dry-run"
    result.planned.append(plan)
    return order_id


def _reject(repo: Repository, intent: risk.Intent, verdict: risk.Verdict,
            day_ts: pd.Timestamp, result: SessionResult, *, dry_run: bool) -> None:
    rejection = verdict.rejection
    check = rejection.check if rejection else "未知"
    note = rejection.note if rejection else ""
    _reject_note(repo, intent.code, check, note, day_ts, result, dry_run=dry_run,
                 intent=intent, rejection=rejection)


def _reject_note(repo: Repository, code: str, check: str, note: str, day_ts: pd.Timestamp,
                 result: SessionResult, *, dry_run: bool,
                 intent: risk.Intent | None = None,
                 rejection: risk.Rejection | None = None) -> None:
    result.rejected.append({"code": code, "by": check, "note": note})
    if dry_run:
        return
    repo.record_order_attempt(
        day_ts.date(), code, intent.side if intent else "BUY",
        intent.qty if intent else None, check,
        None if rejection is None else rejection.value,
        None if rejection is None else rejection.threshold, note,
    )
    repo.set_daily_decision(day_ts.date(), code, buy_signal=0, skip_reason=f"{check}：{note}")
