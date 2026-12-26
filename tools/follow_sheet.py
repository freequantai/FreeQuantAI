# Copyright https://aquantai.hongsu.top/

"""跟单核对表：把 19:34 的次日委托清单翻成一张"早上照着挂、收盘照着回填"的表。

为什么不在 `order_ticket` 里多印几列：两者回答的不是同一个问题。
`order_ticket` 回答"明天要下什么单"，T 日 19:34 定稿，之后**不许改**；
核对表回答"我实际挂出去多少、成交在哪一价"，T+1 收盘才补齐，而且它要被
20.6 的出口条件①（实测成本校准）读。生命周期不同，产物就分开。

三个口径写死在这里：

1. **限价照抄，不许抬**（10.3a）。开盘价高于限价的买单不成交、低于限价的卖单不成交，
   这是策略的一部分。抬价换成交，换来的曲线不是这条策略的。限价由 `order_ticket`
   按**净值日收盘价**算（= 成交日前收），所以重挂的卖单拿到的也是新价——不是首次挂单价。
2. **卖在买前**，且卖单回款当天可用。实盘到账时点由券商决定，所以回填时把
   "卖出成交时间"记下来——否则"资金不够"会被误记成策略问题。
3. **偏差按 bps 记，不按元**：单笔金额差一个量级，元数没法平均。符号统一成
   **正数 = 对我不利**（买得比限价高、卖得比限价低都为正）。但要注意：**限价单不会
   成交得比限价更差**，所以卖出侧的负 bps 是常态（开盘价越过限价时按开盘价成交），
   正 bps 只可能来自改价、追价或重挂到新前收——这一列读的是**纪律**，不是滑点。

产物是一对同名文件：`logs/paper/follow_<净值日>.md` 给人打印照挂，
`logs/paper/follow_<净值日>.json` 是回填位，只填五个字段
（`fill_day` / `fill_price` / `fill_qty` / `fee` / `note`），`--compare` 读它出三个读数，
并与纸面账本同一批委托的成交逐笔对照。`fill_day` 不是多余的：卖单重挂会在
T+2 甚至更晚成交，那一天的价格变动是**延迟成本**，与执行滑点混在一起就分不开。

用法：
    py.cmd tools/follow_sheet.py                       # 净值日当晚出表
    py.cmd tools/follow_sheet.py --out-dir logs/paper
    py.cmd tools/follow_sheet.py --compare logs/paper/follow_2026-11-24.json

退出码：0 = 正常（0 张也算正常）；2 = 账本读不到。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import load_settings                       # noqa: E402
from tools import order_ticket, paper_step                    # noqa: E402

DEFAULT_CONFIG = "data_store/paper.yaml"
DEFAULT_OUT = Path("logs") / "paper"
SIDE_LABEL = {"SELL": "卖出", "BUY": "买入"}
# 券商的最低价保底：5 元。20.5 的成本台账要求记“触发最低收费的次数与占比”。
MIN_COMMISSION = 5.0
HEADER_RULE = (
    "挂单时间：T+1 **09:15～09:20 集合竞价内挂入**（这段可撤，09:20 之后不可撤）。"
    "引擎在\"开盘价已越过限价\"时按**开盘价**成交，那正是集合竞价的清算价；"
    "09:25 之后才挂，只剩\"盘中回到限价\"一条路，成交价与纸面盘会系统性分叉。\n"
    "- 限价 = **净值日收盘价**（= 成交日前收），照抄。到券商端对一眼客户端显示的\"昨收\"："
    "两者不一致就是次日除权除息（前收是除权参考价，差一个分红/送股比例），**以客户端为准**。\n"
    "- **卖单当天不成交**：原单次日重试，限价跟着新前收走（7.7.4 / `_limit_reference`）。"
    "次日晚上重跑本工具拿新价，**不要抱着旧单不动**。\n"
    "- **买单当天不成交**：撤单，由当天的候选重排，不是原地等。\n"
    "- 卖单先挂完再挂买单——回测里卖单先撮合、回款当天可用。")


def sheet_rows(ticket: Mapping) -> list[dict]:
    """把 `order_ticket.build_ticket` 的行压成表要的字段。

    只保留这一页要用的：序号在渲染时按序给，不在这里编号——写死编号会在有人删掉
    一行之后与券商委托号错位，而回填时靠的是代码与方向，不是序号。
    """
    return [{
        "side": str(line["side"]).upper(),
        "code": str(line["code"]),
        "qty": int(line["qty"]),
        "limit": float(line["limit"]),
        "amount": float(line["amount"]),
        "fee": float(line["fee"]),
        "reason": str(line.get("reason") or ""),
    } for line in ticket["lines"]]


def skeleton(rows: Sequence[Mapping], day: str) -> dict:
    """回填骨架。四个空字段单独留出来，是为了让人只填这四个，别去动其余。"""
    return {
        "day": day,
        "note": "只填 fill_day / fill_price / fill_qty / fee / note。没成交就把成交三项留空。",
        "lines": [{
            "code": row["code"], "side": row["side"], "qty": row["qty"],
            "limit": row["limit"], "reason": row["reason"],
            "fill_day": None, "fill_price": None, "fill_qty": None, "fee": None,
            "note": "",
        } for row in rows],
    }


def render_sheet(rows: Sequence[Mapping], ticket: Mapping, equity: Mapping,
                 book: str, config_name: str, database: Path) -> list[str]:
    """一页纸。列宽不收口，宁可宽一点，也不要在券商界面里看串行。"""
    out = [f"# 跟单核对表：{equity['day']} 的清单 → 次日挂单",
           "",
           f"- 账本：{book}（配置 {config_name}）　数据库：`{database}`",
           f"- 净值日 {equity['day']}　总资产 {float(equity['total_value']):,.2f}"
           f"　现金 {float(equity['cash']):,.2f}"
           f"　累计 {float(equity['cumulative_return']):+.2%}",
           f"- {HEADER_RULE}",
           ""]
    if not rows:
        out += ["## 今天没有要挂的单",
                "",
                "0 张不是异常：非调仓日、也没有触发离场。年换手 42.7 笔，平均每 6 个交易日一张。",
                "**这一页留着空，不要为了'有点事做'自己去挑票。**", ""]
        return out

    out += [f"## 委托 {len(rows)} 张（卖 {ticket['sells']} / 买 {ticket['buys']}）",
            "",
            "| # | 方向 | 代码 | 股数 | 限价 | 参考金额 | 券商委托号 | 成交日 | 成交价 | 成交股数 | 未成交原因 |",
            "|---:|---|---|---:|---:|---:|---|---:|---:|---|"]
    for index, row in enumerate(rows, start=1):
        out.append(f"| {index} | {SIDE_LABEL.get(row['side'], row['side'])} | {row['code']} "
                   f"| {row['qty']:,} | {row['limit']:.2f} | {row['amount']:,.2f} "
                   f"|  |  |  |  |  |")
    out.append("")

    verdict = "够" if ticket["shortfall"] <= 0 else f"缺口 {ticket['shortfall']:,.2f}"
    out += [f"卖出回款 {ticket['proceeds']:,.2f} + 期初现金 {ticket['cash']:,.2f} = "
            f"{ticket['available']:,.2f}　买入需求 {ticket['needed']:,.2f}　[{verdict}]",
            ""]
    flagged = [(row["code"], row["reason"]) for row in rows if row["reason"]]
    if flagged:
        out += ["离场理由（挂单时看一眼，防止挂错方向）：", ""]
        out += [f"- {code}：{reason}" for code, reason in flagged]
        out.append("")

    out += ["## 挂单前 30 秒自检",
            "",
            "1. 限价与上表逐位一致（差一分钱就是另一条策略）。",
            "2. 卖单先挂、全部挂完后才挂买单。",
            "3. 卖出数量 ≤ 可卖数量（T+1 才到账的那部分不算）。",
            "4. 买单金额合计 + 费用 ≤ 期初现金 + 已成交卖单回款。",
            "5. 委托号抄回上表——收盘后对成交回报时，委托号比代码好找。",
            "",
            "## 收盘后 5 分钟回填",
            "",
            "只改同目录的 `follow_<净值日>.json` 里四个字段，然后跑一次 `--compare`：",
            "",
            "```",
            f"py.cmd tools/follow_sheet.py --compare logs/paper/follow_{equity['day']}.json",
            "```",
            "",
            "三个读数进成本台账（20.5）：**成交率与未成交原因**、**价差 bps**、"
            "**实际费率与最低佣金笔数**。它们就是出口条件①缺的那部分数据。",
            ""]
    return out


def _status(fill_qty: int, qty: int) -> str:
    if fill_qty <= 0:
        return "未成交"
    return "全额" if fill_qty >= qty else "部分"


def _bps(side: str, limit: float, fill: float) -> float:
    """价差，单位 bps，**正数 = 对我不利**。买贵了、卖便宜了都是正。"""
    if limit <= 0:
        return 0.0
    edge = (fill - limit) if side == "BUY" else (limit - fill)
    return edge / limit * 10_000


def compare(records: Mapping, paper: Sequence[Mapping] | None = None,
            first_day: str | None = None) -> dict:
    """纯函数：回填记录 → 三个读数 + 与纸面盘的逐笔对照。

    `paper` 是纸面账本里同一批委托的成交（code / side / price / qty / fee），
    没有就只出实盘读数。按 (代码, 方向) 配，不按序号配——序号会错位，代码不会。

    `first_day` 是**首次试撮日**（T 之后的第一个交易日，T 是晚上出清单的，
    不可能有成交）。不传就退回“本批最早成交日”：有一笔正常成交时这个退路是对的，
    “全批都延后”时会漏掉，所以 CLI 会把账本里的真实日期传进来。拿 T 直接比是错的——
    那样每一笔正常的 T+1 成交都会被标成延迟。
    """
    lines = []
    for item in records.get("lines", []):
        side = str(item.get("side", "")).upper()
        code = str(item.get("code", ""))
        qty = int(item.get("qty") or 0)
        limit = float(item.get("limit") or 0.0)
        fill_qty = int(item.get("fill_qty") or 0)
        fill_price = float(item["fill_price"]) if item.get("fill_price") else 0.0
        fee = float(item["fee"]) if item.get("fee") is not None else 0.0
        lines.append({
            "code": code, "side": side, "qty": qty, "limit": limit,
            "fill_qty": fill_qty, "fill_price": fill_price, "fee": fee,
            "fill_day": str(item.get("fill_day") or ""),
            "note": str(item.get("note") or ""),
            "status": _status(fill_qty, qty),
            "bps": _bps(side, limit, fill_price) if fill_qty > 0 else None,
        })

    filled = [line for line in lines if line["fill_qty"] > 0]
    by_side = {}
    for side in ("SELL", "BUY"):
        rows = [line for line in filled if line["side"] == side]
        weight = sum(line["fill_price"] * line["fill_qty"] for line in rows)
        edge = sum(line["bps"] * line["fill_price"] * line["fill_qty"] for line in rows)
        by_side[side] = {
            "n": len(rows),
            "bps": round(edge / weight, 1) if weight > 0 else None,
        }

    turnover = sum(line["fill_price"] * line["fill_qty"] for line in filled)
    fees = sum(line["fee"] for line in filled)
    # 地板是**恰好等于 5.00**，不是“≥ 5”。反了的话每一笔都会被算成触地板，
    # 而“触地板的占比”就没法看了——大单本来每笔都大于 5 元。
    min_hits = sum(1 for line in filled
                   if abs(line["fee"] - MIN_COMMISSION) <= 0.01)

    pair = None
    if paper:
        book = {(str(row["code"]), str(row["side"]).upper()): row for row in paper}
        pairs = []
        for line in lines:
            ref = book.get((line["code"], line["side"]))
            pairs.append({
                "code": line["code"], "side": line["side"],
                "paper_price": float(ref["price"]) if ref else None,
                "paper_qty": int(ref["qty"]) if ref else 0,
                "real_price": line["fill_price"] if line["fill_qty"] else None,
                "real_qty": line["fill_qty"],
                "gap_bps": (round(_bps(line["side"], float(ref["price"]),
                                       line["fill_price"]), 1)
                            if ref and line["fill_qty"] else None),
            })
        pair = {
            "lines": pairs,
            "paper_filled": sum(1 for row in pairs if row["paper_qty"] > 0),
            "real_filled": sum(1 for row in pairs if row["real_qty"] > 0),
            "paper_total": sum(row["paper_qty"] for row in pairs),
            "real_total": sum(row["real_qty"] for row in pairs),
        }

    base = str(first_day or "")
    if not base:
        base = min((line["fill_day"] for line in filled if line["fill_day"]), default="")
    delayed = [line for line in filled
               if line["fill_day"] and base and line["fill_day"] > base]

    return {
        "day": records.get("day", ""),
        "lines": lines,
        "n": len(lines),
        "filled": len(filled),
        "full": sum(1 for line in lines if line["status"] == "全额"),
        "partial": sum(1 for line in lines if line["status"] == "部分"),
        "missed": sum(1 for line in lines if line["status"] == "未成交"),
        "first_day": base,
        "delayed": delayed,
        "by_side": by_side,
        "fee_rate": round(fees / turnover, 5) if turnover > 0 else None,
        "turnover": round(turnover, 2),
        "fees": round(fees, 2),
        "min_commission_hits": min_hits,
        "pair": pair,
    }


def render_compare(result: Mapping) -> list[str]:
    n = result["n"]
    if n == 0:
        return ["核对：这份回填里没有委托行。"]
    out = [f"跟单核对：{result['day']} 的清单（{n} 张）",
           f"  成交 {result['filled']}/{n} = {result['filled'] / n:.0%}"
           f"　（全额 {result['full']} / 部分 {result['partial']}"
           f" / 未成交 {result['missed']}）"]
    missed = [line for line in result["lines"] if line["status"] == "未成交"]
    if missed:
        out.append("  未成交：" + "、".join(
            f"{line['code']} {SIDE_LABEL.get(line['side'], line['side'])}"
            + (f"（{line['note']}）" if line["note"] else "（未填原因）")
            for line in missed))
    if result["delayed"]:
        out.append("  延迟成交（次日重挂）：" + "、".join(
            f"{line['code']} {line['fill_day']}（对挂单价 {line['bps']:+.0f} bps）"
            for line in result["delayed"]))
        out.append("    这几笔的 bps 含**延迟成本**（挂单日到成交日的价格变动），"
                   "不是执行滑点；分不开放进成本台账会把一个可以修的问题记成市场问题。")
    for side in ("SELL", "BUY"):
        info = result["by_side"][side]
        if info["n"] == 0:
            continue
        if info["bps"] is not None:
            verdict = "不利" if info["bps"] > 0 else "有利"
            out.append(f"  价差 {SIDE_LABEL[side]} {info['bps']:+.1f} bps（对挂单价，"
                       f"{info['n']} 笔，正数=不利，本次{verdict}）")
    if result["filled"]:
        out.append("    限价单不会成交得比限价更差——卖单的负 bps 是开盘价本就高于限价"
                   "（集合竞价把清算价给到你），不是执行得好；正 bps 只可能来自改价、"
                   "追价或重挂到新前收。这一列读的是纪律，不是滑点。")
    if result["fee_rate"] is not None:
        out.append(f"  费率 {result['fee_rate']:.3%}（成交 {result['turnover']:,.2f} 元，"
                   f"费用 {result['fees']:,.2f} 元）")
        out.append(f"  触最低佣金 {result['min_commission_hits']} 笔 / "
                   f"{result['filled']} 笔成交")
    pair = result.get("pair")
    if pair:
        out.append(f"  纸面盘对照：纸面 {pair['paper_filled']} 笔成交 / "
                   f"实盘 {pair['real_filled']} 笔；股数 纸面 {pair['paper_total']:,} / "
                   f"实盘 {pair['real_total']:,}")
        for row in pair["lines"]:
            if row["gap_bps"] is None:
                continue
            out.append(f"    {row['code']} {SIDE_LABEL.get(row['side'], row['side'])}"
                       f"　纸面 {row['paper_price']:.2f} → 实盘 {row['real_price']:.2f}"
                       f"　{row['gap_bps']:+.1f} bps")
    out.append("")
    out.append("  记进成本台账（20.5）：成交率与未成交原因分布、价差 bps、"
               "实际费率与最低佣金笔数。")
    return out


def paper_fills(conn: sqlite3.Connection, day: str, account_id: int) -> list[dict]:
    """纸面账本里"净值日 T 生成的委托"在 T+1 的成交。

    按 `(date(created_at) = T)` 取委托、再按 `order_id` 取成交，不用日历算 T+1：
    节假日与停牌在日历上说不清，在 `created_at` 上说不清不了。
    """
    rows = conn.execute(
        "SELECT t.code, t.side, t.price, t.qty, t.fee FROM orders o "
        "JOIN trades t ON t.order_id = o.id "
        "WHERE o.account_id = ? AND date(o.created_at) = ?", (account_id, day)).fetchall()
    keys = ("code", "side", "price", "qty", "fee")
    return [dict(zip(keys, row)) for row in rows]


def first_fill_day(conn: sqlite3.Connection, day: str, account_id: int) -> str:
    """首次试撮日 = 净值日之后账本里的第一个交易日。

    不从日历推：节假日与停牌在日历上说不清，`daily_equity` 里有的那一天才是真的
    跑过的那一天。取不到（T+1 的台账还没落）就返回空串，让 `compare` 走退路。
    """
    row = conn.execute(
        "SELECT MIN(trade_date) FROM daily_equity WHERE account_id = ? AND trade_date > ?",
        (account_id, day)).fetchone()
    return str(row[0]) if row and row[0] else ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跟单核对表（只读账本）")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"纸面盘配置，缺省 {DEFAULT_CONFIG}")
    parser.add_argument("--db", default=None, help="账本路径，缺省取配置里的")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT),
                        help=f"表与回填骨架写到哪，缺省 {DEFAULT_OUT}")
    parser.add_argument("--compare", default=None,
                        help="读一份回填好的 follow_<日期>.json，出三个读数")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    database = Path(args.db or settings.paths.database).expanduser()
    database = database if database.is_absolute() else Path.cwd() / database

    if args.compare:
        path = Path(args.compare)
        if not path.exists():
            print(f"[失败] 读不到回填文件 {path}")
            return 2
        records = json.loads(path.read_text(encoding="utf-8"))
        paper: list[dict] = []
        base = ""
        if database.exists():
            conn = order_ticket.open_readonly(database)
            try:
                equity = order_ticket.latest_equity(conn)
                account_id = int(equity["account_id"]) if equity else 0
                paper = paper_fills(conn, str(records.get("day", "")), account_id)
                base = first_fill_day(conn, str(records.get("day", "")), account_id)
            finally:
                conn.close()
        print("\n".join(render_compare(compare(records, paper or None, first_day=base or None))))
        return 0

    if not database.exists():
        print(f"[失败] 读不到账本 {database}")
        return 2

    conn = order_ticket.open_readonly(database)
    try:
        equity = order_ticket.latest_equity(conn)
        if equity is None:
            print(f"[失败] {database} 里没有净值行——账本还没跑过")
            return 2
        account_id = int(equity["account_id"])
        orders = order_ticket.pending_orders(conn, account_id)
        positions = order_ticket.positions_of(conn, account_id)
    finally:
        conn.close()

    cost = settings.cost
    fee_of = (lambda side, amount: cost.buy_fee(amount) if side == "BUY"
              else cost.sell_fee(amount))
    ticket = order_ticket.build_ticket(
        orders, positions, equity, fee_of,
        closes=order_ticket.latest_closes(
            settings.paths.raw_cache, str(equity["day"]),
            [str(order["code"]) for order in orders]))
    rows = sheet_rows(ticket)
    book = paper_step.book_name(settings)
    text = "\n".join(render_sheet(rows, ticket, equity, book,
                                  Path(args.config).name, database))
    print(text)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    day = str(equity["day"])
    md, js = out_dir / f"follow_{day}.md", out_dir / f"follow_{day}.json"
    md.write_text(text + "\n", encoding="utf-8")
    js.write_text(json.dumps(skeleton(rows, day), ensure_ascii=False, indent=2) + "\n",
                  encoding="utf-8")
    print(f"\n  （已写入 {md} 与回填骨架 {js.name}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
