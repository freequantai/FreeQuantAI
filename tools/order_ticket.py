# Copyright https://aquantai.hongsu.top/

"""次日委托清单：把账本里"已生成、还没成交"的委托印成一页能照着挂的单。只读。

为什么需要它：`engine.run_session` 的第三步是"收盘后生成新单"，而"开盘撮合"在**下一个
交易日的第一步**。所以每天 19:00 跑完之后，账本里那些 `NEW/PENDING` 的单**就是明天要下
的单**——这个事实只能从两张委托的 `created_at` / `updated_at` 差一个交易日里看出来，读
代码才看得见，摆到桌面上看不见。上线之后每天要照它挂单，所以它必须是一页纸，不是一条 SQL。

四条口径写在这里，免得挂单那一刻再想一遍：

1. **限价 = 成交日的前收盘价**（10.3a 的 `_limit_reference`）。首次挂单时它等于
   挂单日的收盘；**卖单不成交会原单次日重试（7.7.4），那天它已经变了**——
   2026-10-27 的 603558 挂 12.29、次日在 11.82 成交，印 12.29 就是印了一张永远
   等不到的价。所以限价一律按**净值日收盘价**算，算不出来就明写“过期价、不要挂”。
   开盘价高于限价的买单不成交、低于限价的卖单不成交——这是策略的一部分，不是执行
   瑕疵：10.3b 那 66 张撤单全部来自这个口径。所以挂单时**不许为了“保证成交”抬价**，
   抬了就不是这条策略了。
2. **卖单排在买单前面**。回测里卖单先撮合、回款当天可用，清单按同一顺序印，好对照。
3. **费用是规格费率，不是你券商的实际费率**。实际以成交回报为准，差额记进偏差台账。
4. **清单只读账本，不改账本**。它不下单、不核对成交，也不判断今天该不该有单。

用法：
    py.cmd tools/order_ticket.py                          # 生产纸面盘
    py.cmd tools/order_ticket.py --config data_store/_drill.yaml
    py.cmd tools/order_ticket.py --out logs/paper/ticket_2026-11-17.md

退出码：0 = 正常（有单、没单都算正常）；2 = 账本或配置读不到。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import load_settings                  # noqa: E402
from database.repository import OPEN_STATES              # noqa: E402
from tools import paper_step                             # noqa: E402

DEFAULT_CONFIG = "data_store/paper.yaml"
SIDE_ORDER = {"SELL": 0, "BUY": 1}
SIDE_LABEL = {"SELL": "卖出", "BUY": "买入"}
LIMIT_NOTE = ("限价 = 前一交易日收盘价（10.3a）。不为成交抬价：抬了就不再是这条策略，"
              "66 张撤单本来就是它的成本。")


def open_readonly(path: Path) -> sqlite3.Connection:
    """只读打开。`mode=ro` 是硬保险：这个工具永远不该写账本。

    先 `resolve()`：`as_uri()` 只吃绝对路径，`--db logs\\x.db` 这种相对写法会直接
    ValueError——手打命令时最容易踩，所以在入口处收口而不是要求调用方记住。
    """
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def latest_equity(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT trade_date, account_id, cash, market_value, total_value, cumulative_return "
        "FROM daily_equity ORDER BY trade_date DESC LIMIT 1").fetchone()
    if row is None:
        return None
    keys = ("day", "account_id", "cash", "market_value", "total_value", "cumulative_return")
    return dict(zip(keys, row))


def pending_orders(conn: sqlite3.Connection, account_id: int) -> list[dict]:
    marks = ",".join("?" * len(OPEN_STATES))
    rows = conn.execute(
        f"SELECT code, side, qty, price, reason, created_at FROM orders "
        f"WHERE account_id = ? AND status IN ({marks}) ORDER BY created_at, id",
        (account_id, *OPEN_STATES)).fetchall()
    keys = ("code", "side", "qty", "price", "reason", "created_at")
    return [dict(zip(keys, row)) for row in rows]


def positions_of(conn: sqlite3.Connection, account_id: int) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT code, qty, sellable_qty, avg_cost, last_price, market_value FROM positions "
        "WHERE account_id = ?", (account_id,)).fetchall()
    keys = ("code", "qty", "sellable_qty", "avg_cost", "last_price", "market_value")
    return {row[0]: dict(zip(keys, row)) for row in rows}


def latest_closes(cache_dir: Path, day: str, codes: Sequence[str]) -> dict[str, float]:
    """净值日的 `close_raw`（未复权收盘）。取不到就返回空字典，调用方退回挂单价。

    为什么不从账本里取：账本只有持仓的 `last_price`，而新建仓的买单往往
    不在持仓里。行情缓存的路径跟着配置走（`paths.raw_cache`），不写死。
    """
    path = Path(cache_dir) / "prices.parquet"
    wanted = [str(code) for code in codes]
    if not wanted or not path.exists():
        return {}
    import pyarrow.parquet as pq

    try:
        table = pq.read_table(path, columns=["date", "code", "close_raw"],
                              filters=[("code", "in", wanted)])
        frame = table.to_pandas()
    except Exception:  # noqa: BLE001 - 缓存读不了就退回挂单价，不在这里拦
        return {}
    frame["day"] = frame["date"].astype(str).str[:10]
    frame = frame[frame["day"] == str(day)].dropna(subset=["close_raw"])
    if frame.empty:
        return {}
    frame = frame.sort_values("date").groupby("code", as_index=False).last()
    return {str(row.code): float(row.close_raw) for row in frame.itertuples()
            if float(row.close_raw) > 0}


def build_ticket(orders: Sequence[Mapping], positions: Mapping[str, Mapping],
                 equity: Mapping, fee_of: Callable[[str, float], float],
                 closes: Mapping[str, float] | None = None) -> dict:
    """把委托配上金额、费用与资金校验。纯函数：不读库、不算时间。

    排序放在这里、不放 SQL 里：卖在买前是**策略口径**（回测里卖单先撮合、回款当天可用），
    不是取数的偶然顺序。放在纯函数里，换任何一个取数入口（实盘账、CSV 导入）都不会丢。

    `closes` 是**净值日收盘价**，给了就顶替 `orders.price` 当限价。为什么必须给：
    卖单不成交是原单次日重试（7.7.4），而引擎的限价取的是**成交日的前收**
    （`engine._limit_reference`）——重试那天它已经变了，`orders.price` 还是首次挂单
    那天的收盘。2026-10-27 的 603558 就是这个形状：挂 12.29、未成交、次日按 11.82
    成交，而清单上印的仍是 12.29。照它挂，卖单永远等不到那个价。
    """
    lines: list[dict] = []
    for order in orders:
        side = str(order["side"]).upper()
        qty = int(order["qty"])
        booked = float(order["price"])
        reference = (closes or {}).get(str(order["code"]))
        limit = float(reference) if reference else booked
        amount = round(qty * limit, 2)
        held = positions.get(str(order["code"]))
        fee = round(float(fee_of(side, amount)), 2)
        notes: list[str] = []
        if abs(limit - booked) > 1e-9:
            notes.append(f"重挂：原挂单价 {booked:.2f}，按最新前收 {limit:.2f} 挂"
                         f"（引擎用的是成交日前收，不是首次挂单价）")
        if side == "SELL" and held is not None:
            if qty > int(held["sellable_qty"]):
                notes.append(f"可卖不足（持仓 {int(held['qty'])} / 可卖 "
                             f"{int(held['sellable_qty'])}）")
        elif side == "SELL" and held is None:
            notes.append("账本里没有这只持仓——先查账，不要挂")
        created = str(order.get("created_at") or "")[:10]
        if created and created != str(equity.get("day")) and reference is None:
            notes.append(f"重挂（{created} 挂的）但取不到净值日收盘价，限价退回 "
                         f"{booked:.2f}——先查缓存，不要照它挂")
        if amount and fee / amount > 0.005:
            notes.append(f"{amount:,.0f} 元的单笔，费用占 {fee / amount:.2%}"
                         f"——最低佣金 5 元就是这个形状（8.2 的 5,333 元下限）")
        lines.append({
            "side": side, "code": str(order["code"]), "qty": qty, "limit": limit,
            "amount": amount, "fee": fee,
            "reason": str(order.get("reason") or ""), "notes": notes,
        })

    # 稳定排序：卖在前，同方向内保持取数顺序（先挂先成交的口径）。
    lines.sort(key=lambda item: SIDE_ORDER.get(item["side"], 9))
    sells = [line for line in lines if line["side"] == "SELL"]
    buys = [line for line in lines if line["side"] == "BUY"]
    proceeds = round(sum(line["amount"] - line["fee"] for line in sells), 2)
    needed = round(sum(line["amount"] + line["fee"] for line in buys), 2)
    cash = float(equity["cash"])
    available = round(cash + proceeds, 2)
    return {
        "lines": lines, "sells": len(sells), "buys": len(buys),
        "proceeds": proceeds, "needed": needed,
        "cash": cash, "available": available,
        "shortfall": round(max(0.0, needed - available), 2),
    }


def render(ticket: Mapping, equity: Mapping, book: str, config_name: str,
           database: Path) -> list[str]:
    """一页纸。印得下人眼能照着挂的样子，不追求格式一致。"""
    out = [f"次日委托清单：{book}（配置 {config_name}）",
           f"  账本：{database}",
           f"  净值日：{equity['day']}   总资产 {float(equity['total_value']):,.2f}"
           f"   现金 {float(equity['cash']):,.2f}"
           f"   累计 {float(equity['cumulative_return']):+.2%}"]
    if not ticket["lines"]:
        out.append("  委托：0 张——这一步没有要下的单（非调仓日、也没有触发离场）。")
        out.append("  这不是异常：年换手 42.7 笔，平均每 6 个交易日才一张。")
        return out

    out.append(f"  委托：{len(ticket['lines'])} 张（卖 {ticket['sells']} / "
               f"买 {ticket['buys']}）——按序挂，卖单先挂")
    out.append("")
    for index, line in enumerate(ticket["lines"], start=1):
        out.append(f"  {index}) {SIDE_LABEL.get(line['side'], line['side'])} "
                   f"{line['code']}  {line['qty']} 股 @ {line['limit']:.2f}   "
                   f"金额 {line['amount']:,.2f}   费用 {line['fee']:.2f}"
                   + (f"   ← {line['reason']}" if line["reason"] else ""))
        for note in line["notes"]:
            out.append(f"       [注意] {note}")
    out.append("")

    verdict = "够" if ticket["shortfall"] <= 0 else f"缺口 {ticket['shortfall']:,.2f}"
    out.append(f"  卖出回款 {ticket['proceeds']:,.2f} + 期初现金 {ticket['cash']:,.2f} = "
               f"{ticket['available']:,.2f}　需求 {ticket['needed']:,.2f}　[{verdict}]")
    if ticket["shortfall"] > 0:
        out.append("  资金不足时账本会按整手砍单；实盘这边意味着后排的单挂不进去。"
                   "按清单顺序挂，先挂卖单。")
    out.append(f"  {LIMIT_NOTE}")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="次日委托清单（只读）")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"纸面盘配置，缺省 {DEFAULT_CONFIG}")
    parser.add_argument("--db", default=None, help="账本路径，缺省取配置里的")
    parser.add_argument("--out", default=None, help="同时写一份到文件")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    database = Path(args.db or settings.paths.database).expanduser()
    database = database if database.is_absolute() else Path.cwd() / database
    if not database.exists():
        print(f"[失败] 读不到账本 {database}")
        return 2

    conn = open_readonly(database)
    try:
        equity = latest_equity(conn)
        if equity is None:
            print(f"[失败] {database} 里没有净值行——账本还没跑过")
            return 2
        account_id = int(equity["account_id"])
        orders = pending_orders(conn, account_id)
        positions = positions_of(conn, account_id)
    finally:
        conn.close()

    cost = settings.cost
    fee_of = (lambda side, amount: cost.buy_fee(amount) if side == "BUY"
              else cost.sell_fee(amount))
    ticket = build_ticket(orders, positions, equity, fee_of,
                          closes=latest_closes(settings.paths.raw_cache, str(equity["day"]),
                                               [str(order["code"]) for order in orders]))
    lines = render(ticket, equity, paper_step.book_name(settings),
                   Path(args.config).name, database)
    text = "\n".join(lines)
    print(text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        print(f"\n  （已写入 {out}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
