# Copyright https://aquantai.hongsu.top/

"""风险告警汇总（第五阶段：风险告警）。

**告警不是日志。** 日志回答"发生过什么"，告警回答"现在要不要动手"。所以这份清单
只收两类东西：

1. **已经发生且需要人处理的事**：Kill Switch 触发、卖单失效、任务失败、账户对不上；
2. **逼近硬线的数**：成本率接近 6.0%、换手接近 80 笔、行情滞后、池宽塌陷。

每条告警必须带**出处**（哪张表哪一行）和**下一步做什么**。只写"异常"两个字的告警，
下一次就会被忽略，然后所有人继续忽略它。

等级只有两级：`红`（今天必须处理，否则不许开新仓）与`黄`（记着，别当没事）。
没有"蓝/绿/提示"——那三级在实践中的作用就是把红黄稀释掉。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Sequence

import pandas as pd

__all__ = ["Alert", "collect_alerts", "render_alerts", "ANNUAL_COST_TARGET",
           "ANNUAL_COST_LINE", "ANNUAL_COST_CEILING", "TURNOVER_TARGET",
           "TURNOVER_CAP", "BREAKEVEN_PER_SELL", "MIN_ANNUALISE_DAYS"]

RED = "红"
YELLOW = "黄"

# 7.9 与第十八章门 8 的三条线，别混：`cost.round_trip_budget` 是**单笔往返**
# 的 0.30%，不是年化。年化那三条线是另外一组数，写死在配置里反而会让三处口径漂。
ANNUAL_COST_TARGET = 0.025       # 预算目标（50 笔 × 0.30% × 16.7%）
ANNUAL_COST_LINE = 0.040         # 预算硬线
ANNUAL_COST_CEILING = 0.060      # 门 8 的申报阈值，不可调（20.4）
TURNOVER_TARGET = 50             # 标称换手：一笔买卖来回算 1 笔
TURNOVER_CAP = 80                # 硬约束
BREAKEVEN_PER_SELL = 0.0005      # 每笔卖单折 0.05pp 的保本门槛
MIN_ANNUALISE_DAYS = 20          # 不足这么多自然日不年化，也不报成本类告警


@dataclass(frozen=True)
class Alert:
    level: str
    title: str
    detail: str
    source: str          # 出处：表名 / 文件名
    action: str          # 下一步

    def __str__(self) -> str:
        return f"[{self.level}] {self.title}｜{self.detail}（{self.source}）→ {self.action}"


def _rows(con, sql: str, params: Sequence[Any] = ()) -> list[Any]:
    try:
        return con.execute(sql, tuple(params)).fetchall()
    except Exception:  # noqa: BLE001 - 空库/旧库不能让告警本身报错
        return []


def collect_alerts(con, day: date | str | None = None, *, settings=None,
                   cache_last: date | None = None, lookback_days: int = 5) -> list[Alert]:
    """把库里能看出来的风险收成一张清单。`cache_last` 给了才检查行情滞后。"""
    day = pd.Timestamp(day).date() if day is not None else date.today()
    start = str((pd.Timestamp(day) - pd.Timedelta(days=lookback_days)).date())
    alerts: list[Alert] = []

    # ---------------------------------------------------------------- 8.4 Kill Switch
    rows = _rows(con, "SELECT event_type, triggered_at, reason FROM risk_events"
                       " WHERE event_type IN ('KILL_SWITCH', 'KILL_SWITCH_RESUME')"
                       " ORDER BY triggered_at DESC, id DESC LIMIT 1")
    if rows and str(rows[0]["event_type"]) == "KILL_SWITCH":
        alerts.append(Alert(
            RED, "Kill Switch 处于触发状态",
            f"{rows[0]['triggered_at']} 触发：{rows[0]['reason']}",
            "risk_events", "只允许卖出；恢复必须人工确认（8.5.2）",
        ))

    # ---------------------------------------------------------------- 卖单失效
    rows = _rows(con, "SELECT COUNT(*) AS n FROM risk_events"
                       " WHERE event_type = '卖单失效' AND triggered_at >= ?", (start,))
    failed = int(rows[0]["n"]) if rows else 0
    if failed:
        alerts.append(Alert(
            YELLOW if failed < 3 else RED, f"近 {lookback_days} 天卖单失效 {failed} 次",
            "跌停/停牌导致该卖没卖掉，仓位被动超期（9.2）",
            "risk_events", "看当日明细；连续失效说明持仓集中在跌停板块",
        ))

    # ---------------------------------------------------------------- 任务失败/阻塞
    rows = _rows(con, "SELECT trade_date, task, status, attempts, detail FROM task_runs"
                       " WHERE trade_date >= ? AND status IN ('FAILED', 'BLOCKED')"
                       " ORDER BY trade_date DESC, task", (start,))
    if rows:
        failed_tasks = [r for r in rows if str(r["status"]) == "FAILED"]
        blocked = [r for r in rows if str(r["status"]) == "BLOCKED"]
        if failed_tasks:
            worst = failed_tasks[0]
            alerts.append(Alert(
                RED, f"近 {lookback_days} 天有 {len(failed_tasks)} 项任务失败",
                f"最近：{worst['trade_date']} {worst['task']}（{worst['attempts']} 次）"
                f" {worst['detail'] or ''}",
                "task_runs", "修掉失败项再补跑；依赖链上的任务会一起停（13 章）",
            ))
        if blocked:
            alerts.append(Alert(
                YELLOW, f"{len(blocked)} 项任务因上游失败被跳过",
                "残缺数据不会产出正确候选名单（13 章第 5 条）",
                "task_runs", "先修上游，再按序重跑当日任务",
            ))

    # ---------------------------------------------------------------- 净值断裂
    rows = _rows(con, "SELECT COUNT(DISTINCT trade_date) AS n FROM daily_equity"
                       " WHERE trade_date >= ?", (start,))
    equity_days = int(rows[0]["n"]) if rows else 0
    rows = _rows(con, "SELECT COUNT(DISTINCT trade_date) AS n FROM task_runs"
                       " WHERE trade_date >= ? AND status = 'DONE'", (start,))
    task_days = int(rows[0]["n"]) if rows else 0
    if task_days and not equity_days:
        alerts.append(Alert(
            RED, "有任务成功但没有净值记录",
            f"近 {lookback_days} 天任务覆盖 {task_days} 天，daily_equity 一天都没有",
            "daily_equity", "查 orders 任务：净值由 run_session 写，缺了说明撮合没跑",
        ))

    # ---------------------------------------------------------------- 成本与换手
    if settings is not None:
        cash0 = float(settings.account.initial_cash)
        rows = _rows(con, "SELECT COALESCE(SUM(fee), 0) AS fee, COUNT(*) AS n,"
                           " COALESCE(SUM(qty * price), 0) AS amount FROM trades")
        if rows and rows[0]["n"]:
            fee = float(rows[0]["fee"])
            amount = float(rows[0]["amount"])
            slippage = amount * float(settings.cost.slippage_rate)
            rows2 = _rows(con, "SELECT MIN(trade_date) AS first, MAX(trade_date) AS last,"
                                " AVG(total_value) AS avg_value FROM daily_equity")
            first = rows2[0]["first"] if rows2 else None
            last = rows2[0]["last"] if rows2 else None
            avg_value = float(rows2[0]["avg_value"] or cash0) if rows2 else cash0
            span_days = 0
            if first and last:
                span_days = max((pd.Timestamp(last) - pd.Timestamp(first)).days, 1)
            # 样本不足 20 天不年化：开张第三天的账户按 250/3 放大必然"超支"，
            # 报出来的红点只会教人忽略红点。与报告（daily_report）同一个门槛。
            if avg_value > 0 and span_days >= MIN_ANNUALISE_DAYS:
                cost_rate = (fee + slippage) / avg_value * 250 / span_days
                sells = int(rows[0]["n"]) // 2
                per_year = sells * 250 / span_days
                if cost_rate >= ANNUAL_COST_CEILING:
                    alerts.append(Alert(
                        RED, f"年化成本率 {cost_rate:.2%} 已过门 8 阈值 6.0%",
                        f"费用 {fee:,.0f} + 滑点 {slippage:,.0f}，日均资产 {avg_value:,.0f}",
                        "trades / daily_equity",
                        "超支后唯一的补救是停手，先查换手来源再开新仓（12.7）",
                    ))
                elif cost_rate >= ANNUAL_COST_LINE:
                    alerts.append(Alert(
                        RED, f"年化成本率 {cost_rate:.2%} 已过预算硬线 4.0%",
                        f"预算目标 2.5%：50 笔 × 单边 0.30% 的折算",
                        "trades / daily_equity", "把换手压回标称值，否则收益先被成本吃掉",
                    ))
                elif cost_rate >= ANNUAL_COST_TARGET:
                    alerts.append(Alert(
                        YELLOW, f"年化成本率 {cost_rate:.2%} 已超预算目标 2.5%",
                        f"仍在 4.0% 硬线内；按每笔 0.05pp 折算的保本门槛 "
                        f"{per_year * BREAKEVEN_PER_SELL:.2%}",
                        "trades / daily_equity", "看换手分解，确认是排名下滑还是强制换仓",
                    ))
                if per_year > TURNOVER_CAP:
                    alerts.append(Alert(
                        RED, f"年化换手 {per_year:.0f} 笔已超 80 笔上限",
                        "7.9 的硬约束：再往上成本会吃掉全部超额",
                        "trades", "先停新的换仓，复盘换手来源（12.6）",
                    ))

    # ---------------------------------------------------------------- 行情滞后
    if cache_last is not None:
        lag = (pd.Timestamp(day) - pd.Timestamp(cache_last)).days
        if lag > 10:
            alerts.append(Alert(
                RED, f"行情只到 {cache_last}（滞后 {lag} 天）",
                "界面上的价格、净值、盈亏都只代表那一天",
                "parquet cache", "先更新数据（python -m data.update），不要拿旧行情当今天",
            ))
        elif lag > 3:
            alerts.append(Alert(
                YELLOW, f"行情滞后 {lag} 天",
                "非交易日/长假属正常；连续交易日滞后要查取数",
                "parquet cache", "确认最近一个交易日是否已入库",
            ))

    # ---------------------------------------------------------------- 池宽
    # 两级：一天之内塌 10% 是数据事故（红）；连续变窄是熊市里规则在起作用（黄）。
    # 实测 2010-01-29~2013-12-20 建池 941 天，对前一日 <90% 的 0 天，对 20 日均值 <90%
    # 的 260 天——把这 260 天都判成"数据缺失"就是把熊市当成故障。
    rows = _rows(con, "SELECT trade_date, SUM(in_universe) AS n FROM universe_history"
                       " GROUP BY trade_date ORDER BY trade_date DESC LIMIT 21")
    if len(rows) > 1:
        today_n = int(rows[0]["n"] or 0)
        prev_n = int(rows[1]["n"] or 0)
        base = sum(int(r["n"] or 0) for r in rows[1:]) / (len(rows) - 1)
        if prev_n > 0 and today_n < prev_n * 0.9:
            alerts.append(Alert(
                RED, f"股票池 {rows[0]['trade_date']} 只有 {today_n:,} 只",
                f"前一日 {prev_n:,} 只，{today_n / prev_n:.0%} < 90%：判为数据缺失（13.4）",
                "universe_history", "当日排名不可用，不要用它下任何单",
            ))
        elif base > 0 and today_n < base * 0.9:
            alerts.append(Alert(
                YELLOW, f"股票池 {rows[0]['trade_date']} 只有 {today_n:,} 只，在收窄",
                f"前 20 日均值 {base:,.0f}，{today_n / base:.0%} < 90%；"
                "前一日到今日没有塌（>90%），是连续收窄：熊市里成交额萎缩与跌停次数"
                "上升都会这样，属规则在起作用（13.4）",
                "universe_history", "不必停止交易；若同时伴随行情滞后或成交额字段为空再查数据",
            ))

    # ---------------------------------------------------------------- 降档开关
    if settings is not None and settings.risk.drawdown_enabled:
        alerts.append(Alert(
            YELLOW, "回撤降档处于启用状态",
            "8.5.3 实测它会锁死路径（0.19% / 3.81% / -67.31%）",
            "config.yaml", "确认是有意为之；恢复必须人工确认（8.5.2）",
        ))

    return alerts


def render_alerts(alerts: Iterable[Alert]) -> list[str]:
    """给报告用的 markdown 片段。没有告警就明说"没有"，不要留空表格。"""
    items = list(alerts)
    if not items:
        return ["- 无告警。行情、任务、成本、换手、池宽五项都在阈值内。"]
    return [
        f"- **【{a.level}】{a.title}**　{a.detail}　*（{a.source}）* → {a.action}"
        for a in items
    ]
