# Copyright https://aquantai.hongsu.top/

"""实时快照看盘（`qt.gtimg.cn`）：终端版。**只给眼睛用，不碰账本。**

为什么另起一个工具而不是塞进 `paper_day`：`paper_day` 是 19:00 之后跑的，
它读的必须是**已经定格**的日线（10.3a 的限价 = 前一交易日收盘）；盘中那一秒的价
拿去做成交换算，账本就再也和回测对不上了。所以这里只做一件事：
把 `数量 × 现价` 算给人看（`data/realtime.py` 抬头写了三条边界）。

它也不写盘：不落 parquet、不记台账、不碰 SQLite 的写锁（`mode=ro` + `query_only`）。
理由很实在——实时行情没有历史，截下来也无法复现（16.5 的"同一段样本"）。

用法：
    py.cmd tools/quote_snapshot.py                  # 打一帧就退出
    py.cmd tools/quote_snapshot.py --interval 3     # 每 3 秒刷一帧，Ctrl+C 停
    py.cmd tools/quote_snapshot.py --codes 600519,000858
    py.cmd tools/quote_snapshot.py --top 0          # 不列候选

退出码：0 = 一只不缺；1 = 有缺（批次失败或代码没有回报）；2 = 通道不通 / 账本读不到。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import load_settings                  # noqa: E402
from data.realtime import (Quote, QuoteError, fetch,     # noqa: E402
                           fresh_note, latest_stamp)

DEFAULT_CONFIG = "data_store/paper.yaml"
OPEN_STATUSES = ("NEW", "PENDING", "PARTIALLY_FILLED")


# ---------------------------------------------------------------- 账本（只读）
def read_ledger(db_path: Path, top: int) -> dict:
    """现金、持仓、未成交委托，外加名次日与候选。

    每刷一帧都重读:19:00 跑完 `paper_day` 的那一刻，持仓就换了，而看盘页面
    还开着——缓存一份旧持仓，等于让人拿昨天的仓位看今天的价。
    """
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    try:
        acc = con.execute("SELECT id, cash, frozen_cash FROM account ORDER BY id LIMIT 1").fetchone()
        if acc is None:
            raise LookupError("账户尚未建立：先跑一次 tools/paper_day.py")
        account_id = int(acc["id"])
        positions = [dict(r) for r in con.execute(
            "SELECT code, qty, sellable_qty, avg_cost, buy_date, last_price FROM positions"
            " WHERE account_id = ? AND qty > 0 ORDER BY code", (account_id,))]
        orders = [dict(r) for r in con.execute(
            "SELECT code, side, qty, price, filled_qty, status FROM orders"
            " WHERE account_id = ? AND status IN (?, ?, ?) ORDER BY id",
            (account_id, *OPEN_STATUSES))]
        rank_day = con.execute("SELECT MAX(trade_date) FROM daily_universe").fetchone()[0]
        candidates: list[dict] = []
        if top > 0 and rank_day:
            candidates = [dict(r) for r in con.execute(
                "SELECT code, rank FROM daily_universe WHERE trade_date = ?"
                " AND rank IS NOT NULL ORDER BY rank LIMIT ?", (str(rank_day), int(top)))]
        return {"cash": float(acc["cash"]), "frozen": float(acc["frozen_cash"]),
                "positions": positions, "orders": orders,
                "rank_day": rank_day, "candidates": candidates}
    finally:
        con.close()


# ---------------------------------------------------------------- 排版
def _w(text: str) -> int:
    """显示宽度。中文字符占两格，用 len() 对齐会歪一行。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int, *, right: bool = False) -> str:
    gap = " " * max(0, width - _w(text))
    return gap + text if right else text + gap


def _table(header: Sequence[str], rows: Sequence[Sequence[str]], right: set[int]) -> None:
    width = [_w(h) for h in header]
    for row in rows:
        for i, cell in enumerate(row):
            width[i] = max(width[i], _w(cell))
    def line(cells: Sequence[str]) -> str:
        return "  ".join(_pad(c, width[i], right=i in right) for i, c in enumerate(cells))
    print("  " + line(header))
    print("  " + "  ".join("-" * w for w in width))
    for row in rows:
        print("  " + line(row))


# ---------------------------------------------------------------- 一帧
def render(settings, book: dict, quotes: dict[str, Quote], errors: list[str]) -> int:
    tz = ZoneInfo(settings.clock.timezone)
    now = datetime.now(tz)
    bench_code = str(settings.benchmark.code)
    bench_name = settings.benchmark.names.get(bench_code, bench_code)
    bench = quotes.get("sh" + bench_code)     # 指数按 symbol 存（与个股同码时也分得开）
    stamp = latest_stamp(quotes)

    head = f"快照 {now:%Y-%m-%d %H:%M:%S}"
    if bench is not None and not bench.suspended:
        head += (f"   {bench_name} {bench.price:,.2f}"
                 f" {(bench.vs_prev_pct or 0.0):+.2f}%")
    print(head)
    note = fresh_note(stamp, now)
    if note:
        print(f"  注意：{note}")

    market = pnl = 0.0
    rows: list[list[str]] = []
    for p in book["positions"]:
        code = str(p["code"])
        qty = int(p["qty"])
        cost = float(p["avg_cost"])
        q = quotes.get(code)
        mark = q.mark if q is not None else float(p.get("last_price") or 0.0)
        value = mark * qty
        profit = (mark - cost) * qty
        market += value
        pnl += profit
        pct = "—" if q is None or q.vs_prev_pct is None else f"{q.vs_prev_pct:+.2f}"
        rows.append([
            code, (q.name if q is not None else ""), f"{mark:,.3f}", pct,
            f"{qty:,}", f"{int(p['sellable_qty']):,}",
            f"{cost:,.3f}", f"{value:,.2f}", f"{profit:+,.2f}",
            f"{(mark - cost) / cost * 100:+.2f}" if cost > 0 else "—",
        ])
    total = book["cash"] + market
    print(f"持仓 {len(rows)} 只 · 市值 {market:,.2f} · 浮动盈亏 {pnl:+,.2f} · "
          f"现金 {book['cash']:,.2f} · 总资产 {total:,.2f}"
          + (f" · 冻结 {book['frozen']:,.2f}" if book["frozen"] > 0 else ""))
    if rows:
        for row in rows:
            row.append(f"{float(row[7].replace(',', '')) / total * 100:.2f}%" if total > 0 else "—")
        _table(["代码", "名称", "现价", "涨跌%", "持仓", "可卖", "成本", "实时市值",
                "浮盈", "盈亏%", "权重"], rows, right=set(range(2, 11)))

    print(f"挂单 {len(book['orders'])} 张（未成交）")
    if book["orders"]:
        orows: list[list[str]] = []
        for o in book["orders"]:
            code = str(o["code"])
            q = quotes.get(code)
            limit = float(o["price"]) if o["price"] is not None else 0.0
            now_px = q.mark if q is not None else 0.0
            gap = f"{(now_px - limit) / limit * 100:+.2f}%" if limit > 0 and now_px > 0 else "—"
            orows.append([
                code, (q.name if q is not None else ""),
                "买入" if str(o["side"]).upper() == "BUY" else "卖出",
                f"{int(o['qty']):,}", f"{int(o['filled_qty'] or 0):,}",
                f"{limit:,.3f}", f"{now_px:,.3f}" if now_px > 0 else "—", gap,
                str(o["status"]),
            ])
        _table(["代码", "名称", "方向", "委托", "已成交", "限价", "现价", "现价-限价", "状态"],
               orows, right={3, 4, 5, 6, 7})

    if book["candidates"]:
        crows: list[list[str]] = []
        for c in book["candidates"]:
            code = str(c["code"])
            q = quotes.get(code)
            if q is None:
                crows.append([f"{int(c['rank'])}", code, "", "—", "—", "—", "—"])
                continue
            crows.append([
                f"{int(c['rank'])}", code, q.name,
                f"{q.mark:,.3f}" if q.mark > 0 else "停牌",
                "—" if q.vs_prev_pct is None else f"{q.vs_prev_pct:+.2f}",
                f"{q.turnover:.2f}", f"{q.amount / 10000:,.2f}",
            ])
        print(f"候选前 {len(crows)} 名（名次日 {book['rank_day']}）")
        _table(["名次", "代码", "名称", "现价", "涨跌%", "换手%", "成交额(亿)"],
               crows, right={0, 3, 4, 5, 6})

    for err in errors:
        print(f"  [警告] {err}")
    return 1 if errors else 0


def _ansi_ready() -> bool:
    """Windows 控制台默认不认 ANSI 清屏码，得先把 VT 打开。"""
    if os.name != "nt" or not sys.stdout.isatty():
        return sys.stdout.isatty()
    try:
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:                      # noqa: BLE001 - 老系统/被重定向时清屏失效不算错
        return False


# ---------------------------------------------------------------- 入口
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="腾讯行情快照看盘（只读，不写盘）")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"账本配置，缺省 {DEFAULT_CONFIG}")
    parser.add_argument("--db", default=None, help="覆盖库路径，缺省取配置里的 database")
    parser.add_argument("--codes", default="", help="额外要看的一批代码，逗号分隔")
    parser.add_argument("--top", type=int, default=15,
                        help="列候选前几名，缺省 15；0 = 不列")
    parser.add_argument("--interval", type=float, default=0.0,
                        help="每隔几秒刷一帧，缺省 0 = 只打一帧")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    db_path = Path(args.db) if args.db else Path(settings.paths.database)
    if not db_path.exists():
        print(f"[失败] 库不存在：{db_path}")
        return 2
    extra = [c.strip() for c in args.codes.split(",") if c.strip()]
    bench = str(settings.benchmark.code)
    clear = _ansi_ready()

    cadence = f"　每 {args.interval:g} 秒一帧（Ctrl+C 停）" if args.interval > 0 else ""
    print(f"看盘：{db_path.name}（配置 {Path(args.config).name}）{cadence}")
    rounds = 0
    try:
        while True:
            book = read_ledger(db_path, args.top)
            codes = ([str(p["code"]) for p in book["positions"]]
                     + [str(o["code"]) for o in book["orders"]]
                     + [str(c["code"]) for c in book["candidates"]] + extra)
            if clear and rounds:
                sys.stdout.write("\x1b[H\x1b[2J")
            elif rounds:
                print()
            try:
                quotes, errors = fetch(codes, index_codes=[bench])
            except QuoteError as exc:
                print(f"[失败] 行情通道不通：{exc}")
                if args.interval <= 0:
                    return 2
                time.sleep(args.interval)
                rounds += 1
                continue
            rc = render(settings, book, quotes, errors)
            rounds += 1
            if args.interval <= 0:
                return rc
            time.sleep(args.interval)
    except LookupError as exc:
        print(f"[失败] {exc}")
        return 2
    except KeyboardInterrupt:
        print("\n已停止。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
