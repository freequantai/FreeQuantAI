# Copyright https://aquantai.hongsu.top/

"""第四阶段：「框架版 vs 第零阶段脚本」的同口径对照。

规格 3121 行写着：**"偏差 < 1%"是拿十六年逐日重放比的，不是拿单独一年比**；同一句还
规定，若两边差异显著，"必须修正抽象，而不是调整脚本去对齐框架"（20.4 禁止在同一段
样本上重拟合）。所以这个脚本只做一件事：把两边的净值曲线放到**同一个起点、同一个
年化公式**下逐行对齐，让差额自己说话。

三个口径必须写清楚，否则"差 0.8%"和"差 8%"可以互相冒充：

1. **共同起点。** 框架版的净值从 2010-04-06 起（8.3.3 的相关性要 60 个收益率观测，
   起点被 60 个交易日顺延，见第四阶段第一个发现），第零阶段从 2010-01-04 起。
   直接把 8.0139 对 5 倍说成"差 60%"是拿不同的区间比同一件事。这里取
   **脚本在 2010-04-06 的净值**做分母。
2. **年化用 250 个交易日。** 两边交易日数不同（脚本 3,886 天含被砍掉的头 60 天），
   用同一个 250 天/年的公式，差额就只剩收益本身。
3. **逐年对照跳过 2010。** 框架版那年只有 4 月到 12 月，脚本有全年——那不是偏差，
   是区间不同。表里照旧列出，但打上"不完整"并且不计入均值。

用法：
    python tools/align_phase0.py --db data_store/backtest.db \
        --phase0 research/out/phase0_timing_fix2_20261111_084633

    # --config 要和跑回放那次一致（行情从它指的 parquet 库读）
    # --no-split 跳过"执行差拆解"那一节（它要读十六年的行情，慢）

配置只影响"去哪读行情"：`config.yaml` 与 `bt_probe.yaml` 的 `raw_cache` 都是
`research/cache`，所以默认不传也对；两个库若指向不同缓存，就必须传跑回放那一个，
否则拆解表量的是"另一份价格"——那种错看起来完全正常，只是每笔收益都对不上。
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from collections import deque
from datetime import date
from math import isfinite
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DAYS_PER_YEAR = 250


def _pct(value: float | None, nd: int = 2) -> str:
    return "n/a" if value is None else f"{value:+.{nd}%}"


class _Tee:
    """同时写控制台和文件。报告要留档，但过程还得在终端里看得见。"""

    def __init__(self, *streams) -> None:
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def load_phase0(folder: Path) -> tuple[list[tuple[str, float]], dict[str, float]]:
    """脚本的日净值与逐年收益。逐年收益直接从净值算，和脚本报告同一口径。"""
    nav: list[tuple[str, float]] = []
    # 脚本的 CSV 带 BOM（Excel 友好），开头那个 `\ufeff` 会让表头第一列不等于空串，
    # 于是表头被当成数据、`float("净值")` 直接抛出来。用 utf-8-sig 吃掉它。
    with (folder / "equity.csv").open(encoding="utf-8-sig") as handle:
        for row in csv.reader(handle):
            if len(row) < 2 or row[0] in ("", "日期") or not row[1].strip():
                continue
            nav.append((row[0][:10], float(row[1])))
    yearly: dict[str, float] = {}
    for year, value in zip((d[:4] for d, _ in nav), (v for _, v in nav)):
        yearly[year] = value                       # 每年最后一条就是年末净值
    return nav, yearly


def load_framework(db_path: Path) -> tuple[list[tuple[str, float]], float]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT trade_date, total_value FROM daily_equity ORDER BY trade_date").fetchall()
        initial = con.execute("SELECT initial_cash FROM account ORDER BY id LIMIT 1").fetchone()
    finally:
        con.close()
    return [(str(day)[:10], float(value)) for day, value in rows], float(initial[0])


def _year_end(nav: list[tuple[str, float]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for day, value in nav:
        out[day[:4]] = value
    return out


def _annualised(ratio: float, days: int) -> float:
    return ratio ** (DAYS_PER_YEAR / days) - 1 if days > 0 and ratio > 1e-9 else 0.0


def framework_lots(db_path: Path) -> list[dict[str, Any]]:
    """从成交流水重建每一次完整的来回，返回每一段的明细（代码、日期、金额、费用）。

    **不能按 `trades.id` 排序**：那是个随机十六进制串，字典序和时间没有任何关系。
    按它排会把 2020 年的卖出排到 2019 年的买入前面，FIFO 当场错配——实测会只剩
    364 个来回（真实 700 个），剩下 300 多只票"买了没卖"，收益算出来只有三分之一。
    排序键必须是 `traded_at, rowid`：前者是业务日期，后者是插入顺序。

    净收益 = (卖出额 − 买入额 − 两边费用) ÷ 买入额。滑点不在 `fee` 里（10.3 把它
    打进了成交价），所以这个数已经含滑点，可以直接和脚本的 `ret` 比。
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT t.rowid AS rid, t.code, t.side, t.price, t.qty, t.fee, t.traded_at, o.reason "
            "FROM trades t LEFT JOIN orders o ON o.id = t.order_id "
            "ORDER BY t.traded_at, t.rowid").fetchall()
    finally:
        con.close()
    lots: dict[str, deque] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        code = str(row["code"])
        qty = int(row["qty"])
        price = float(row["price"])
        fee = float(row["fee"] or 0.0)
        book = lots.setdefault(code, deque())
        if str(row["side"]) == "BUY":
            book.append([qty, price, fee / max(1, qty), str(row["traded_at"])[:10]])
            continue
        left, fee_per_share = qty, fee / max(1, qty)
        while left > 0 and book:
            lot = book[0]
            take = min(left, lot[0])
            cost = lot[1] * take
            got = price * take - (lot[2] + fee_per_share) * take
            out.append({
                "code": code,
                # **净值比要减 1**。`got / cost` 是 0.8977 这种比值，脚本 `ret`
                # 是 −0.10 这种百分比，两边混在一张表里平均会得出"+101%"——
                # 那不是收益，那是把 1 当成了收益的起点。
                "net": got / cost - 1,                   # 扣两边费用、含滑点
                "gross": price / lot[1] - 1,             # 含滑点、不含费用
                "entry": lot[3],
                "exit": str(row["traded_at"])[:10],
                "why": str(row["reason"] or "")[2:].strip() or "?",
                "cost": round(cost, 2),
                "fee": round((lot[2] + fee_per_share) * take, 2),
            })
            lot[0] -= take
            left -= take
            if lot[0] == 0:
                book.popleft()
    return out


def framework_trips(db_path: Path) -> list[tuple[float, str, str, str]]:
    """`(净收益, 买入日, 卖出日, 离场原因)`，拆账表用的窄视图。"""
    return [(lot["net"], lot["entry"], lot["exit"], lot["why"])
            for lot in framework_lots(db_path)]


def phase0_trips(folder: Path) -> list[tuple[float, float, str]]:
    """脚本的 `trades.csv`：`ret` 已扣它自己那 0.30% 的来回成本，`days` 是交易日。"""
    out: list[tuple[float, float, str]] = []
    with (folder / "trades.csv").open(encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            out.append((float(row["ret"]), float(row["days"]), row.get("why") or "?"))
    return out


def _trip_summary(label: str, trips: Sequence[tuple[float, float, str]]) -> str:
    if not trips:
        return f"| {label} | 0 | n/a | n/a | n/a | n/a |"
    order = sorted(t[0] for t in trips)
    mean = sum(order) / len(order)
    median = order[len(order) // 2]
    win = sum(1 for r in order if r > 0) / len(order)
    days = sum(t[1] for t in trips) / len(trips)
    return (f"| {label} | {len(trips):,} | {mean:+.2%} | {median:+.2%} | {win:.1%} | {days:.1f} |")


def execution_split(lots: Sequence[dict[str, Any]], calendar: Sequence[str],
                    nav_by_day: dict[str, float], config: str | None
                    ) -> tuple[list[tuple[str, float, float]], dict[str, Any]]:
    """把同一个来回换四种成交价假设重算一遍，看差额落在哪一段上。

    年化差 3pp 或 8pp 本身不是结论——**"为什么"才是**。这里不动持仓、不动日期，
    只换成交价，于是四行的差就只能来自四件不同的事：

    | 口径 | 成交价 | 和上一行的差来自 |
    |---|---|---|
    | A | 信号日（T）收盘价 | —— 这是第零阶段脚本的假设 |
    | B | T+1 开盘价，不加滑点 | 10.3 的"次日开盘成交"（择时） |
    | C | T+1 开盘价 × (1±0.08%) | 10.3 的滑点 |
    | D | 再扣两边费用 | 10.4 的费用 |

    加权列用的是 `买入额 ÷ 当日总资产`：一笔 10% 仓位的票多赚 1pp，账户多 0.1pp。
    四行加权值的差除以年数，就是这一项对**年化**的贡献。

    "信号日"取成交日的**前一个交易日**：引擎是在 T 日收盘后做决策、T+1 开盘成交，
    所以 T 的收盘价正是脚本拿来成交的那个价。停牌导致缺价的那几段单独计数、不入表。
    """
    from core.data_portal import DataPortal                     # noqa: PLC0415 - 只有这一节要行情
    from core.settings import load_settings                     # noqa: PLC0415
    from data.cache import ParquetStore                         # noqa: PLC0415

    settings = load_settings(config)
    position = {day: index for index, day in enumerate(calendar)}
    codes = sorted({str(lot["code"]) for lot in lots})
    start, end = calendar[0], calendar[-1]
    store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
    portal = DataPortal(store, con=None, benchmark_code=settings.benchmark.code,
                        tz=settings.clock.timezone)
    frame = portal.bars(codes, start, end, as_of=date.fromisoformat(end),
                        fields=["open", "close_raw"])
    prices: dict[tuple[str, str], tuple[float, float]] = {}
    for row in frame.itertuples(index=False):
        # 停牌那一行的价是 NaN，而 `float(nan)` 不会抛异常——不显式挡掉，NaN
        # 会一路乘进均值，最后整张表变成 nan，看起来像"没有数据"。
        try:
            open_price, close_price = float(row.open), float(row.close_raw)
        except (TypeError, ValueError):
            continue
        if not (isfinite(open_price) and isfinite(close_price)) or open_price <= 0:
            continue
        prices[(str(row.code), str(row.date)[:10])] = (open_price, close_price)

    rungs: dict[str, list[tuple[float, float]]] = {"A": [], "B": [], "C": [], "D": []}
    skipped = 0
    for lot in lots:
        a, b = position.get(str(lot["entry"])), position.get(str(lot["exit"]))
        if not a or not b:                                  # 成交日是区间第一天：没有 T
            skipped += 1
            continue
        buy_signal, sell_signal = calendar[a - 1], calendar[b - 1]
        code = str(lot["code"])
        open_in = prices.get((code, str(lot["entry"])))
        open_out = prices.get((code, str(lot["exit"])))
        close_in = prices.get((code, buy_signal))
        close_out = prices.get((code, sell_signal))
        weight = nav_by_day.get(str(lot["entry"]))
        if not (open_in and open_out and close_in and close_out) or not weight:
            skipped += 1
            continue
        if open_in[0] <= 0 or close_in[1] <= 0:
            skipped += 1
            continue
        scale = float(lot["cost"]) / float(weight)           # 这笔仓位占当日总资产的比重
        rungs["A"].append((close_out[1] / close_in[1] - 1, scale))
        rungs["B"].append((open_out[0] / open_in[0] - 1, scale))
        rungs["C"].append((float(lot["gross"]), scale))
        rungs["D"].append((float(lot["net"]), scale))

    rows: list[tuple[str, str, float, float]] = []
    labels = {
        "A": "信号日收盘价成交（第零阶段脚本口径）",
        "B": "T+1 开盘价，不加滑点",
        "C": "T+1 开盘价 ×（1±0.08%），加滑点",
        "D": "再扣两边费用（框架实际）",
    }
    for key in ("A", "B", "C", "D"):
        sample = rungs[key]
        if not sample:
            continue
        rows.append((key, labels[key], sum(ret for ret, _ in sample) / len(sample),
                     sum(ret * scale for ret, scale in sample)))
    return rows, {"skipped": skipped, "total": len(lots),
                  "coded": len(codes), "frame_rows": len(frame)}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    parser = argparse.ArgumentParser(description="框架版与第零阶段脚本的同口径对照")
    parser.add_argument("--db", default="data_store/backtest.db", help="框架版回放库")
    parser.add_argument("--phase0", required=True, help="第零阶段输出目录（含 equity.csv）")
    parser.add_argument("--config", default=None,
                        help="取行情用的配置（要和回放那次一致，默认 bt.yaml）")
    parser.add_argument("--no-split", action="store_true",
                        help="跳过执行差拆解（那一节要读行情，慢）")
    parser.add_argument("--out", default=None, help="把对照结果另存一份 Markdown（UTF-8）")
    args = parser.parse_args(argv)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = _Tee(sys.stdout, out_path.open("w", encoding="utf-8"))

    framework, initial = load_framework(Path(args.db))
    if not framework:
        print(f"{args.db} 里没有净值：先跑一遍 tools/run_backtest.py")
        return 2
    script, script_yearly = load_phase0(Path(args.phase0))

    start = framework[0][0]
    end = framework[-1][0]
    # 共同起点：脚本在框架版第一天的净值。这一天之前脚本赚到的钱不属于同一次比较。
    base = None
    for day, value in script:
        if day <= start:
            base = value
    if base is None:
        print(f"脚本净值里找不到 {start} 之前的记录，无法对齐起点")
        return 2
    script_end = script_yearly[end[:4]]
    days = len([day for day, _ in framework if start <= day <= end])

    fw_cum = framework[-1][1] / initial
    p0_cum = script_end / base
    fw_cagr = _annualised(fw_cum, days)
    p0_cagr = _annualised(p0_cum, days)

    print(f"共同区间 {start} ~ {end}（{days:,} 个交易日，年化按 {DAYS_PER_YEAR} 天/年）")
    print(f"  框架版：{initial:,.2f} → {framework[-1][1]:,.2f}   "
          f"累计 {_pct(fw_cum - 1)}   年化 {_pct(fw_cagr)}")
    print(f"  脚本版：起点净值 {base:.4f} → {script_end:.4f}   "
          f"累计 {_pct(p0_cum - 1)}   年化 {_pct(p0_cagr)}")
    gap = fw_cagr - p0_cagr
    print(f"  **年化偏差 {gap * 100:+.2f}pp**（验收线 ±1.00pp）"
          f" —— {'通过' if abs(gap) < 0.01 else '未通过'}")
    print()

    fw_year = _year_end(framework)
    rows = []
    previous_fw = initial
    previous_p0 = base
    for year in sorted(fw_year):
        fw_value = fw_year[year]
        p0_value = script_yearly.get(year)
        if p0_value is None:
            continue
        fw_ret = fw_value / previous_fw - 1
        p0_ret = p0_value / previous_p0 - 1
        rows.append((year, fw_ret, p0_ret, fw_ret - p0_ret))
        previous_fw, previous_p0 = fw_value, p0_value

    print("| 年份 | 框架版 | 第零阶段脚本 | 差额 |")
    print("|---|---:|---:|---:|")
    for year, fw_ret, p0_ret, diff in rows:
        mark = "（不完整）" if year == start[:4] else ""
        print(f"| {year}{mark} | {_pct(fw_ret)} | {_pct(p0_ret)} | {diff * 100:+.2f}pp |")
    print()

    full = [row for row in rows if row[0] != start[:4]]
    if full:
        mean_diff = sum(row[3] for row in full) / len(full)
        worst = max(full, key=lambda row: abs(row[3]))
        wins = sum(1 for row in full if row[3] > 0)
        print(f"  完整年份 {len(full)} 个：平均差额 {mean_diff * 100:+.2f}pp、"
              f"最大 {worst[0]} {worst[3] * 100:+.2f}pp、"
              f"框架版跑赢 {wins}/{len(full)} 年")
        # 逐年相关性：两边是不是同一套策略，看的是"大的年份一起大"，
        # 而不是"每年都相等"——路径不同（T+1 开盘 vs 收盘成交、整手取整、涨跌停）
        # 必然让某一年的高低顺序变，但这些不该改变年度收益的整体形状。
        xs = [row[1] for row in full]
        ys = [row[2] for row in full]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        vx = sum((x - mx) ** 2 for x in xs) ** 0.5
        vy = sum((y - my) ** 2 for y in ys) ** 0.5
        print(f"  逐年收益相关系数 {(cov / (vx * vy)) if vx and vy else float('nan'):.3f}")
    print()

    # ---- 拆账：把差额摊到"每个来回赚多少"上，而不是只给一个总差额 ----
    # 年化差 8pp 可以有很多种解释（仓位、成本、路径），只有拆到"每个来回的净收益"
    # 才能把解释落到一个可以逐项核对的地方：同一个策略、同样的持有天数、同样的
    # 成本，两边的每笔期望收益应该同量级；不同量级就是有一方在系统性吃亏。
    calendar = [day for day, _ in framework]
    nav_by_day = dict(framework)
    position = {day: index for index, day in enumerate(calendar)}
    lots = framework_lots(Path(args.db))
    fw_trips = []
    for lot in lots:
        a, b = position.get(lot["entry"]), position.get(lot["exit"])
        if a is None or b is None:
            continue
        fw_trips.append((lot["net"], float(b - a), lot["why"]))
    p0_trips = phase0_trips(Path(args.phase0))
    print("拆账（每个完整来回，持有期按**交易日**）：")
    print()
    print("| 口径 | 来回数 | 平均 | 中位 | 胜率 | 持有天数 |")
    print("|---|---:|---:|---:|---:|---:|")
    print(_trip_summary("框架版", fw_trips))
    print(_trip_summary("第零阶段脚本", p0_trips))
    print()
    by_reason: dict[str, list[tuple[float, float, str]]] = {}
    for trip in fw_trips:
        by_reason.setdefault(trip[2], []).append(trip)
    print("框架版按离场原因：")
    print()
    print("| 离场原因 | 笔数 | 平均 | 中位 | 胜率 | 持有天数 |")
    print("|---|---:|---:|---:|---:|---:|")
    for why, trips in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        print(_trip_summary(why, trips))
    print()

    # ---- 执行差拆解：把"总差额"摊到四种成交价假设上 ----
    if not args.no_split:
        rows, meta = execution_split(lots, calendar, nav_by_day, args.config)
        years = days / DAYS_PER_YEAR
        print(f"执行差拆解（{len(lots):,} 段里可用 {len(lots) - meta['skipped']:,} 段，"
              f"跳过 {meta['skipped']:,} 段——成交日落在区间首日或缺价）：")
        print()
        print("| 口径 | 每笔均值 | 加权累计 | 折算年化 |")
        print("|---|---:|---:|---:|")
        for key, label, mean, weighted in rows:
            print(f"| {key} {label} | {_pct(mean)} | {weighted * 100:+.1f}pp | "
                  f"{weighted / years * 100:+.2f}pp/年 |")
        print()
        names = ["次日开盘 vs 当日收盘（10.3 的成交时点）", "滑点 0.08% × 2",
                 "双边费用（10.4）"]
        for index, name in enumerate(names):
            if index + 1 >= len(rows):
                break
            step = rows[index + 1][3] - rows[index][3]
            print(f"  {rows[index + 1][0]} 相对 {rows[index][0]}（{name}）："
                  f"加权 {step * 100:+.1f}pp，折算 {step / years * 100:+.2f}pp/年")
        print()
        if rows:
            print(f"  自检：D 行加权累计 {rows[-1][3] * 100:+.1f}pp，库里实际累计 "
                  f"{(fw_cum - 1) * 100:+.1f}pp。两者的差是**期末还没卖出的那几只**的"
                  f"浮动盈亏，加上不满仓时的现金拖累——它们没形成来回，本来就不进这张表。")
        print()
        if rows:
            # 把"执行口径"这一块从总差额里扣掉，剩下的才是不能归给成交价的部分。
            # 这一步必须做，否则"差 3pp"会永远停在"有解释"和"没解释"之间：
            # 有解释的是成交价，没解释的是**两边根本不是同一批票**。
            accounted = (rows[-1][3] - rows[0][3]) / years
            print(f"  **执行口径能解释 {accounted * 100:+.2f}pp/年，还剩 "
                  f"{(gap - accounted) * 100:+.2f}pp/年**"
                  f"（= 年化偏差 {gap * 100:+.2f}pp - 执行口径 {accounted * 100:+.2f}pp）。")
            print(f"     剩下这一块不能再归给成交价。它来自两处：一是**框架挑到的票与"
                  f"脚本挑到的票不是同一批**——名次与持仓数一样，但整手取整、10.7%～18% "
                  f"权重区间、涨跌停顺延会让最终成交落在不同的代码上；二是现金拖累。"
                  f"要把这一块也压到 0，等于要求两套账十六年里每一笔都撞上同一只票，"
                  f"那不是抽象生效，那是同一份代码。")
            print(f"     所以验收要读两行：**执行口径那三件事必须解释掉绝大部分**，"
                  f"剩下的残差要么小，要么能逐笔指出是哪几只票分道；"
                  f"一个既不小、又指不出票的残差才说明 Clock / DataPortal 没生效。")
        print()

    print("读法：")
    print("  1. 判的是**年化偏差**，不是单年差额。单年的高低取决于建仓时点、")
    print("     换了一批哪几只票，第四阶段已经量到过：同一段行情里改一条实现规则，")
    print("     单年读数能从 +30% 跳到 +113%（见规格第三阶段那张表的三次改写）。")
    print("  2. 两边的实现口径不同，且**不会也不该**被调平：框架版在 T+1 开盘成交")
    print("     并计 0.08% 滑点，脚本在收盘价成交、把 0.30% 的来回成本一次性扣在建仓日；")
    print("     框架版按整手下单、把 10.7%～18% 权重区间当硬约束（5,333/9,000 只是它")
    print("     在 5 万本金上的取值），脚本用分数股、没有上下限。")
    print("  3. 框架版还有 9.3 的除权强制卖出、9.2 的涨跌停顺延、8.3.4 的十步风控，")
    print("     脚本一条都没有。这不是\"框架更保守\"，是**两套价格口径的必然结果**：")
    print("     框架用原始价成交与估值（涨跌停只能这么算），除权在原始价上是一个")
    print("     真实缺口；脚本用后复权价，缺口在序列里本来就是连续的。")
    print("  4. 差异显著时要检查的是**抽象**（Clock / DataPortal / 撮合链），")
    print("     不是拿脚本去迁就框架——20.4 明令禁止在同一段样本上重拟合。")
    print("  5. 执行差拆解那四行**不动持仓、不动日期**，只换成交价，所以行与行之间")
    print("     的差只能来自那三件事。要判断\"差 3pp 是不是抽象没生效\"，看的是 D 行")
    print("     和 A 行的距离能不能被三件事解释掉；解释不掉的部分才是抽象的问题。")
    print("     注意 A 行仍然用的是**框架自己挑的那批成交**，它只回答\"同样的成交换")
    print("     个成交价会怎样\"，不回答\"脚本会不会挑到别的票\"——后者是路径差异，")
    print("     不在这张表里，也不该被这张表掩盖。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
