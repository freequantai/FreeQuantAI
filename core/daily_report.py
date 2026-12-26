# Copyright https://aquantai.hongsu.top/

"""每日复盘报告（第五阶段：每日报告 / 12.6 / 12.7 / 12.8 的文字版）。

**为什么要有文件，而不只是界面。** 界面回答"现在怎么样"，报告回答"那天到底发生了
什么"。回撤发生时最需要的东西不是一条曲线，而是那一周的每一笔成交、每一次拒绝、
每一条离场原因——而这些在库里散在七张表中。把它们固化成一份带日期的 markdown，
才能在两三个月后拿"当时看到的"和"后来发生的"对照。

四条口径，写之前先看：

1. **所有数字都从库里读，不重算净值。** 报告与界面必须看到同一个数；一旦报告自己
   再算一遍，两份数字不等时没人知道哪份是对的。
2. **算不出来的东西写"未接入"，不写 0。** 0 会被读成"那天没赚没亏"。
3. **滚动 IC 报的是 D−20 那一行**，因为 20 日远期收益要 20 个交易日后才存在。
   把最新一天的 IC 当成"当天因子表现"是最常见的自欺。
4. **成本率含滑点**（10.3 把滑点打进了成交价，`trades.fee` 里没有它）。
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Sequence

import pandas as pd

from core.alerts import (ANNUAL_COST_CEILING, ANNUAL_COST_LINE, ANNUAL_COST_TARGET,
                         BREAKEVEN_PER_SELL, TURNOVER_CAP, TURNOVER_TARGET,
                         collect_alerts, render_alerts)

__all__ = ["write_daily_report", "render_daily_report", "fifo_lots", "cost_block", "exit_mix"]

# 一年按 250 个交易日折算（7.9 的所有口径都用这个分母）。
DAYS_PER_YEAR = 250
# 样本不足 20 个自然日就不年化：250/3 的放大能把任何账户做成"超支"。
MIN_ANNUALISE_DAYS = 20


# ---------------------------------------------------------------- 小工具
def _q(con, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in con.execute(sql, tuple(params)).fetchall()]
    except Exception:  # noqa: BLE001 - 旧库缺列不该让报告整篇失败
        return []


def _s(con, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
    rows = _q(con, sql, params)
    if not rows:
        return default
    value = list(rows[0].values())[0]
    return default if value is None else value


def _money(value: Any) -> str:
    return "—" if value is None else f"{float(value):,.2f}"


def _pct(value: Any, digits: int = 2) -> str:
    return "—" if value is None else f"{float(value):+.{digits}%}"


def fifo_lots(con) -> list[dict[str, Any]]:
    """把成交流水按 FIFO 配对成"来回"，给离场分解用。

    `trades.id` 是随机串，顺序必须靠 `traded_at, rowid`——按 id 排会得到一份看起来
    有顺序、其实随机的流水。卖单可能只覆盖一部分买入，所以用队列按股数切片。
    """
    rows = _q(
        con,
        "SELECT t.code, t.side, t.qty, t.price, t.fee, t.traded_at,"
        " COALESCE(o.reason, '') AS reason"
        " FROM trades t LEFT JOIN orders o ON o.id = t.order_id"
        " ORDER BY t.traded_at, t.rowid",
    )
    books: dict[str, deque] = defaultdict(deque)
    out: list[dict[str, Any]] = []
    for row in rows:
        code = str(row["code"])
        qty = int(row["qty"])
        price = float(row["price"])
        fee = float(row["fee"] or 0.0)
        if str(row["side"]) == "BUY":
            # [剩余股数, 价格, 未摊费用, 买入日]：买入日要留着，12.6 的"持有天数"靠它。
            books[code].append([qty, price, fee, str(row["traded_at"])[:10]])
            continue
        remaining = qty
        cost = 0.0
        used = 0
        buy_date = ""
        while remaining > 0 and books[code]:
            lot = books[code][0]
            take = min(remaining, int(lot[0]))
            if not buy_date:
                buy_date = str(lot[3])                      # 按 FIFO，取最早那一批的买入日
            share_fee = lot[2] * (take / lot[0]) if lot[0] else 0.0
            cost += take * lot[1] + share_fee
            used += take
            lot[0] -= take
            lot[2] -= share_fee
            remaining -= take
            if lot[0] <= 0:
                books[code].popleft()
        if used <= 0:
            continue                                     # 找不到对应买入（旧库/手改过），不猜
        sell_fee = fee * (used / qty) if qty else 0.0
        proceeds = used * price - sell_fee
        out.append({
            "code": code, "buy": buy_date, "date": str(row["traded_at"])[:10],
            "qty": used, "cost": cost, "proceeds": proceeds,
            "pnl": proceeds - cost,
            "return": (proceeds - cost) / cost if cost > 0 else None,
            "reason": str(row["reason"]),
        })
    return out


def _exit_mix(con) -> list[dict[str, Any]]:
    lots = fifo_lots(con)
    if not lots:
        return []
    groups: dict[str, list[dict]] = defaultdict(list)
    for lot in lots:
        groups[lot["reason"] or "（未记录原因）"].append(lot)
    total = len(lots)
    out = []
    for reason, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        returns = [i["return"] for i in items if i["return"] is not None]
        wins = [r for r in returns if r > 0]
        out.append({
            "reason": reason,
            "count": len(items),
            "share": len(items) / total,
            "pnl": sum(i["pnl"] for i in items),
            "mean": sum(returns) / len(returns) if returns else None,
            "win": len(wins) / len(returns) if returns else None,
        })
    return out


def exit_mix(con) -> list[dict[str, Any]]:
    """12.6 的离场分解。与报告里那张表同一份实现，否则界面和报告会各说各话。"""
    return _exit_mix(con)


def _factor_health(con, portal, day: date, *, horizon: int = 20,
                   window: int = 20) -> dict[str, Any]:
    """滚动 IC（score 对 20 日远期收益的截面 Spearman）与持仓排名质量。"""
    if portal is None:
        return {"ready": False, "why": "没有数据门户，价格与基准都算不了"}
    rows = _q(con, "SELECT DISTINCT trade_date FROM daily_universe"
                   " WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
              (str(day), window + horizon + 5))
    dates = sorted(str(r["trade_date"]) for r in rows)
    if len(dates) < horizon + 5:
        return {"ready": False, "why": f"daily_universe 只有 {len(dates)} 天，不够算 20 日远期收益"}

    start = pd.Timestamp(dates[0]) - pd.Timedelta(days=10)
    bars = portal.bars(start=start.date(), end=day, as_of=day,
                       fields=["close_raw"] if "close_raw" in portal.columns("prices") else ["close"])
    price_col = "close_raw" if "close_raw" in bars.columns else "close"
    wide = bars.pivot_table(index="date", columns="code", values=price_col, aggfunc="last")
    forward = wide.shift(-horizon) / wide - 1.0

    # 只取**用得上的那一段**，不取 `daily_universe` 的全部历史。原先写的是
    # `trade_date <= day`：1600 多个交易日、730 万行一次性拉进内存再转 DataFrame，
    # 一份日报要跑 85 秒（`cProfile` 里 84 秒都在这里）。循环里每个 `stamp` 都要在
    # `forward.index` 里才用得上，而 `forward` 只覆盖 `wide` 的那段行情——更早的行取
    # 回来也是立刻 `continue`。下界因此取 `wide.index.min()` 而**不是** `dates[0]`：
    # 行情为了算远期收益多垫了 10 个自然日，那段垫子里也有截面参与计算，截到
    # `dates[0]` 会把 30 个截面变成 25 个，均值从 +0.060 跳到 +0.010——那是改了数，
    # 不是优化。日报现在挂在 19:30 那条链上（`tools/paper_step.py`），这份开销不能进窗口。
    panel = pd.DataFrame(_q(
        con,
        "SELECT trade_date, code, score FROM daily_universe"
        " WHERE trade_date BETWEEN ? AND ? AND rank IS NOT NULL",
        (str(pd.Timestamp(wide.index.min()).date()), str(day)),
    ))
    if panel.empty:
        return {"ready": False, "why": "daily_universe 没有可用行"}
    panel["trade_date"] = pd.to_datetime(panel["trade_date"])

    ics: list[tuple[str, float]] = []
    for stamp in panel["trade_date"].unique():
        if stamp not in forward.index:
            continue
        fwd = forward.loc[stamp]
        cross = panel[panel["trade_date"] == stamp].set_index("code")["score"]
        joined = pd.DataFrame({"score": cross, "fwd": fwd.reindex(cross.index)}).dropna()
        if len(joined) < 50:                       # 截面太薄，相关系数没有意义
            continue
        # Spearman = 先各自排名再算皮尔逊。pandas 的 `method="spearman"` 要 scipy，
        # 而 scipy 不是本项目的依赖——报告不该因为一个只用来排名的库而整篇失败。
        ic = joined["score"].rank().corr(joined["fwd"].rank())
        if ic is not None and not math.isnan(ic):
            ics.append((str(stamp.date()), float(ic)))
    if not ics:
        return {"ready": False, "why": "没有一天的截面同时有 score 与 20 日远期收益"}
    ics.sort()
    values = [v for _, v in ics]
    mean_ic = sum(values) / len(values)
    std = float(pd.Series(values).std(ddof=1)) if len(values) > 1 else 0.0
    return {
        "ready": True,
        "rows": len(values),
        "last_date": ics[-1][0],
        "mean": mean_ic,
        "ir": (mean_ic / std) if std else None,
        "positive": sum(1 for v in values if v > 0) / len(values),
    }


def _holding_quality(con, day: date) -> dict[str, Any]:
    rows = _q(con,
              "SELECT p.code, p.qty, p.avg_cost, p.last_price, p.market_value, p.buy_date,"
              " (SELECT rank FROM daily_universe u WHERE u.trade_date = ? AND u.code = p.code)"
              " AS rank FROM positions p WHERE p.qty > 0 ORDER BY p.code",
              (str(day),))
    if not rows:
        return {"ready": False, "rows": [], "median": None}
    ranks = [int(r["rank"]) for r in rows if r["rank"] is not None]
    return {
        "ready": True,
        "rows": rows,
        "median": (sorted(ranks)[len(ranks) // 2] if ranks else None),
    }


def _volatility(con, window: int = 20) -> float | None:
    rows = _q(con, "SELECT trade_date, total_value FROM daily_equity"
                   " ORDER BY trade_date DESC LIMIT ?", (window + 1,))
    if len(rows) < 3:
        return None
    values = [float(r["total_value"]) for r in reversed(rows)]
    returns = pd.Series(values).pct_change().dropna()
    if returns.empty:
        return None
    return float(returns.std(ddof=1) * math.sqrt(DAYS_PER_YEAR))


def _excess(con, portal, day: date) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    rows = _q(con, "SELECT trade_date, total_value FROM daily_equity ORDER BY trade_date DESC")
    if not rows or portal is None:
        return out
    latest = float(rows[0]["total_value"])
    for window in (20, 60, 120):
        if len(rows) <= window:
            out[f"excess{window}"] = None
            continue
        base = float(rows[window]["total_value"])
        try:
            bench = portal.benchmark(start=rows[window]["trade_date"], end=str(day), as_of=day)
        except Exception:  # noqa: BLE001
            out[f"excess{window}"] = None
            continue
        if len(bench) < 2 or float(bench.iloc[0]) == 0:
            out[f"excess{window}"] = None
            continue
        out[f"excess{window}"] = (latest / base - 1) - (float(bench.iloc[-1]) / float(bench.iloc[0]) - 1)
    return out


def _cost_block(con, settings) -> dict[str, Any]:
    # 卖出笔数与总笔数分开数。原先用 `笔数 // 2` 代卖出笔数，等于假设买卖永远相等；
    # 2026 年整年 40 买 35 卖（年末还有没卖掉的），它给出 37 笔——凭空多了两笔换手。
    row = _q(con, "SELECT COUNT(*) AS n,"
                  " COALESCE(SUM(CASE WHEN side = 'SELL' THEN 1 ELSE 0 END), 0) AS sells,"
                  " COALESCE(SUM(fee), 0) AS fee,"
                  " COALESCE(SUM(qty * price), 0) AS amount FROM trades")
    if not row or not row[0]["n"]:
        return {"ready": False}
    trades = int(row[0]["n"])
    sells = int(row[0]["sells"])
    fee = float(row[0]["fee"])
    amount = float(row[0]["amount"])
    slippage = amount * float(settings.cost.slippage_rate)
    nav = _q(con, "SELECT COUNT(*) AS days,"
                  " MIN(trade_date) AS first, MAX(trade_date) AS last,"
                  " AVG(total_value) AS avg_value FROM daily_equity")
    first, last, avg = ((nav[0]["first"], nav[0]["last"], nav[0]["avg_value"])
                        if nav else (None, None, None))
    if not first or not last or not avg:
        return {"ready": False}
    # **年化必须用交易日**：`DAYS_PER_YEAR` 是交易日常数（250），除自然日就是两个单位
    # 混着用。2026-01-05 到 2026-11-13 有 208 个交易日、312 个自然日，两个分母差 1.5 倍：
    # 用自然日算出来的 1.56% 是假数，真值是 2.33% —— 三分之一的成本凭空消失，
    # 而 2.5% 是目标线，这个差错足以把"达标"读成"很宽裕"。
    days = int(nav[0]["days"])
    # 不满 20 个交易日不年化。开张第三天的账户按 250/3 放大，会算出 9% 的成本率，
    # 然后一周之内所有人就学会忽略这个数。
    annualised = days >= MIN_ANNUALISE_DAYS
    per_year = sells * DAYS_PER_YEAR / days if annualised else None
    return {
        "ready": True,
        "annualised": annualised,
        "trades": trades, "sells": sells, "fee": fee, "slippage": slippage,
        "amount": amount, "avg_value": float(avg), "days": days,
        "cost_rate": ((fee + slippage) / float(avg) * DAYS_PER_YEAR / days
                      if annualised else None),
        "per_year": per_year,
        "breakeven": per_year * BREAKEVEN_PER_SELL if per_year is not None else None,
        # 单笔往返成本占**成交额**的比例，与 7.9 的 0.30% 同口径；除资产是另一回事。
        "per_trade": (fee + slippage) / amount if amount else None,
    }


def cost_block(con, settings) -> dict[str, Any]:
    """12.7 看板用的公开入口。**同一份实现**给报告和界面，否则两处口径迟早会漂。"""
    return _cost_block(con, settings)


# ---------------------------------------------------------------- 正文
def render_daily_report(settings, con, day, *, portal=None,
                        generated_at: str | None = None) -> str:
    """渲染一份 markdown。所有小节都必须在数据缺失时给出可读的"没有"，而不是抛错。"""
    day = pd.Timestamp(day).date()
    lines: list[str] = []
    add = lines.append

    account = _q(con, "SELECT initial_cash, cash, frozen_cash, updated_at FROM account"
                      " ORDER BY id LIMIT 1")
    equity = _q(con, "SELECT trade_date, cash, market_value, total_value, pnl,"
                     " cumulative_return FROM daily_equity WHERE trade_date = ?"
                     " ORDER BY account_id LIMIT 1", (str(day),))
    first_nav = _s(con, "SELECT total_value FROM daily_equity ORDER BY trade_date LIMIT 1")
    # 上一交易日的净值。`daily_equity.pnl` 是**累计**盈亏（`总资产 - 初始本金`），
    # 不是当日盈亏——原来那一行把 `pnl` 印了两遍，于是"当日盈亏"永远是累计数：
    # 2026-12-04 那篇写着当日 +18,494.74，而接口算出来的当日是 −3,598.00。
    prev_nav = _s(con, "SELECT total_value FROM daily_equity WHERE trade_date < ?"
                       " ORDER BY trade_date DESC LIMIT 1", (str(day),))
    tasks = _q(con, "SELECT task, status, attempts, detail FROM task_runs"
                    " WHERE trade_date = ? ORDER BY task", (str(day),))
    stats = {str(t["task"]): t for t in tasks}

    add(f"# AQuantAI 2.0 每日复盘 · {day}")
    add("")
    add(f"> 生成于 {generated_at or pd.Timestamp.now():%Y-%m-%d %H:%M:%S}　"
        f"配置 v{settings.version}　AI {'启用' if settings.ai.enabled else '关闭'}")
    if not account:
        add("")
        add("**账户尚未建立**：这一天没有任何运行记录。下面的账户与持仓小节为空是正常的，"
            "不是缺数据。")
    add("")

    # ---------------------------------------------------------------- 一、账户
    add("## 一、账户与净值")
    add("")
    if equity:
        row = equity[0]
        change = (None if prev_nav is None
                  else float(row["total_value"]) - float(prev_nav))
        change_text = "—" if change is None else (
            _money(change) + (f"（{change / float(prev_nav):+.2%}）" if float(prev_nav) else ""))
        add("| 总资产 | 可用现金 | 持仓市值 | 当日盈亏 | 累计盈亏 | 累计收益率 |")
        add("|---|---:|---:|---:|---:|---:|")
        add(f"| {_money(row['total_value'])} | {_money(row['cash'])} | "
            f"{_money(row['market_value'])} | {change_text} | "
            f"{_money(row['pnl'])} | {_pct(row['cumulative_return'])} |")
        if portal is not None and first_nav:
            try:
                bench = portal.benchmark(start=str(_s(con, 'SELECT MIN(trade_date) FROM daily_equity')),
                                         end=str(day), as_of=day)
                if len(bench) >= 2 and float(bench.iloc[0]):
                    bench_return = float(bench.iloc[-1]) / float(bench.iloc[0]) - 1
                    add("")
                    add(f"- 同期基准 {settings.benchmark.names.get(settings.benchmark.code, '基准')}"
                        f"（{settings.benchmark.code}）：{_pct(bench_return)}　"
                        f"超额 **{(float(row['cumulative_return']) - bench_return) * 100:+.2f}pp**")
            except Exception:  # noqa: BLE001
                add("")
                add("- 基准同期收益：未取到（指数缺这一天）")
    else:
        add("尚无 `daily_equity` 记录——这一天没有收盘净值，下面的持仓与盈亏都不可用。")
    add("")

    # ---------------------------------------------------------------- 二、成交
    add("## 二、当日成交")
    add("")
    trades = _q(con, "SELECT t.code, t.side, t.qty, t.price, t.fee, t.traded_at,"
                     " COALESCE(o.reason, '') AS reason FROM trades t"
                     " LEFT JOIN orders o ON o.id = t.order_id"
                     " WHERE substr(t.traded_at, 1, 10) = ?"
                     " ORDER BY t.traded_at, t.code", (str(day),))
    if trades:
        add("| 代码 | 方向 | 数量 | 价格 | 金额 | 费用 | 原因 |")
        add("|---|---|---:|---:|---:|---:|---|")
        for t in trades:
            add(f"| {t['code']} | {'买入' if t['side'] == 'BUY' else '卖出'} | "
                f"{int(t['qty']):,} | {float(t['price']):,.2f} | "
                f"{float(t['qty']) * float(t['price']):,.2f} | {float(t['fee']):,.2f} | "
                f"{t['reason'] or '—'} |")
        add("")
        add(f"合计 {len(trades)} 笔，费用 {sum(float(t['fee']) for t in trades):,.2f} 元。")
    else:
        add("这一天没有成交（空仓、非调仓日、或挂单未触发）。")
    add("")

    # ---------------------------------------------------------------- 三、持仓
    add("## 三、持仓与排名诊断")
    add("")
    quality = _holding_quality(con, day)
    if quality["ready"]:
        add("| 代码 | 数量 | 成本 | 现价 | 市值 | 权重 | 当日排名 | 买入日 |")
        add("|---|---:|---:|---:|---:|---:|---:|---|")
        total = float(equity[0]["total_value"]) if equity else 0.0
        for p in quality["rows"]:
            weight = (float(p["market_value"] or 0) / total) if total else None
            add(f"| {p['code']} | {int(p['qty']):,} | {float(p['avg_cost']):,.2f} | "
                f"{_money(p['last_price'])} | {_money(p['market_value'])} | "
                f"{'—' if weight is None else f'{weight:.1%}'} | "
                f"{'—' if p['rank'] is None else int(p['rank'])} | {p['buy_date']} |")
        add("")
        median = quality["median"]
        add(f"持仓排名中位数：**{'—' if median is None else median}**　"
            "（12.8 的平均排名质量：从 20 名滑到 90 名说明买进来的股票在变差）")
    else:
        add("当前空仓（或账户尚未建立）。空仓期间的选股变化见第四节的候选名单。")
    add("")

    # ---------------------------------------------------------------- 四、候选
    add("## 四、候选名单（Top 40 / 替补 41～60）")
    add("")
    top = _q(con, "SELECT code, score, rank FROM daily_universe"
                  " WHERE trade_date = ? AND rank IS NOT NULL AND rank <= ?"
                  " ORDER BY rank LIMIT 12", (str(day), settings.strategy.buy_rank))
    if top:
        add("| 排名 | 代码 | 综合得分 |")
        add("|---:|---|---:|")
        for r in top:
            add(f"| {int(r['rank'])} | {r['code']} | {float(r['score']):.4f} |")
        ranked = _s(con, "SELECT COUNT(*) FROM daily_universe"
                         " WHERE trade_date = ? AND rank IS NOT NULL", (str(day),), 0)
        candidates = _s(con, "SELECT COUNT(*) FROM daily_universe"
                             " WHERE trade_date = ? AND in_candidates = 1", (str(day),), 0)
        add("")
        add(f"当日有名次 {int(ranked):,} 只，候选 {int(candidates)} 只。"
            f"前 {settings.strategy.buy_rank} 名买不到时顺延到第 "
            f"{settings.strategy.sub_rank} 名（7.6.2）。")
    else:
        add("这一天没有候选名单（`daily_universe` 无行）。")
    add("")

    # ---------------------------------------------------------------- 五、离场分解
    add("## 五、离场分解（累计，含除权一类）")
    add("")
    mix = _exit_mix(con)
    if mix:
        add("| 离场原因 | 笔数 | 占比 | 平均收益 | 胜率 | 贡献盈亏 |")
        add("|---|---:|---:|---:|---:|---:|")
        for row in mix:
            win_text = "—" if row["win"] is None else f"{row['win']:.1%}"
            add(f"| {row['reason']} | {row['count']:,} | {row['share']:.1%} | "
                f"{_pct(row['mean'])} | {win_text} | {row['pnl']:+,.0f} 元 |")
        add("")
        add("除权日强制卖出（9.3）必须是独立一类。它与「排名跌出缓冲区」混在一起时，"
            "换手分解会把数据口径记成策略行为，那正是 12.6 要避免的。")
    else:
        add("还没有完整的买卖来回（FIFO 配对需要至少一笔卖出）。")
    add("")

    # ---------------------------------------------------------------- 六、成本与换手
    add("## 六、成本与换手（12.7）")
    add("")
    cost = _cost_block(con, settings)
    if cost["ready"]:
        rate = "—" if cost["cost_rate"] is None else f"**{cost['cost_rate']:.2%}**"
        breakeven = "—" if cost["breakeven"] is None else f"**{cost['breakeven']:.2%}**"
        per_year = "—" if cost["per_year"] is None else f"{cost['per_year']:.0f}"
        per_trade = "—" if cost["per_trade"] is None else f"{cost['per_trade']:.3%}"
        add("| 指标 | 实测 | 对照 |")
        add("|---|---:|---:|")
        add(f"| 年化成本率（含滑点） | {rate} | "
            f"目标 {ANNUAL_COST_TARGET:.1%}，硬线 {ANNUAL_COST_LINE:.1%}，"
            f"门 8 阈值 {ANNUAL_COST_CEILING:.1%} |")
        add(f"| 保本门槛（按实测笔数） | {breakeven} | "
            f"每笔卖单折 {BREAKEVEN_PER_SELL:.2%} |")
        add(f"| 年化笔数（卖单） | {per_year} | "
            f"标称 {TURNOVER_TARGET}，上限 {TURNOVER_CAP} |")
        add(f"| 单笔往返成本占成交额 | {per_trade} | "
            f"单笔往返预算 {float(settings.cost.round_trip_budget):.2%} |")
        add(f"| 累计费用 / 滑点 | {cost['fee']:,.0f} / {cost['slippage']:,.0f} 元 | "
            f"成交额 {cost['amount']:,.0f} 元 |")
        add("")
        if not cost["annualised"]:
            add(f"样本只有 {cost['days']} 个交易日（不足 {MIN_ANNUALISE_DAYS} 天），"
                "年化三项一律不填：按 250 天放大出来的成本率只说明账户还很年轻。")
        else:
            progress = min(cost["cost_rate"] / ANNUAL_COST_CEILING, 1.0)
            add(f"年度成本预算进度：{'█' * int(progress * 20):<20} {progress:.0%}"
                f"（满格即 {ANNUAL_COST_CEILING:.1%} 门 8 阈值）")
            if cost["cost_rate"] > ANNUAL_COST_CEILING:
                add("")
                add("**超支**：超支后唯一的补救是停手（12.7）。先查换手来源，不要再开新仓。")
    else:
        add("还没有成交，成本不可算。")
    add("")

    # ---------------------------------------------------------------- 七、因子健康度
    add("## 七、因子健康度（12.8）")
    add("")
    health = _factor_health(con, portal, day)
    if health.get("ready"):
        ir = health["ir"]
        add(f"- 滚动 IC（{health['rows']} 个截面，截至 {health['last_date']}，"
            f"20 日远期收益）：均值 **{health['mean']:+.3f}**，"
            f"IC_IR {'—' if ir is None else f'{ir:+.2f}'}，"
            f"正 IC 占比 {health['positive']:.0%}")
        add(f"- 注意口径：IC 只能算到 **D-20**。当天买进的股票还没有 20 日后的收益，"
            f"把最新一天当作「当日因子表现」就是自欺。")
    else:
        add(f"- 滚动 IC：未算出（{health.get('why', '数据不足')}）")
    vol = _volatility(con)
    add(f"- 组合 20 日实现波动率：{'—' if vol is None else f'{vol:.1%}'}"
        f"（8.3.5 的告警线 {settings.risk.vol_warn:.0%}、强制降档 "
        f"{settings.risk.vol_force_cut:.0%}）")
    excess = _excess(con, portal, day)
    if excess:
        parts = []
        for w in (20, 60, 120):
            value = excess.get(f"excess{w}")
            parts.append(f"{w} 日 —" if value is None else f"{w} 日 {value:+.2%}")
        add(f"- 相对 {settings.benchmark.names.get(settings.benchmark.code, '基准')}"
            f" 的滚动超额：{'，'.join(parts)}")
    else:
        add("- 滚动超额：未取到（净值或基准不足）")
    add("")

    # ---------------------------------------------------------------- 八、空仓归因
    add("## 八、空仓归因（20.3.1）")
    add("")
    attempts = _q(con, "SELECT rejected_by, COUNT(*) AS n FROM order_attempts"
                       " WHERE substr(attempted_at, 1, 10) = ?"
                       " GROUP BY rejected_by ORDER BY n DESC", (str(day),))
    if attempts:
        add("| 原因 | 次数 |")
        add("|---|---:|")
        for row in attempts:
            add(f"| {row['rejected_by']} | {int(row['n'])} |")
        add("")
        add("这些是「符合门槛但买不到」的信号。累计看才知道该不该放宽某个约束——"
            "放宽是高危动作，必须有数据支撑（20.3）。")
    else:
        add("这一天没有被拒绝的下单尝试。")
    add("")

    # ---------------------------------------------------------------- 九、任务
    add("## 九、任务执行（第十三章）")
    add("")
    if tasks:
        add("| 任务 | 状态 | 尝试 | 说明 |")
        add("|---|---|---:|---|")
        names = {"system": "系统检查", "calendar": "交易日历", "close_data": "收盘行情",
                 "screen": "选股与排名", "candidates": "候选名单", "regime": "环境档位",
                 "orders": "撮合与下单", "ai_shadow": "AI 影子", "account": "账户报告",
                 "daily_report": "每日复盘", "backup": "数据库备份"}
        for row in tasks:
            detail = (row["detail"] or "").replace("|", "/")
            if len(detail) > 120:
                detail = detail[:120] + "…"
            add(f"| {names.get(str(row['task']), row['task'])} | {row['status']} | "
                f"{int(row['attempts'])} | {detail} |")
        add("")
        done = sum(1 for r in tasks if r["status"] == "DONE")
        running = sum(1 for r in tasks if r["status"] == "RUNNING")
        add(f"共 {len(tasks)} 项：成功 {done}，失败 "
            f"{sum(1 for r in tasks if r['status'] == 'FAILED')}，"
            f"跳过 {sum(1 for r in tasks if r['status'] == 'SKIPPED')}，"
            f"阻塞 {sum(1 for r in tasks if r['status'] == 'BLOCKED')}"
            + (f"，运行中 {running}。" if running else "。"))
        if running:
            add("")
            add("> 「RUNNING」是生成这份报告时还没收尾的任务——`daily_report` 自己就在其中。"
                "下一天运行时会看到它的终态，这不是没跑完。")
    else:
        add("这一天没有任务记录。")
    add("")

    # ---------------------------------------------------------------- 十、告警
    add("## 十、风险告警")
    add("")
    cache_last = None
    if portal is not None:
        try:
            from data.update import last_cached
            cache_last = last_cached(portal.store)
        except Exception:  # noqa: BLE001
            cache_last = None
    lines.extend(render_alerts(collect_alerts(con, day, settings=settings, cache_last=cache_last)))
    add("")

    add("---")
    add("")
    add("口径见 12.6 / 12.7 / 12.8 与 16.9。报告只读数据库与缓存，不重算净值、不改账户；"
        "需要下单的地方在 `main.py` 一侧（2.3 的两进程模型）。")
    return "\n".join(lines)


def write_daily_report(settings, con, day, *, portal=None,
                       generated_at: str | None = None) -> Path:
    """写到 `reports/daily/YYYY-MM-DD.md`。目录自动创建。"""
    day_ts = pd.Timestamp(day).date()
    folder = Path(settings.paths.reports) / "daily"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day_ts}.md"
    path.write_text(render_daily_report(settings, con, day_ts, portal=portal,
                                        generated_at=generated_at), encoding="utf-8")
    return path
