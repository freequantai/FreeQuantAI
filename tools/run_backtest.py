# Copyright https://aquantai.hongsu.top/

"""把一段历史逐日重放进一个干净账户，并打印逐年指标。

这个脚本**不实现任何策略**：它只是把 `trading_engine.run_session()` 按交易日
循环调用一遍，换成 `Clock.backtest(calendar)` 的日历、换成一个演练库。2.2 要求
回测与实盘共用同一条链路，这里就是那句话的可执行版本——回测能跑出什么，取决于
引擎，不取决于这个脚本。脚本里唯一"聪明"的地方是**算出从哪一天开始跑**。

**要跳过的两段，都不许悄悄跳过：**

1. **数据预热。** 8.3.3 的相关性要 60 日收益率，而收益率的窗口是"往前 120 个
   自然日"。行情第一天起的 60 个交易日里，全市场都攒不出 60 个观测，于是第 8 步
   对**每一只票**都返回"按高相关处理"——2010-01~04 就这样拒了 2,425 次，账户
   100% 现金空转了一个季度。这不是策略不买，是数据还没到能算的日子。
2. **候选名单。** `daily_universe` 是从 2010-01-29 才有的；在那之前
   `repo.daily_universe()` 是空的，没有名次就无从下第一张单。

所以起点由 `resolve_start()` 算出来：从用户给的 `--start` 往后扫，取第一个
"窗口里有 corr_window + 1 根 bar 且候选名单非空"的交易日，并把跳过了多少天、
最后一条不满足的原因打出来。**回测起点因此可能晚于 `--start`，这是要写进报告的
已知事实，不是可以忽略的实现细节。**

用法：
    python tools/account_report.py --db data_store/aquant.db --prepare data_store/backtest.db --force
    python tools/run_backtest.py --config bt.yaml --start 2010-01-01 --end 2025-12-31

    # 一条命令建库 + 重放（--prepare-from 会先复制再清空账户侧七张表）
    python tools/run_backtest.py --config bt.yaml --prepare-from data_store/aquant.db \
        --start 2010-01-01 --end 2025-12-31

**每跑一次都要用 `--prepare-from` 或 `--prepare` 重新建库。** 引擎从库里读账户，
库里留着上次的持仓和净值，第二次跑出来的是"接着上次继续"，不是"重放"。
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

# 启动横幅：**必须在 import pandas 之前打出来并 flush。**
# 用错解释器（全局 3.12 没有 pandas）会死在下下一行，而输出被 `*> logs\x.log`
# 重定向时 stdout 是块缓冲的，死掉的进程在日志里一个字都不留，看上去跟"正在建
# 池子"一模一样。横幅里的 `exe=` 一眼就能看出走的是不是 .venv（20.7.1 第 5 条）。
print(f"[start] {time.strftime('%Y-%m-%d %H:%M:%S')} "
      f"pid={os.getpid()} exe={sys.executable}", flush=True)

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from account_report import _rows, prepare                     # noqa: E402
from core.clock import Clock                                  # noqa: E402
from core.data_portal import DataPortal                       # noqa: E402
from core.settings import Settings, load_settings             # noqa: E402
from data.cache import ParquetStore                           # noqa: E402
from database.db import Database                              # noqa: E402
from database.repository import Repository                    # noqa: E402
from trading import engine as trading_engine                  # noqa: E402

# 7.9：目标换手 50 笔/年对应年化成本 2.5%，上限换手 80 笔对应 4.0%——每笔折 0.05pp。
# "保本门槛"按**当年实测笔数**折算，而不是永远印 2.5%：一年只做 20 笔的年份门槛
# 就是 1.0%，拿 2.5% 去比会把它的成绩说低，拿 4.0% 去比会把好年份说成烂年份。
BREAKEVEN_PER_TRADE = 0.0005
# 一年按 250 个交易日折算年化。部分年份（首年、末年）必须折算，否则成本率与基准
# 都不可比——3 个月的成本率乘 4 就是那一年的水平。
DAYS_PER_YEAR = 250


def _hms(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# ====================================================================== 起点
def _warm_up_ready(portal: DataPortal, repo: Repository, day: date,
                   settings: Settings) -> tuple[bool, str]:
    """这一天能不能开始跑：窗口里的 bar 够不够算相关性、候选名单有没有东西。"""
    window = int(settings.risk.corr_window)
    lookback = day - timedelta(days=int(trading_engine.LOOKBACK_CALENDAR_DAYS))
    bars = portal.trading_days(lookback, day, as_of=day)
    if len(bars) < window + 1:
        return False, f"窗口只有 {len(bars)} 根 bar，要 {window + 1}"
    if not repo.daily_universe(day):
        return False, "候选名单为空（daily_universe 还没覆盖到这一天）"
    return True, ""


def resolve_start(portal: DataPortal, repo: Repository, want: date, end: date,
                  settings: Settings) -> date:
    days = portal.trading_days(want, end, as_of=end)
    if not days:
        raise SystemExit(f"{want} ~ {end} 之间没有交易日")
    last_why = ""
    for index, day in enumerate(days):
        ok, why = _warm_up_ready(portal, repo, day, settings)
        if ok:
            if index:
                print(f"起点顺延 {index} 个交易日：{want} → {day}")
                print(f"  最后一条不满足的原因（{days[index - 1]}）：{last_why}")
                print(f"  {want} 起的前 {index} 个交易日不跑，"
                      f"所以净值曲线从 {day} 开始，收益也从这一天算起")
            return day
        last_why = why
    raise SystemExit(f"{want} ~ {end} 整个区间都不满足预热条件（最后一条：{last_why}）")


# ====================================================================== 重放
def replay(portal: DataPortal, repo: Repository, calendar: Sequence[date],
           days: Sequence[date], settings: Settings, *, every: int = 40) -> None:
    repo.ensure_account(settings.account.initial_cash, days[0])
    total = len(days)
    width = len(str(total))
    started = time.monotonic()
    for index, day in enumerate(days, 1):
        # 7.2.7 的 ST 禁买在这里**显式关闭**。简称表（`universe.name`）是每日同步
        # 覆盖的当前快照，拿它去筛历史等于把"今天谁被 ST 了"塞回那一天：当年还没
        # 被 ST 的票会被凭空剔掉，2026 年以前已经跑出来的旧账会被改掉。规则只管
        # 从 2026-12-06 起的实盘/纸面盘（`core.scheduler`、`main.py` 走的默认值）。
        trading_engine.run_session(portal, repo, day, settings, calendar=calendar,
                                   forbid_st=False)
        if index % every == 0 or index == total:
            spent = time.monotonic() - started
            per_day = spent / index
            print(f"  [{day}] {index:>{width}}/{total}  {per_day:5.2f} s/日  "
                  f"已用 {_hms(spent)}  预计还需 {_hms(per_day * (total - index))}",
                  flush=True)


# ====================================================================== 随机对照
class ShuffledRanks(Repository):
    """把每天的 `rank` 在一模一样的那批股票之间随机重排（16.4 的"随机入场"）。

    对照组要回答的是"随便挑 6 只，能不能也赚这么多"，所以**只动名次**：池子、
    因子原始值、风控链、撮合、成本、换手预算全部保持原样。换掉池子或放宽风控
    就不是对照组了，那是另一个策略，赢了也不能说明原来那个好。

    种子按 `(seed, 交易日)` 派生：同一天在两次运行里得到同一个排列，不同天互不
    相关。用全局 `random` 会在并发或改动调用顺序时漂移，"对照组"一变就不可比。

    **行序必须跟着名次一起换（2026-11-14 修）。** 这里原先只替换 `rank` 的值、
    不动列表顺序，而 `Repository.daily_universe()` 的 SQL 是 `ORDER BY rank`，
    `trading/engine.py::_plan_buys` 又是"按返回顺序依次买满空位"。两者一撞，
    对照组实际买的是"随机抽 40 只里真实名次最好的 6 只"——不是随机。
    实测（`logs/_seed_rank_check.py`）：旧 7 个种子 827/826 笔买单落在真实前 40
    名的比例是 20.8% / 22.4%，均匀洗牌应为 2.3%；真实名次中位数 114/112，均匀
    洗牌应为 864。代价是把随机组整体抬高了约 5pp/年（`logs/_shuffle_check.py`
    按真洗牌重跑 5 个种子，均值 +1.33%/年，对照旧 7 个种子的 +6.6%/年），
    16.4 的"跑赢 5/7"因此是在一个偏宽的对照组上得出的。
    """

    def __init__(self, db, seed: int) -> None:
        super().__init__(db)
        self._seed = seed
        self._day: str | None = None
        self._rows: list[dict] | None = None

    def daily_universe(self, day):
        # 只留当天那一份。原先按日期累加缓存，看着像"加速"，实际是漏内存：
        # 3,826 个交易日 × 约 4,000 只 × 22 列，跑满十六年会攒到几十 GB。
        # 引擎每天只读一次，跨日缓存一点用处都没有。
        key = str(day)
        if key == self._day:
            return self._rows
        rows = [dict(row) for row in super().daily_universe(day)]
        # 没有名次的票（停牌、跌破 2 元）在排序里本来就不存在，不能拿 None 去换。
        ranked = [row for row in rows if row.get("rank") is not None]
        values = [row["rank"] for row in ranked]
        random.Random(f"{self._seed}:{key}").shuffle(values)
        for row, value in zip(ranked, values):
            row["rank"] = value
        # 按**洗过之后**的名次重排，把"返回顺序 = 名次顺序"这条隐含约定补回来。
        # 只洗值不洗序，等于让真实名次仍当暗中的择优顺序（见类注释）。
        rows.sort(key=lambda r: (r.get("rank") is None, r.get("rank") or 0))
        self._day = key
        self._rows = rows
        return rows


def _run_summary(conn) -> dict[str, Any]:
    last = conn.execute("SELECT trade_date, total_value FROM daily_equity "
                        "ORDER BY trade_date DESC LIMIT 1").fetchone()
    sells = conn.execute("SELECT COUNT(*) FROM trades WHERE side='SELL'").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    return {"end": last[0], "last": float(last[1]), "sells": int(sells), "trades": int(total)}


def random_controls(settings: Settings, db_path: Path, source: Path, want: date, end: date,
                    count: int, every: int) -> list[dict[str, Any]]:
    """跑 `count` 个随机名次的完整重放，返回每个种子的结果。"""
    initial = float(settings.account.initial_cash)
    results: list[dict[str, Any]] = []
    for seed in range(1, count + 1):
        code = prepare(source, db_path, force=True, quiet=True)
        if code:
            return results
        database = Database.open(db_path)
        try:
            store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
            portal = DataPortal(store, con=database.conn,
                                benchmark_code=settings.benchmark.code,
                                tz=settings.clock.timezone)
            repo = ShuffledRanks(database, seed)
            start = resolve_start(portal, repo, want, end, settings)
            calendar = portal.trading_days(as_of=end)
            days = [day for day in calendar if start <= day <= end]
            print(f"[随机对照 {seed}/{count}] {days[0]} ~ {days[-1]}，{len(days)} 个交易日",
                  flush=True)
            replay(portal, repo, calendar, days, settings, every=every)
            row = _run_summary(database.conn)
            row["seed"] = seed
            row["return"] = row["last"] / initial - 1
            results.append(row)
            print(f"    期末 {row['last']:,.2f}  累计 {row['return']:+.2%}  "
                  f"卖出 {row['sells']} 笔", flush=True)
        finally:
            database.close()
    return results


def random_lines(results: Sequence[dict[str, Any]],
                 strategy_return: float | None) -> list[str]:
    if not results:
        return ["随机对照组：没有跑出结果"]
    values = sorted(row["return"] for row in results)
    mean = sum(values) / len(values)
    median = values[len(values) // 2]
    lines = ["## 二、随机对照组（16.4：名次随机重排，其余全部不变）", ""]
    lines.append("| 种子 | 期末总资产 | 累计收益 | 卖出笔数 |")
    lines.append("|---:|---:|---:|---:|")
    for row in sorted(results, key=lambda r: r["seed"]):
        lines.append(f"| {row['seed']} | {row['last']:,.0f} | {row['return']:+.2%} | "
                     f"{row['sells']} |")
    lines.append("")
    lines.append(f"**{len(values)} 个随机样本**：均值 {mean:+.2%}、中位数 {median:+.2%}、"
                 f"最差 {values[0]:+.2%}、最好 {values[-1]:+.2%}。")
    if strategy_return is not None:
        beat = sum(1 for value in values if value < strategy_return)
        lines.append(f"策略同期 {strategy_return:+.2%}，"
                     f"跑赢 {beat}/{len(values)} 个随机样本（{beat / len(values):.0%}）。")
        lines.append("")
        lines.append("**这条只能当区间看，不能当显著性检验。** 个位数到十几个样本估不出 95% 分位；"
                     "要把 16.4 那条『跑赢随机组的 95% 分位』判死，需要上百个样本，"
                     "而每个样本都是一次完整的逐日重放。所以这里给的是**分布的形状**"
                     "——随机挑股同样能赚钱，说明这段样本里的收益有相当部分来自"
                     "池子整体上行，不是名次本身。")
    lines.append("")
    return lines


# ====================================================================== 逐年
def _pct_change(first: float, last: float) -> float:
    return last / first - 1.0 if first else 0.0


def yearly(portal: DataPortal, conn, settings: Settings,
           days: Sequence[date]) -> tuple[list[dict[str, Any]], float | None]:
    """按自然年切开的指标。表中每一行都能独立被质疑，所以每列都写清口径。

    返回 `(逐年行, 同窗口累计基准)`。累计基准单独返回而不是由逐年行连乘——
    连乘会丢掉跨年缺口，见函数末尾那一段。
    """
    equity = pd.DataFrame(_rows(conn, "SELECT * FROM daily_equity ORDER BY trade_date"))
    trades = pd.DataFrame(_rows(conn, "SELECT * FROM trades"))
    if equity.empty:
        return [], None
    equity["year"] = equity["trade_date"].str[:4]
    if not trades.empty:
        trades["year"] = trades["traded_at"].str[:4]

    # 基准只用于**报告对照**，不进入任何决策：一次取全区间，as_of 取区间末。
    # 这一点必须写明，否则"用未来的指数算中间某年的超额"会被当成未来函数。
    bench = portal.benchmark(days[0], days[-1], as_of=days[-1])
    bench.index = pd.to_datetime(bench.index)

    initial = float(settings.account.initial_cash)
    slippage_rate = float(settings.cost.slippage_rate)
    previous_end = initial
    rows: list[dict[str, Any]] = []
    for year, group in equity.groupby("year"):
        n_days = len(group)
        last_total = float(group["total_value"].iloc[-1])
        avg_equity = float(group["total_value"].mean())
        part = trades[trades["year"] == year] if not trades.empty else trades
        if part is not None and not part.empty:
            turnover = float((part["qty"] * part["price"]).sum())
            fee = float(part["fee"].sum())
            n_trades = len(part)
            # **换手口径数的是卖出笔数，不是买卖加总。** 7.9 的 44.9 笔/年、80 笔硬线
            # 与第零阶段报告的"43 笔卖出 = 预算的 96%"是同一个口径：一笔来回算一次。
            # 拿买卖加总去比，会把 43 笔来回说成 92 笔、把预算超了 2 倍——数字越大
            # 看起来越"违反约束"，其实是分母换了。
            n_sell = int((part["side"] == "SELL").sum())
        else:
            turnover = fee = 0.0
            n_trades = n_sell = 0
        cost = (fee + turnover * slippage_rate) / avg_equity if avg_equity else 0.0
        cost = cost * DAYS_PER_YEAR / n_days            # 部分年份折算成年化
        drawdown = 1 - group["total_value"] / group["total_value"].cummax()
        # 年度基准也要与账户同口径：用**该年账本自己的**交易日去取首末。2010 年
        # 账本 04-06 才起跑（前 60 个交易日被相关性预热砍掉），拿 01-04 的收盘
        # 去比，等于白送基准三个月行情（+7.59%），那一年怎么算都是账户输。
        year_days = pd.to_datetime(group["trade_date"])
        window = bench[(bench.index >= year_days.iloc[0])
                       & (bench.index <= year_days.iloc[-1])]
        bench_ret = _pct_change(float(window.iloc[0]), float(window.iloc[-1])) \
            if len(window) >= 2 else None
        ret = _pct_change(previous_end, last_total)
        rows.append({
            "year": year,
            "days": n_days,
            "last": last_total,
            "return": ret,
            "trades": n_trades,
            "sells": n_sell,
            "cost": cost,
            "breakeven": BREAKEVEN_PER_TRADE * n_sell,
            "bench": bench_ret,
            "drawdown": float(drawdown.max()),
            "util": float((group["market_value"] / group["total_value"]).mean()),
        })
        previous_end = last_total

    # 累计基准：**账本首日 → 末日之比**（连续复利，与账户的 `total` 同口径）。
    # 原来的写法是把逐年 `bench` 连乘，等于丢掉 15 个跨年缺口（12-31 收盘 →
    # 次年首个交易日开盘，实测净 −4.77%），把 000905 的真同期 +53.84% 抬成
    # +61.54%，"超额"跟着被压低 7.7pp。2026-11-15 用恒等式闭合查清
    # （`logs/_bench_cumulative_audit.py`：61.54% × 0.9523 = 53.84%）。
    # 改这一行**不动任何判定**：门 3 的阈值写在 `logs/_exp_verdict.py` 里，
    # 仍是更严的 61.54%（改小等于放宽预登记门槛），那边只改标签。
    eq_days = pd.to_datetime(equity["trade_date"])
    span = bench[(bench.index >= eq_days.iloc[0])
                 & (bench.index <= eq_days.iloc[-1])]
    bench_total = _pct_change(float(span.iloc[0]), float(span.iloc[-1])) \
        if len(span) >= 2 else None
    return rows, bench_total


def tail_lines(conn) -> list[str]:
    lines = ["## 三、风控与拒绝", ""]
    events = _rows(conn, "SELECT event_type, COUNT(*) n FROM risk_events "
                         "GROUP BY event_type ORDER BY n DESC")
    lines.append("失效与降档：" +
                 ("、".join(f"{r['event_type']} {r['n']} 次" for r in events) or "无"))
    lines.append("")
    # 离场归因放在拒绝之前：它是**成交**的一部分，不是失败的那部分。7.7.2 给每种
    # 原因编了号，编号能当诊断用——"强制换仓"占比过高说明调仓周期太短，"除权"占比
    # 异常说明数据里的除权事件被处理错了（第四阶段第七个发现就是这么冒出来的）。
    sells = _rows(conn, "SELECT reason, COUNT(*) n FROM orders "
                        "WHERE side = 'SELL' AND status = 'FILLED' "
                        "GROUP BY reason ORDER BY n DESC")
    if sells:
        total_sells = sum(int(r["n"]) for r in sells)
        lines.append(f"卖出原因（{total_sells:,} 笔已成交卖单）：")
        lines.append("")
        lines.append("| 原因 | 笔数 | 占比 |")
        lines.append("|---|---:|---:|")
        for row in sells:
            lines.append(f"| {row['reason'] or '未记录'} | {int(row['n']):,} | "
                         f"{int(row['n']) / total_sells:.1%} |")
        lines.append("")
        lines.append("除权（9.3）那一档是**当天收盘价成交**，不是次日开盘：除权日的开盘价"
                     "已经是除权后的价格，挂到次日成交等于让持仓跨过缺口。")
        lines.append("")
    attempts = _rows(conn, "SELECT rejected_by, COUNT(*) n FROM order_attempts "
                           "GROUP BY rejected_by ORDER BY n DESC")
    if attempts:
        total = sum(int(r["n"]) for r in attempts)
        lines.append(f"8.3.4 第一顺位失败的那条（共 {total:,} 条）：")
        lines.append("")
        lines.append("| 规则 | 次数 | 占比 |")
        lines.append("|---|---:|---:|")
        for row in attempts:
            lines.append(f"| {row['rejected_by']} | {int(row['n']):,} | "
                         f"{int(row['n']) / total:.1%} |")
    else:
        lines.append("订单尝试：0 条拒绝")
    return lines


def report_lines(rows: Sequence[dict[str, Any]], days: Sequence[date],
                 settings: Settings, conn,
                 bench_total: float | None = None) -> list[str]:
    """整份报告。控制台与 `--out` 输出**同一份文本**，免得两处口径分家。"""
    initial = float(settings.account.initial_cash)
    final = rows[-1]["last"] if rows else initial
    years = len(rows) or 1
    total = _pct_change(initial, final)
    cagr = (final / initial) ** (DAYS_PER_YEAR / len(days)) - 1 if initial and days else 0.0
    cost_mean = sum(row["cost"] for row in rows) / years if rows else 0.0
    breakeven_mean = sum(row["breakeven"] for row in rows) / years if rows else 0.0
    trades_total = sum(row["trades"] for row in rows)
    sells_total = sum(row["sells"] for row in rows)
    util_mean = sum(row["util"] for row in rows) / years if rows else 0.0
    # `bench_total` 由 `yearly()` 按"账本首日 → 末日"现算并传进来。**不许**改成
    # 逐年连乘：那会丢掉跨年缺口，把基准抬高、把超额压低（见 yearly() 末尾注释）。
    # 传不进来时宁可印 n/a，也不退回连乘那个旧口径。

    lines = [f"# 回测报告：{days[0]} ~ {days[-1]}", ""]
    lines.append("## 一、首页")
    lines.append("")
    lines.append("| 项 | 实测 | 对照 / 出处 |")
    lines.append("|---|---:|---|")
    lines.append(f"| 区间 | {days[0]} ~ {days[-1]}（{len(days):,} 个交易日） | "
                 f"起点因预热顺延，见第四节 |")
    lines.append(f"| 初始资金 | {initial:,.2f} | 8.1 |")
    lines.append(f"| 期末总资产 | {final:,.2f} | — |")
    lines.append(f"| 累计收益 | {total:+.2%} | — |")
    lines.append(f"| 年化 | {cagr:+.2%} | 18 章的 20% 目标 |")
    lines.append(f"| **平均年度成本率** | **{cost_mean:.2%}** | "
                 f"7.9 预算 2.5%，硬线 6.0% |")
    lines.append(f"| **保本门槛**（按实测笔数折算） | **{breakeven_mean:.2%}** | "
                 f"7.9：50 笔/年 = 2.5%，80 笔/年 = 4.0% |")
    bench_cell = "n/a" if bench_total is None else f"{bench_total:+.2%}"
    # 超额用百分点，不用百分比：30.40% 与 34.62% 的差是 4.22pp，不是 0.04。
    excess = "n/a" if bench_total is None else f"{(total - bench_total) * 100:+.2f}pp"
    lines.append(f"| **基准 {settings.benchmark.code} 同期** | **{bench_cell}** | "
                 f"门 3 的判定基准；硬线用的是更严的 61.54%，"
                 f"两个口径的关系见第四节第 3 条 |")
    lines.append(f"| 超额 | {excess} | 只看方向，不参与任何参数选择（20.4） |")
    lines.append(f"| 成交 | {trades_total:,} 笔，其中卖出 {sells_total:,} 笔"
                 f"（换手 {sells_total / years:.1f} 笔/年） | "
                 f"换手预算 44.9 笔/年，硬线 80 笔/年（数卖出，不数买卖加总） |")
    lines.append(f"| 平均仓位利用率 | {util_mean:.1%} | 8.1 的 18% 权重上限是主约束；"
                 f"9,000 元只是它在 5 万本金上的取值 |")
    lines.append("")

    lines.append("## 二、逐年（walk-forward 分段，16.9 第 7 项）")
    lines.append("")
    lines.append("| 年份 | 年末总资产 | 年度收益 | 笔数（卖/总） | 成本率 | 保本门槛 | 中证500 | 超额 | 最大回撤 | 利用率 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in rows:
        bench = "n/a" if row["bench"] is None else f"{row['bench']:+.2%}"
        excess = "n/a" if row["bench"] is None else f"{(row['return'] - row['bench']) * 100:+.2f}pp"
        lines.append(f"| {row['year']} | {row['last']:,.0f} | {row['return']:+.2%} | "
                     f"{row['sells']}/{row['trades']} | {row['cost']:.2%} | "
                     f"{row['breakeven']:.2%} | {bench} | {excess} | "
                     f"{-row['drawdown']:.2%} | {row['util']:.1%} |")
    lines.append("")
    lines.extend(tail_lines(conn))
    lines.append("")
    lines.append("## 四、读法（口径与已知偏差）")
    lines.append("")
    lines.append("1. **成本率 = (费用 + 成交额 × 滑点率) ÷ 日均总资产 × 250 ÷ 当年交易日数。** "
                 "滑点不在 `trades.fee` 里（10.3 把它打进了成交价），只报费用会得出"
                 "\"一年成本 0.08%\"的错觉。分母用日均总资产而不是初始本金，否则账户"
                 "变大之后同样的换手会被算得更便宜。")
    lines.append("2. **保本门槛按实测笔数折算，不印固定的 2.5%。** 7.9 给的 50 笔 = 2.5%、"
                 "80 笔 = 4.0%，折成每笔 0.05pp；一年只做 20 笔的年份门槛就是 1.0%。"
                 "拿 2.5% 去比会把低频年份的成绩说低，拿 4.0% 去比会把好年份说成烂年份。")
    lines.append("3. **基准只用于对照，不进入任何决策。** 它是区间末一次取全的（`as_of=区间末`），"
                 "这一点写在 `yearly()` 的注释里——用它算中间某年的超额是报告行为，"
                 "不是策略行为。**累计基准是「账本首日 → 末日」之比（连续复利），"
                 "与账户的累计收益同一个口径**：2026-11-15 之前的版本把逐年收益连乘，"
                 "丢掉 15 个跨年缺口，把 000905 抬高了 7.70pp（+53.84% → +61.54%），"
                 "超额也就跟着被压低同样多。旧报告里的 +61.54% 不作废，但要知道它是"
                 "「逐年连乘口径」，不是同期。")
    lines.append("4. **起点头部被砍掉了 60 个交易日。** 8.3.3 的相关性要 60 个收益率观测，"
                 "而行情第一天起的 60 天里全市场都攒不够，风控会按\"高相关\"拒掉每一只票。"
                 "这不是策略不买，是数据还没到能算的日子；把它当成收益的一部分，"
                 "等于用一个空转的季度去稀释第一年的成绩。")
    lines.append("5. **8.3.2 行业集中度仍未生效**（`sw1`/`sw2` 全为 NULL，风控链里记 `skipped`），"
                 "8.3.3 相关性是生效的。这两条占着 8.3.4 的固定位置，拿到数据即自动生效。")
    lines.append("")
    return lines


# ====================================================================== 入口
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="逐日重放一段历史并打印逐年指标")
    parser.add_argument("--config", default=None,
                        help="配置文件，数据库默认取 paths.database（必须指向演练库）")
    parser.add_argument("--db", default=None,
                        help="覆盖 paths.database；同一条命令跑多组对照时用它分开库")
    parser.add_argument("--start", default="2010-01-01", help="起始交易日（可能被预热顺延）")
    parser.add_argument("--end", default=None, help="结束交易日，默认取数据里最后一个交易日")
    parser.add_argument("--prepare-from", metavar="SOURCE", default=None,
                        help="先从 SOURCE 复制一份到 paths.database 并清空账户侧七张表")
    parser.add_argument("--every", type=int, default=40, help="每多少个交易日打一行进度")
    parser.add_argument("--report-only", action="store_true",
                        help="不重放，只把库里已有的结果导出成报告")
    parser.add_argument("--out", default=None, help="把报告写一份 Markdown（UTF-8）")
    parser.add_argument("--shuffle-seed", type=int, default=None,
                        help="随机对照组单次：把每天的 rank 随机重排（种子固定可复现）")
    parser.add_argument("--random-count", type=int, default=None,
                        help="随机对照组批量：跑 N 个种子，输出分布（需要 --prepare-from）")
    parser.add_argument("--collect-random", nargs="+", default=None, metavar="DB",
                        help="不重跑，把几个已经跑完的种子库汇总成分布"
                             "（配合 --strategy-return 定位策略在分布里的位置）")
    parser.add_argument("--strategy-return", type=float, default=None,
                        help="策略同期的累计收益（小数），用于把策略放进随机分布里定位")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    if args.db:
        settings = replace(settings, paths=replace(settings.paths, database=Path(args.db)))
    settings.paths.ensure_dirs()
    db_path = Path(settings.paths.database)

    def portal_for(database: Database) -> DataPortal:
        return DataPortal(
            ParquetStore(settings.paths.raw_cache or settings.paths.data_store),
            con=database.conn,
            benchmark_code=settings.benchmark.code,
            tz=settings.clock.timezone,
        )

    def last_trading_day(database: Database) -> date:
        return portal_for(database).trading_days(as_of=date.today())[-1]

    # ---- 随机对照组汇总：种子库是分开的进程跑的（20 个核，并行才跑得完），
    # 分布只能事后从各自的库里收集。--random-count 是"一个进程顺序跑 N 个"，
    # 两条路都得能出同一张表。
    if args.collect_random:
        initial = float(settings.account.initial_cash)
        results: list[dict[str, Any]] = []
        for path in args.collect_random:
            database = Database.open(path)
            try:
                row = _run_summary(database.conn)
            finally:
                database.close()
            # 种子号从文件名里认（rand_s3.db → 3）；认不出来就按出现顺序编号，
            # 编号只是给人看的，不参与任何计算。
            digits = "".join(ch for ch in Path(path).stem if ch.isdigit())
            row["seed"] = int(digits) if digits else len(results) + 1
            row["return"] = row["last"] / initial - 1
            results.append(row)
        _emit(random_lines(results, args.strategy_return), args.out)
        return 0

    # ---- 随机对照组：每个种子都要一张干净账户，所以由这里自己反复建库 ----
    if args.random_count:
        if not args.prepare_from:
            print("随机对照要反复重建账户，必须给 --prepare-from <源库>")
            return 2
        if args.end:
            end = date.fromisoformat(args.end)
        else:
            probe = Database.open(db_path)
            try:
                end = last_trading_day(probe)
            finally:
                probe.close()
        results = random_controls(settings, db_path, Path(args.prepare_from),
                                  date.fromisoformat(args.start), end,
                                  args.random_count, args.every)
        lines = random_lines(results, args.strategy_return)
        _emit(lines, args.out)
        return 0

    if args.prepare_from:
        code = prepare(Path(args.prepare_from), db_path, force=True)
        if code:
            return code

    database = Database.open(db_path)
    try:
        repo = ShuffledRanks(database, args.shuffle_seed) if args.shuffle_seed \
            else Repository(database)
        portal = portal_for(database)
        if args.report_only:
            # 只导出：区间取库里净值表的实际首末，不去碰 --start/--end。
            span = database.conn.execute(
                "SELECT MIN(trade_date), MAX(trade_date) FROM daily_equity").fetchone()
            if not span or not span[0]:
                print("库里没有净值记录：先跑一遍重放，或者别加 --report-only")
                return 1
            start, end = date.fromisoformat(span[0]), date.fromisoformat(span[1])
            days = portal.trading_days(start, end, as_of=end)
        else:
            end = date.fromisoformat(args.end) if args.end else last_trading_day(database)
            want = date.fromisoformat(args.start)
            start = resolve_start(portal, repo, want, end, settings)

            # 重放用的日历必须是**从数据第一天起**的完整日历：7.6.1 的调仓锚点是
            # "交易日历里的第 N 天"，不是"这次回测的第 N 天"。用被裁过的日历会让
            # 每一次改起点都改掉调仓日，结果就不可比了。
            calendar = portal.trading_days(as_of=end)
            days = [day for day in calendar if start <= day <= end]

            clock = Clock.backtest(
                calendar,
                tz=settings.clock.timezone,
                close_time=settings.clock.close_time,
                open_time=settings.clock.open_time,
            )
            print(f"逐日重放 {days[0]} ~ {days[-1]}，{len(days)} 个交易日"
                  f"（配置 {settings.source.name}，库 {db_path}"
                  f"{'，名次随机重排 seed=%d' % args.shuffle_seed if args.shuffle_seed else ''}）")
            print(f"时钟：{'回测' if clock.is_backtest else '实盘'} 模式，"
                  f"日历 {calendar[0]} ~ {calendar[-1]}（{len(calendar)} 天）")
            replay(portal, repo, calendar, days, settings, every=args.every)
        year_rows, bench_total = yearly(portal, database.conn, settings, days)
        lines = report_lines(year_rows, days, settings, database.conn, bench_total)
    finally:
        database.close()

    _emit(lines, args.out)
    return 0


def _emit(lines: Sequence[str], out: str | None) -> None:
    text = "\n".join(lines)
    if out:
        Path(out).write_text(text, encoding="utf-8")
        print(f"报告已写入 {out}")
    print(text)


if __name__ == "__main__":
    raise SystemExit(main())
