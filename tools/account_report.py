# Copyright https://aquantai.hongsu.top/

"""打印一个账户库的验收数字，或把现成库复制成一个干净的演练库。

第三阶段规格里的每一个数都出自这个脚本——它是"当时怎么算的"的**唯一**副本。
换一种算法就会得到另一组数，那时要讨论的是口径本身，不是让报告好看一点。

三个容易搞错的地方，这里写死：

1. **滑点不在费用里。** 10.3 把 0.08% 打进成交价，`trades.fee` 只含佣金、印花税、
   过户费。所以"成本"必须分两笔加回去：`fee` 是账面上真扣掉的钱，滑点是
   `成交额 × slippage_rate` 的隐性损失。只报 `fee` 会得出"一年成本 0.08%"的错觉。
2. **年化用日均总资产做分母，不是初始本金。** 用本金做分母，随着账户变大，同样
   的换手在第二年会被算得更便宜，年化成本会凭空下降。
3. **月度收益是该月首末净值之比**，当月第一天的涨跌不计入（与第零阶段报告同一个
   口径，宁可少算不可跨年偷收益）。

用法：
    python tools/account_report.py                                 默认 data_store/aquant.db
    python tools/account_report.py --db data_store/sim_2025.db
    python tools/account_report.py --out logs/phase3_stats.log     同时写一份 UTF-8
    python tools/account_report.py --db data_store/aquant.db --prepare data_store/sim_2025.db

`--prepare` 把**行情侧原样保留、账户侧清零**，得到一个"同一个市场、一张干净账户"的
演练库：源库一行不动，目标库必须不存在（或显式 `--force`）。演练完删掉目标库即可，
不要拿它当真实账户用——它里面的净值是演练出来的。
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import Settings, load_settings  # noqa: E402
# 年化的两个常数跟日报共用一份：这个脚本的价值是"同一套口径"，各写一份就会漂。
from core.daily_report import DAYS_PER_YEAR, MIN_ANNUALISE_DAYS  # noqa: E402

# 账户侧的全部状态表。行情与池子（market_data / universe_history / fundamental_pit）
# 一张都不动：演练要换的只有"谁在持有、持多少、多少钱"。
ACCOUNT_TABLES = ("account", "positions", "orders", "trades", "order_attempts",
                  "daily_equity", "risk_events")

# 7.9 的换手预算与硬线（笔/年）。规格给定的常数，配置里没有对应项。
TURNOVER_BUDGET = 44.9
TURNOVER_HARD_LINE = 80


def _rows(conn: sqlite3.Connection, sql: str, args: Sequence[Any] = ()) -> list[dict]:
    cursor = conn.execute(sql, tuple(args))
    columns = [c[0] for c in cursor.description or ()]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _one(conn: sqlite3.Connection, sql: str, args: Sequence[Any] = ()) -> dict | None:
    rows = _rows(conn, sql, args)
    return rows[0] if rows else None


def prepare(source: Path, target: Path, force: bool, quiet: bool = False) -> int:
    """复制 `source` → `target`，再把账户侧七张表清空。"""
    say = (lambda *a, **k: None) if quiet else print
    if not source.exists():
        print(f"源库不存在：{source}")
        return 2
    if source.resolve() == target.resolve():
        print("源库与目标库是同一个文件：演练会毁掉真实账户，拒绝执行")
        return 2
    if target.exists():
        if not force:
            print(f"目标库已存在：{target}（要覆盖请加 --force）")
            return 2
        target.unlink()
    # `-wal` / `-shm` 必须跟主库文件一起删掉。只删主库的话，新复制进来的库会顶着
    # **上一次运行遗留的 WAL** 被打开：SQLite 拿旧 WAL 的页去覆盖新库，页号仍然合法、
    # 内容已经不是原来那几页，报出来的就是 `database disk image is malformed`。
    # 2026-11-12 的十六年回放正是这样在第八百天炸的——上一次被我中断的进程在
    # `backtest.db-wal` 里留了 4 MB 没 checkpoint 的页，而 `--prepare-from` 只 unlink 了主库。
    for suffix in ("-wal", "-shm"):
        leftover = target.with_name(target.name + suffix)
        if leftover.exists():
            leftover.unlink()

    say(f"复制 {source} → {target} …")
    shutil.copyfile(source, target)

    conn = sqlite3.connect(target)
    try:
        for table in ACCOUNT_TABLES:
            try:
                conn.execute(f"DELETE FROM {table}")
            except sqlite3.OperationalError:
                # 新库可能还没有这张表：`Database.open()` 会在第一次运行时建。
                pass
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            say(f"  {table:16s} 剩 {count} 行")
        conn.commit()
    finally:
        conn.close()
    say("就绪：行情完整、账户清零。用一份指向它的配置跑 --trade。")
    return 0


def report(db_path: Path, settings: Settings) -> int:
    import pandas as pd

    from database.db import Database

    if not db_path.exists():
        print(f"库不存在：{db_path}")
        return 2

    database = Database.open(db_path)
    conn = database.conn
    say = print
    try:
        account = _one(conn, "SELECT * FROM account ORDER BY id DESC LIMIT 1")
        equity = pd.DataFrame(_rows(conn, "SELECT * FROM daily_equity ORDER BY trade_date"))
        trades = pd.DataFrame(_rows(conn, "SELECT * FROM trades"))
        orders = pd.DataFrame(_rows(conn, "SELECT * FROM orders"))
        positions = pd.DataFrame(_rows(conn, "SELECT * FROM positions"))

        say(f"库 {db_path}")
        if account is None:
            say("账户表是空的：这个库还没跑过 --trade（或者刚被 --prepare 清零）")
            return 1
        if equity.empty:
            say(f"初始 {float(account['initial_cash']):,.2f}；还没有净值记录，账户未跑过 --trade")
            return 1

        last = equity.iloc[-1]
        total = float(last["total_value"])
        cash = float(account["cash"])
        say("")
        say("== 期初期末 ==")
        say(f"初始 {float(account['initial_cash']):,.2f}  期末总资产 {total:,.2f}  "
            f"收益 {float(last['cumulative_return']):+.4%}  交易日 {len(equity)}"
            f"（{last['trade_date']}）")
        market_value = float(positions["qty"].mul(positions["last_price"]).sum()) \
            if not positions.empty else 0.0
        say(f"期末现金 {cash:,.2f}（{cash / total:.2%}）  持仓 {len(positions)} 只 / "
            f"市值 {market_value:,.2f}")

        say("")
        say("== 成交与成本 ==")
        if trades.empty:
            say("没有成交")
            turnover = fee = 0.0
            n_buy = n_sell = 0
        else:
            turnover = float((trades["qty"] * trades["price"]).sum())
            fee = float(trades["fee"].sum())
            n_buy = int((trades["side"] == "BUY").sum())
            n_sell = int((trades["side"] == "SELL").sum())
            say(f"成交 {len(trades)} 笔（买 {n_buy} / 卖 {n_sell}），成交额 {turnover:,.2f}，"
                f"单笔均值 {turnover / len(trades):,.2f}")
        avg_equity = float(equity["total_value"].mean())
        slippage = turnover * float(settings.cost.slippage_rate)
        say(f"费用 {fee:,.2f}（{fee / turnover:.4%} 单边，只含佣金+印花+过户）"
            if turnover else "费用 0.00")
        # 期间值除以自然日再乘 250，是两个单位混着用（250 是交易日常数）。这里分开报：
        # "期间"是这段样本真扣掉的比例，"年化"只在样本够长时给，分母用交易日数。
        # 第三阶段那 4 天的样本按这条不打年化——按 250/4 放大只会造出一个没人敢信的数。
        period = (fee + slippage) / avg_equity if avg_equity else 0.0
        say(f"滑点在价里 {slippage:,.2f}；两项合计占日均总资产 {period:.4%}（期间累计）")
        days = len(equity)
        if days >= MIN_ANNUALISE_DAYS:
            say(f"年化（{days} 个交易日，× 250/{days}）：{(fee + slippage) / avg_equity * DAYS_PER_YEAR / days:.4%}")
        else:
            say(f"交易日只有 {days} 个，不足 {MIN_ANNUALISE_DAYS} 天，不年化")
        say(f"对照 7.9：预算 {float(settings.cost.round_trip_budget) / 2:.2%} 单边 / 2.50% 年化，"
            f"换手 {TURNOVER_BUDGET:.1f} 笔、硬线 {TURNOVER_HARD_LINE} 笔")

        say("")
        say("== 换手分解（卖单原因，7.7.2）==")
        if orders.empty or n_sell == 0:
            say("没有卖单")
        else:
            for row in _rows(conn, "SELECT reason, COUNT(*) n FROM orders WHERE side='SELL' "
                                   "GROUP BY reason ORDER BY n DESC"):
                say(f"  {row['reason'] or '（无）'}  {row['n']} 笔")
            # 预算 44.9 笔是**每 250 个交易日**的。样本不足一年时直接拿笔数去比预算，
            # 会得出"才用了 78%"这种偏乐观的读数——真值是折年之后的 94%。
            days = len(equity)
            per_year = n_sell * DAYS_PER_YEAR / days if days >= MIN_ANNUALISE_DAYS else None
            if per_year is None:
                say(f"样本 {days} 个交易日，卖出 {n_sell} 笔（不足 {MIN_ANNUALISE_DAYS} 天不折年）")
            else:
                say(f"卖出 {n_sell} 笔 / {days} 个交易日，折年 {per_year:.1f} 笔 = "
                    f"预算的 {per_year / TURNOVER_BUDGET:.0%}，"
                    f"硬线的 {per_year / TURNOVER_HARD_LINE:.0%}")

        say("")
        say("== 仓位利用率 ==")
        ratio = equity["market_value"] / equity["total_value"]
        say(f"市值/总资产：均值 {ratio.mean():.2%}  最低 {ratio.min():.2%}  "
            f"最高 {ratio.max():.2%}")

        say("")
        say("== 净值 ==")
        drawdown = 1 - equity["total_value"] / equity["total_value"].cummax()
        worst = int(drawdown.idxmax())
        say(f"最大回撤 {drawdown.max():.2%}（{equity.loc[worst, 'trade_date']}）")
        say("月度收益（该月首末净值之比）：")
        monthly = equity.assign(m=equity["trade_date"].str[:7]).groupby("m")
        for month, group in monthly:
            change = group["total_value"].iloc[-1] / group["total_value"].iloc[0] - 1
            say(f"  {month}  {change:+.2%}  总资产 {group['total_value'].iloc[-1]:,.2f}")

        say("")
        say("== 风控 ==")
        events = _rows(conn, "SELECT event_type, COUNT(*) n FROM risk_events "
                             "GROUP BY event_type ORDER BY n DESC")
        say("失效与降档：" + ("、".join(f"{r['event_type']} {r['n']} 次" for r in events)
                              or "无"))
        attempts = _rows(conn, "SELECT rejected_by, COUNT(*) n FROM order_attempts "
                               "GROUP BY rejected_by ORDER BY n DESC")
        if attempts:
            say("拒绝分布（8.3.4 第一顺位失败的那条）：")
            for row in attempts:
                say(f"  {row['rejected_by']}  {row['n']} 次")
        else:
            say("订单尝试：0 条拒绝")
        return 0
    finally:
        database.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="账户验收数字 / 演练库准备")
    parser.add_argument("--db", default=None, help="账户库路径，默认取配置里的 data_store 下 aquant.db")
    parser.add_argument("--config", default=None, help="配置文件路径，默认项目根的 config.yaml")
    parser.add_argument("--prepare", metavar="TARGET", default=None,
                        help="复制 --db 到 TARGET 并清空账户侧七张表")
    parser.add_argument("--force", action="store_true", help="--prepare 时覆盖已存在的目标库")
    parser.add_argument("--out", default=None, help="同时把结果写一份 UTF-8 文本（Windows 控制台会串码）")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    db_path = Path(args.db) if args.db else settings.paths.database
    if args.prepare:
        return prepare(db_path, Path(args.prepare), args.force)

    if args.out:
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = report(db_path, settings)
        text = buffer.getvalue()
        Path(args.out).write_text(text, encoding="utf-8")
        print(text)
        return code
    return report(db_path, settings)


if __name__ == "__main__":
    raise SystemExit(main())
