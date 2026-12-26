# Copyright https://aquantai.hongsu.top/

"""`tools/follow_sheet.py` 的五条守卫：限价照抄、符号方向、加权口径、配对方式、空表不编单。

为什么值得测：这张表是**照着手打进券商**的第二道手。错了不会报错，只会让你按一个
被抬高的价挂单、或者把"买贵了"记成"买便宜了"——而这三个读数正是 20.6 出口条件①
（实测成本校准）唯一的真数据来源，符号一错，台账就反了。
"""
from __future__ import annotations

import sqlite3

from tools import follow_sheet, order_ticket

EQUITY = {"day": "2026-11-24", "account_id": 1, "cash": 19_368.16,
          "market_value": 45_940.0, "total_value": 65_308.16,
          "cumulative_return": 0.3062}
POSITIONS = {"300210": {"code": "300210", "qty": 1_600, "sellable_qty": 1_600,
                        "avg_cost": 7.343, "last_price": 5.52, "market_value": 8_832.0}}


def fee_of(side: str, amount: float) -> float:      # noqa: ARG001 - 只按额算，够用
    return round(max(5.0, amount * 0.0003), 2)


def ticket_of(orders):
    return order_ticket.build_ticket(orders, POSITIONS, EQUITY, fee_of)


def sheet(orders):
    ticket = ticket_of(orders)
    return follow_sheet.render_sheet(follow_sheet.sheet_rows(ticket), ticket,
                                     EQUITY, "测试账本", "paper.yaml", "x.db")


def record(lines, day="2026-11-24"):
    return {"day": day, "lines": lines}


def line(code, side, qty, limit, fill_price=None, fill_qty=None, fee=None,
         note="", fill_day=None):
    return {"code": code, "side": side, "qty": qty, "limit": limit,
            "fill_price": fill_price, "fill_qty": fill_qty, "fee": fee,
            "note": note, "fill_day": fill_day}


def test_the_table_keeps_the_ticket_order_and_copies_the_limit_verbatim():
    """输入买在前，表里必须卖在前；限价一位不改——抬价换成交就不是这条策略（10.3a）。"""
    body = [row for row in sheet([
        {"code": "301378", "side": "BUY", "qty": 300, "price": 42.44, "reason": "排名 1"},
        {"code": "300210", "side": "SELL", "qty": 1_600, "price": 5.52, "reason": "时间止损"},
    ]) if row.startswith("| 1 |") or row.startswith("| 2 |")]
    assert "卖出" in body[0] and "300210" in body[0] and "5.52" in body[0]
    assert "买入" in body[1] and "301378" in body[1] and "42.44" in body[1]


def test_an_empty_ticket_does_not_pretend_to_be_work():
    """0 张是最常见的形态（年换手 42.7 笔）。表要把"别自己挑票"说在前头。"""
    text = "\n".join(sheet([]))
    assert "今天没有要挂的单" in text
    assert "不要为了'有点事做'自己去挑票" in text


def test_the_skeleton_only_exposes_the_four_fields_to_fill():
    rows = follow_sheet.sheet_rows(ticket_of(
        [{"code": "300210", "side": "SELL", "qty": 1_600, "price": 5.52, "reason": ""}]))
    skeleton = follow_sheet.skeleton(rows, "2026-11-24")
    item = skeleton["lines"][0]
    assert (item["fill_price"], item["fill_qty"], item["fee"], item["note"]) == \
        (None, None, None, "")
    assert item["limit"] == 5.52 and item["qty"] == 1_600


def test_filling_at_the_limit_is_zero_slippage():
    result = follow_sheet.compare(record([
        line("300210", "SELL", 1_600, 5.52, 5.52, 1_600, 5.22),
        line("301378", "BUY", 300, 42.44, 42.44, 300, 5.0),
    ]))
    assert result["full"] == 2 and result["filled"] == 2
    assert result["by_side"]["SELL"]["bps"] == 0.0
    assert result["by_side"]["BUY"]["bps"] == 0.0


def test_buying_above_and_selling_below_are_both_positive():
    """符号统一成"正数=对我不利"。买贵了、卖便宜了都是正，否则台账会把两头的成本相消。"""
    buy = follow_sheet.compare(record([line("301378", "BUY", 300, 40.00, 40.04, 300, 5.0)]))
    sell = follow_sheet.compare(record([line("300210", "SELL", 1_600, 5.00, 4.99, 1_600, 5.0)]))
    assert buy["by_side"]["BUY"]["bps"] == 10.0        # 40.04 / 40.00 - 1 = 10 bps
    assert sell["by_side"]["SELL"]["bps"] == 20.0      # 5.00 → 4.99 = 20 bps


def test_partial_and_missed_lines_are_counted_separately():
    result = follow_sheet.compare(record([
        line("300210", "SELL", 1_600, 5.52, 5.52, 1_600, 5.22),
        line("301237", "SELL", 300, 25.88, 25.88, 100, 5.0, note="跌停，只成交部分"),
        line("301276", "SELL", 600, 14.31, None, None, None, note="限价未触及"),
    ]))
    assert (result["full"], result["partial"], result["missed"]) == (1, 1, 1)
    assert result["filled"] == 2 and result["n"] == 3


def test_fee_rate_and_minimum_commission_hits_are_reported():
    """5 元地板出现在小单上是常态（8.2 的 5,333 元下限），20.5 要求记次数与占比。

    大单的费是 8,832 × (0.03% 佣金 + 0.05% 印花) = 7.07，没有触地板；小单 777 元的
    行费 5.00 就是地板——**只有后者计入笔数**，把两者算成一个数就失去了意义。
    """
    result = follow_sheet.compare(record([
        line("300210", "SELL", 1_600, 5.52, 5.52, 1_600, 7.07),
        line("301237", "SELL", 300, 25.88, 25.88, 300, 5.0),
    ]))
    assert result["min_commission_hits"] == 1
    assert result["turnover"] == round(1_600 * 5.52 + 300 * 25.88, 2)
    # 12.07 / 16,596 = 0.073%。真正的费率不到回测假设的 0.30% 的一半，
    # 这笔差价就是 20.3.3 要拿去替换假设的东西，所以必须原样算出来。
    assert abs(result["fee_rate"] - 12.07 / 16_596) < 1e-5


def test_slippage_is_weighted_by_amount_not_averaged_over_lines():
    """一笔 8,832 元 0 bps + 一笔 88 元 1000 bps，加权后应接近 10 bps，不是 500 bps。"""
    result = follow_sheet.compare(record([
        line("300210", "SELL", 1_600, 5.52, 5.52, 1_600, 5.22),
        line("000001", "SELL", 100, 1.00, 0.90, 100, 5.0),
    ]))
    bps = result["by_side"]["SELL"]["bps"]
    assert 8.0 < bps < 20.0, bps


def test_paper_side_pairs_by_code_and_side_not_by_row_order():
    """纸面账本的成交顺序与清单不同（它按撮合先后），配对必须按 (代码, 方向)。"""
    real = record([
        line("300210", "SELL", 1_600, 5.52, 5.50, 1_600, 5.22),
        line("301378", "BUY", 300, 42.44, 42.60, 300, 5.0),
    ])
    paper = [{"code": "301378", "side": "BUY", "price": 42.44, "qty": 300, "fee": 5.0},
             {"code": "300210", "side": "SELL", "price": 5.52, "qty": 1_600, "fee": 5.22}]
    result = follow_sheet.compare(real, paper)
    gaps = {(row["code"], row["side"]): row["gap_bps"] for row in result["pair"]["lines"]}
    assert gaps[("301378", "BUY")] > 0          # 42.60 比纸面 42.44 贵 → 不利
    assert gaps[("300210", "SELL")] > 0         # 5.50 比纸面 5.52 便宜 → 不利


def test_unfilled_lines_are_named_with_their_reason():
    text = "\n".join(follow_sheet.render_compare(follow_sheet.compare(record([
        line("301276", "SELL", 600, 14.31, None, None, None, note="限价未触及"),
        line("301237", "SELL", 300, 25.88, None, None, None),
    ]))))
    assert "未成交" in text
    assert "301276" in text and "限价未触及" in text
    assert "（未填原因）" in text


def test_an_empty_backfill_is_not_reported_as_success():
    assert "没有委托行" in "\n".join(
        follow_sheet.render_compare(follow_sheet.compare(record([]))))


def test_paper_fills_are_read_by_order_date_not_by_calendar_guess():
    """纸面盘那边按 `date(created_at) = 净值日` 取委托、按 `order_id` 取成交。

    为什么不用“加一个交易日”猜：节假日与停牌在日历上说不清，在 `created_at`
    上说清不了。一张委托的所有成交都挂在同一个 `order_id` 上，这是账本自己的事实。
    """
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE orders (id TEXT, account_id INT, created_at TEXT);"
        "CREATE TABLE trades (id TEXT, order_id TEXT, code TEXT, side TEXT,"
        "                     price REAL, qty INT, fee REAL, traded_at TEXT);")
    conn.executemany("INSERT INTO orders VALUES (?,?,?)", [
        ("o1", 1, "2026-11-24 19:34:00"),
        ("o2", 1, "2026-11-24 19:34:01"),
        ("o3", 1, "2026-11-20 19:34:00"),
    ])
    conn.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)", [
        ("t1", "o1", "300210", "SELL", 5.52, 1_600, 7.07, "2026-11-25 09:30:00"),
        ("t2", "o2", "301378", "BUY", 42.44, 300, 5.0, "2026-11-25 09:30:00"),
        ("t3", "o3", "600860", "SELL", 7.57, 1_500, 7.07, "2026-11-23 09:30:00"),
    ])
    fills = follow_sheet.paper_fills(conn, "2026-11-24", 1)
    conn.close()
    assert sorted(row["code"] for row in fills) == ["300210", "301378"]
    assert {row["side"] for row in fills} == {"SELL", "BUY"}


def test_a_retried_sell_reports_delay_cost_separately():
    """卖单次日重挂的成交价差里混着**延迟成本**。与执行滑点分开，否则台账会
    把一个能修的执行问题（重挂没跟上新前收）记成市场问题。"""
    result = follow_sheet.compare(record([
        line("603558", "SELL", 800, 12.29, 11.82, 800, 5.0, fill_day="2026-11-26"),
        line("600860", "SELL", 1_500, 7.57, 7.57, 1_500, 5.0, fill_day="2026-11-24"),
    ]))
    assert [row["code"] for row in result["delayed"]] == ["603558"]
    text = "\n".join(follow_sheet.render_compare(result))
    assert "延迟成交" in text and "603558" in text
    assert "不是执行滑点" in text


def test_a_normal_next_day_fill_is_not_called_delayed():
    """清单是 T 日晚上出的，正常成交就在 T+1；拿 T 去比会把每一笔都标成延迟。"""
    result = follow_sheet.compare(record([
        line("300210", "SELL", 1_600, 5.52, 5.52, 1_600, 7.07, fill_day="2026-11-25"),
    ]), first_day="2026-11-25")
    assert result["delayed"] == []


def test_delay_is_measured_from_the_first_attempt_day_not_the_sheet_day():
    """首次试撮日是 T+1，不是 T。延后一天成交的两个数只差一天，必须分得开。"""
    result = follow_sheet.compare(record([
        line("300210", "SELL", 1_600, 5.52, 5.52, 1_600, 7.07, fill_day="2026-11-25"),
        line("603558", "SELL", 800, 12.29, 11.82, 800, 5.0, fill_day="2026-11-26"),
    ]), first_day="2026-11-25")
    assert [row["code"] for row in result["delayed"]] == ["603558"]


def test_the_first_attempt_day_comes_from_the_ledger_not_the_calendar():
    """日历停牌、节假日说不清；`daily_equity` 里净值日之后的第一行才是真试撮日。"""
    conn = sqlite3.connect(":memory:")
    conn.executescript("CREATE TABLE daily_equity (trade_date TEXT, account_id INT);")
    conn.executemany("INSERT INTO daily_equity VALUES (?,?)", [
        ("2026-11-24", 1), ("2026-11-27", 1), ("2026-11-24", 2)])
    assert follow_sheet.first_fill_day(conn, "2026-11-24", 1) == "2026-11-27"
    assert follow_sheet.first_fill_day(conn, "2026-11-27", 1) == ""
    conn.close()


def test_the_sheet_tells_you_to_join_the_opening_auction():
    """要在 09:15～09:20 集合竞价里挂进去：引擎按开盘价成交的那一支只有竞价给得到。

    09:25 之后才挂就只剩“盘中回到限价”一条路——2026-10-27 那批的 605028 是按开盘价
    21.52 成交的（限价 21.31），换成盘中挂，同样的行情只会成交在 21.31。
    """
    text = "\n".join(sheet([
        {"code": "300210", "side": "SELL", "qty": 1_600, "price": 5.52, "reason": ""}]))
    assert "09:15" in text and "集合竞价" in text and "不可撤" in text
    assert "以客户端为准" in text          # 除权日交易所前收 ≠ 净值日收盘


def test_a_favourable_sell_is_reported_as_mechanism_not_skill():
    """成交价高于卖限价 = 集合竞价给的，不是执行得好；正 bps 才需要解释。"""
    result = follow_sheet.compare(record([
        line("605028", "SELL", 400, 21.31, 21.52, 400, 5.0, fill_day="2026-11-25"),
    ]), first_day="2026-11-25")
    assert result["by_side"]["SELL"]["bps"] < 0
    text = "\n".join(follow_sheet.render_compare(result))
    assert "不会成交得比限价更差" in text
    assert "不是执行得好" in text
