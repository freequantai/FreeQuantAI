# Copyright https://aquantai.hongsu.top/

"""持仓建议列的口径：**只复述规则，不判断行情**。

这张表上的"建议"不是预测，是"如果现在这一刻把 7.6.2 / 7.7 / 8.2 的规则跑一遍，这只票会
落在哪一档"。所以它只有五种取值，每一种都能被一条具体规则指出来——写不清出处的建议，
在盘后复盘时会变成第二个策略，而那个策略从来没被回测过。

1. **明日卖出**：账本里已经有这张卖单（`SELL`，`NEW/PENDING/PARTIALLY_FILLED`）。理由用
   `orders.reason` 原文——那是下单当时写下的，不是事后解释的。
2. **待调仓日卖出**：两种触发——名次越过 `sell_rank`（7.6.2 缓冲区），或持有天数达到
   `time_stop_days` 且名次已出候选（7.7 时间止损）。这两种卖单**只在调仓日才挂**
   （`engine._plan_sells` 里的 `result.rebalance` 条件），所以今天在 `orders` 里看不到，
   但下一个调仓日它会被卖掉。这一条最容易漏，也最容易让人误以为"没卖单就是没事"。
3. **持有·候选内 / 持有·替补 / 持有·缓冲带**：按名次落在 7.6.2 的三段里。
4. **持有·无行情**：当天没有名次（停牌、跌破 2 元、流动性不足）。7.7 明确"没有名次不算
   排名下滑"，所以**不按缓冲区卖**；但 7.7 的时间止损认它——`engine._plan_sells` 的判据
   原文是 `held_days >= time_stop_days and (rank is None or rank > buy_rank)`，也就是
   "掉出池子"视同"已出候选"，持有满期后的下一个调仓日照样卖出。所以这一档只在**没满期**
   时出现，满了就升成"待调仓日卖出"——把两者混成一句"查数据"，等于替规则撒谎。
5. **查数据**：连当天的名次表都没有（`daily_universe` 还没有记录）。这是数据层面的失败，
   不是个股的判断，所以只在整张表缺失时出现。
6. **异常：挂着买单**：已有持仓却挂着 `BUY`。规则里不该出现，出现就是账本有事。

**为什么不给"加仓 / 减仓"**：这套策略的仓位是 `n_hold` 只等额、每只 10.7%～18%（8.2），
没有加减的档位。多写一个"建议"，就会有人照着去加减仓——那是一条没有回测过的路，
而且它会把 20.4 的样本再花一次。
"""
from __future__ import annotations

from typing import Mapping

BUY = "BUY"
SELL = "SELL"

HOLD_INNER = "持有·候选内"
HOLD_SUB = "持有·替补"
HOLD_BUFFER = "持有·缓冲带"
HOLD_NO_RANK = "持有·无行情"
SELL_TOMORROW = "明日卖出"
SELL_NEXT_REBALANCE = "待调仓日卖出"
CHECK_DATA = "查数据"
ODD = "异常：挂着买单"


def advise(*, rank: int | None, buy_rank: int, sub_rank: int, sell_rank: int,
           held_days: int | None = None,
           time_stop_days: int | None = None,
           pending: Mapping[str, Mapping] | None = None,
           rank_day: str | None = "—",
           last_rank_day: str | None = None) -> tuple[str, str]:
    """返回 (建议, 依据)。`pending` 是"这只票当前的未了结委托"，按方向索引。

    顺序不是随手排的，它**抄的是 `engine._plan_sells` 的 if 链**（第 894～913 行）：
    已经挂出去的卖单压过一切（它明天开盘就会成交，此时再说"持有"就是错的）；缓冲区压过
    时间止损（同一天两条都命中，`reason` 记的是 buffer）；没有名次时缓冲区那一支根本进不去，
    只剩下时间止损——所以"掉出池子"不是免死金牌。

    `rank_day=None` 表示库里根本没有名次表（`daily_universe` 空）；`last_rank_day` 只用于
    在"无行情"那一档把"最后一次有名次是哪天"写进依据，省得人去翻。
    """
    pending = pending or {}
    if SELL in pending:
        why = str(pending[SELL].get("reason") or "").strip() or "已挂卖单"
        qty = pending[SELL].get("qty")
        return SELL_TOMORROW, f"{why}（{qty} 股）" if qty else why
    if BUY in pending:
        return ODD, "已有持仓却挂着买单——规则里不该出现，先查账再动"

    if rank_day is None:
        return CHECK_DATA, "库里没有 daily_universe 记录（screen 还没跑过），名次无从判断"

    if rank is None:
        # 7.7：没有名次不算排名下滑，缓冲区不卖；但时间止损把它当"已出候选"。
        if (time_stop_days is not None and held_days is not None
                and held_days >= time_stop_days):
            return SELL_NEXT_REBALANCE, (
                f"持有 {held_days} 日 ≥ 时间止损 {time_stop_days} 日，且当天不在池子里"
                f"（视同出候选）——下一个调仓日挂卖单")
        seen = f"，最后一次有名次 {last_rank_day}" if last_rank_day else ""
        left = "" if (time_stop_days is None or held_days is None) else (
            f"；已持有 {held_days}/{time_stop_days} 日，满期后的调仓日会按时间止损卖出")
        return HOLD_NO_RANK, (
            f"当天不在股票池（停牌 / 跌破 2 元 / 流动性不足），7.7 不当缓冲区卖{seen}{left}")
    rank = int(rank)

    if rank > sell_rank:
        return SELL_NEXT_REBALANCE, (
            f"名次 {rank} 越过 {sell_rank}（缓冲区），卖单在下一个调仓日挂出")
    if (time_stop_days is not None and held_days is not None
            and held_days >= time_stop_days and rank > buy_rank):
        return SELL_NEXT_REBALANCE, (
            f"持有 {held_days} 日 ≥ 时间止损 {time_stop_days} 日，且名次 {rank} 已出候选")

    if rank <= buy_rank:
        return HOLD_INNER, f"名次 {rank} ≤ {buy_rank}"
    if rank <= sub_rank:
        return HOLD_SUB, f"名次 {rank} ≤ {sub_rank}（替补区，仍安全）"
    return HOLD_BUFFER, (f"名次 {rank} 在缓冲带内，距卖出线 {sell_rank - rank} 名")
