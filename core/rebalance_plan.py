# Copyright https://aquantai.hongsu.top/

"""调仓计划：下一个调仓日会发生什么——**只复述规则，不预测行情**。

界面上的"调仓计划"很容易长成第二个策略：一旦它写"建议关注"或"预计补涨"，就没人再
看回测了。所以这里的每一行都必须能指回一条规则：

1. **哪天调仓**：`engine.is_rebalance_day`——锚在交易日历第一天、每 `rebalance_days`
   个交易日一次（7.6.1）。日历取行情与指数的日期并集（6.1.1 第 3 条），与引擎
   `DataPortal.trading_days` 同一口径；界面侧只读 `date` 一列，不读整张表。
2. **卖什么**：`holding_advice.advise()`——它就是 `engine._plan_sells` 的 if 链。
   事件暴跌（`event`）、环境/回撤降档（`tier`）、熔断（`kill`）用当天行情才知道，
   这里不算，也不猜；计划里数到的只有"缓冲区"与"时间止损"这两支。
3. **买什么**：`engine._plan_buys` 的两轮——先在前 `buy_rank` 名里选，空位没填满才
   顺延到 `sub_rank`（顺延只解决"买不到"，不解决"觉得后面那只更好"）；单票预算走
   8.2 的 `position_sizing`，与下单时同一个函数。

**这两张表是"顺序"，不是"名单"。** 涨停、买不起、禁买令、资金不足都会让当天的成交
名单往后挪，而这些只有开盘后才知道。计划的作用是让人提前一眼看懂方向，不是替引擎
做决定——所以界面上那句话必须和表一起出现。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from core.holding_advice import SELL_NEXT_REBALANCE, SELL_TOMORROW, advise
from strategy.universe import is_st_name
from trading.engine import is_rebalance_day, position_sizing, trading_index

__all__ = ["calendar_from_cache", "calendar_gap", "next_day_estimate", "build", "SELL_TAGS",
           "DISCLAIMER", "DISCLAIMER_HEAD", "DISCLAIMER_TAIL"]

SELL_TAGS = (SELL_TOMORROW, SELL_NEXT_REBALANCE)
CALENDAR_TABLES = ("prices", "index")

# 这句必须和表一起出现——桌面端（app.py 12.4）与手机端（tools/mobile_api.py /api/plan）
# 从**同一个常量**取，两处各写一份迟早会分叉，而分叉的那一份没人会去核对。
DISCLAIMER_HEAD = "这两张表是顺序，不是名单。"
DISCLAIMER_TAIL = ("涨停、买不起、禁买令、资金不足都会让当天的成交名单往后挪，"
                   "而这些只有开盘后才知道。计划是让人提前看懂方向，不替引擎做决定。")
DISCLAIMER = DISCLAIMER_HEAD + DISCLAIMER_TAIL


def calendar_from_cache(cache_dir: str | Path, as_of) -> list[date]:
    """交易日历 = 行情与指数的日期并集，且 ≤ `as_of`。

    口径抄 `DataPortal.trading_days`（6.1.1 第 3 条：只看行情会漏"全市场停牌"的日子，
    只看指数会漏指数缺年的那一段）。但这里**只读 `date` 一列**——整张 `prices` 有一千
    多万行，界面进程读不动，而日期只有几千个不同值。

    返回空列表表示缓存里没有可用的日期，调用方按"算不出来"处理，不要退化成"今天"。
    """
    stamp = pd.Timestamp(as_of).normalize()
    days: set[date] = set()
    for name in CALENDAR_TABLES:
        path = Path(cache_dir) / f"{name}.parquet"
        if not path.exists():
            continue
        try:
            column = pd.read_parquet(path, columns=["date"])["date"]
        except (OSError, ValueError, KeyError):
            continue
        # 先 `unique` 再转 date：`prices.date` 有一千三百万行，逐行 `.date()` 是
        # **十三秒**（一千三百万次 Python 调用），而不同的日期只有四千个。
        for value in _unique_days(column):
            if pd.Timestamp(value) <= stamp:
                days.add(pd.Timestamp(value).date())
    return sorted(days)


def _unique_days(column: pd.Series) -> np.ndarray:
    """一列日期的去重值（排序、去 NaT）。一千三百万行进去，四千个值出来。"""
    values = column.to_numpy()
    values = values[~pd.isna(values)]
    return np.unique(values) if len(values) else values


def calendar_gap(calendar: Sequence[date], day, every: int) -> tuple[bool, int]:
    """（今天是不是调仓日，净值日之后还有几个交易日）。

    第二个值 0 表示"就是今天"，-1 表示算不出来（日历空、或这一天不在日历里）。
    不按自然日推：节假日与停牌在日历上说不清，而"还有几天"是要给挂单排期用的。
    """
    if not calendar or int(every) <= 0:
        return False, -1
    index = trading_index(calendar, day)
    if index < 0:
        return False, -1
    width = int(every)
    if is_rebalance_day(calendar, day, width):
        return True, 0
    return False, width - index % width


def next_day_estimate(day, left: int) -> date | None:
    """从锚点往后数 `left` 个**工作日**，估出下一个调仓日。

    只能估：交易日历只到行情末日为止，"明天"是不是交易日、有没有节假日，这里一概
    不知道。所以返回的是估算值，界面上必须让它和"还有 N 个交易日"一起出现——
    **那个数才是准的**，日期只是为了让人排期。

    起点是锚点本身而不是日历最后一天：日历可能比锚点长（行情更新了、账本还没跑），
    从那头往后再数一遍就会多跳好几个交易日。

    `left` 为 0 返回锚点当天，负数（算不出来）或 `day` 为空时返回 None。
    """
    if day is None or left < 0:
        return None
    cursor = pd.Timestamp(day).date()
    step = 0
    while step < left:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            step += 1
    return cursor


def build(*, day, calendar: Sequence[date], every: int,
          holdings: Sequence[Mapping[str, Any]], ranks: Mapping[str, int | None],
          rank_day: str | None, pending: Mapping[str, Mapping[str, Mapping]],
          cash: float, total_value: float, settings,
          names: Mapping[str, str] | None = None,
          closes: Mapping[str, float] | None = None) -> dict:
    """把规则跑一遍，返回一张能直接画的计划。

    `holdings` 的每一行要有 `code / qty / last_price / held_days`（可选 `rank`）；
    `pending` 是 `{code: {"SELL": {...}, "BUY": {...}}}`——即页面上已经在账本里的未了结
    委托；`closes` 是候选股的最近收盘价（取不到就不给预算，不拿 0 代替）。

    `day` 是**锚点**（净值日与行情末日里较晚的那一个），可以是 `None`：那时日历必然也是
    空的，调仓日算不出来，但"卖什么"这半张表仍然是账本事实。
    """
    names = dict(names or {})
    closes = dict(closes or {})
    strategy, risk = settings.strategy, settings.risk
    is_today, left = (False, -1) if day is None else calendar_gap(calendar, day, every)
    notes: list[str] = []

    rows: list[dict] = []
    for item in holdings:
        code = str(item["code"])
        rank = item.get("rank")
        qty = int(item["qty"])
        orders = pending.get(code) or {}
        advice, why = advise(
            rank=None if rank is None else int(rank),
            buy_rank=strategy.buy_rank, sub_rank=strategy.sub_rank,
            sell_rank=strategy.sell_rank, held_days=item.get("held_days"),
            time_stop_days=strategy.time_stop_days, pending=orders,
            rank_day=rank_day, last_rank_day=item.get("last_rank_day"))
        sell_order = orders.get("SELL") or {}
        price = item.get("last_price")
        move = int(sell_order.get("qty") or qty) if advice in SELL_TAGS else qty
        rows.append({
            "code": code, "name": names.get(code, ""), "advice": advice, "reason": why,
            "qty": qty, "sell_qty": move, "rank": rank,
            "price": None if price is None else float(price),
            "amount": None if price is None else float(price) * move,
            "held_days": item.get("held_days"),
        })

    sells = [row for row in rows if row["advice"] in SELL_TAGS]
    keeps = [row for row in rows if row["advice"] not in SELL_TAGS]

    # —— 空位：`_plan_buys` 的同一个式子（先卖后买，所以卖掉的算空出来；
    # 已经挂着的买单占位置，否则同一天跑两次会重复下单）。
    held = {str(item["code"]) for item in holdings}
    leaving = {row["code"] for row in sells}
    pending_buys = {code for code, sides in pending.items() if "BUY" in sides}
    cap = int(risk.max_holdings)
    slots = cap - (len(holdings) - len(leaving)) - len(pending_buys - held)
    slots = max(0, slots)

    # —— 买什么：两轮。第二轮只在第一轮填不满时进，且不重复试已经试过的票。
    #
    # 7.2.7：风险警示股（ST / *ST）一律不买，与引擎同一个判据（`is_st_name`）。
    # 这里必须跟着剔，否则页面会显示"下一只买 ST 某只"，而第二天引擎跳过它——
    # 一张与实际执行对不上的计划，比没有计划更坏。
    ordered = sorted((int(r), str(c)) for c, r in ranks.items() if r is not None)
    candidates: list[dict] = []
    st_skipped: list[str] = []
    tried = set(held - leaving) | pending_buys
    for limit, label in ((int(strategy.buy_rank), "候选内"),
                         (int(strategy.sub_rank), "补位")):
        for rank, code in ordered:
            if len(candidates) >= slots:
                break
            if rank > limit or code in tried:
                continue
            tried.add(code)
            if is_st_name(names.get(code)):
                st_skipped.append(f"{names.get(code)}({code})")
                continue
            price = closes.get(code)
            if price is None or price <= 0:
                candidates.append({"rank": rank, "code": code, "name": names.get(code, ""),
                                   "price": None, "qty": 0, "amount": 0.0, "round": label,
                                   "why": "取不到最近收盘价，预算算不出来"})
                continue
            qty, amount, why = position_sizing(float(total_value), float(price), settings)
            candidates.append({"rank": rank, "code": code, "name": names.get(code, ""),
                               "price": float(price), "qty": int(qty),
                               "amount": float(amount), "round": label, "why": why})

    proceeds = sum(row["amount"] or 0.0 for row in sells)
    available = float(cash) + proceeds
    need = sum(row["amount"] for row in candidates)
    shortfall = max(0.0, need - available)

    if rank_day is None:
        notes.append("库里没有 `daily_universe`（`screen` 还没跑过），名次与候选都无从判断。")
    if not calendar:
        notes.append("行情缓存里没有交易日历：调仓日算不出来，下面只剩账本上的事实。")
    if shortfall > 0:
        notes.append(f"买入需求 {need:,.0f} 超过可动用 {available:,.0f}，"
                     f"差 {shortfall:,.0f}——当天引擎会按整手缩量，最后一只可能买不进。")
    if st_skipped:
        notes.append(f"7.2.7 已剔除 {len(st_skipped)} 只风险警示候选："
                     f"{'、'.join(st_skipped)}（ST / *ST 一律不买）")
    elif not names:
        notes.append("没有证券简称表，本页无法校验 ST 禁买；引擎侧仍会按当日简称拦。")
    if sells:
        notes.append(f"卖出回款按**最近收盘价**估 {proceeds:,.0f} 元；"
                     "实际按成交日开盘价与限价重算（10.3a）。")

    return {
        "day": None if day is None else str(day), "is_today": is_today,
        "trading_days_left": left, "next_day": next_day_estimate(day, left),
        "rank_day": rank_day, "every": int(every), "rows": rows, "sells": sells, "keeps": keeps,
        "slots": slots, "candidates": candidates,
        "cash": float(cash), "proceeds": proceeds, "available": available,
        "need": need, "shortfall": shortfall, "notes": notes,
        "missing": None if (calendar and rank_day) else "、".join(
            what for what, ok in (("交易日历", bool(calendar)), ("名次表", rank_day is not None))
            if not ok) or None,
    }
