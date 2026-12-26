# Copyright https://aquantai.hongsu.top/

"""`tools/order_ticket.py` 的三条守卫：撮合顺序、资金校验、以及"看起来能挂其实挂不进去"。

为什么值得测：这一页纸是**人手照着往券商里敲**的东西。它错了不会报错，只会让你按一个
错的顺序、或一个不存在的持仓去挂单——纸面盘的自检抓不到这类错，因为账本本身是对的。

三条口径：
1. 卖在买前（回测里卖单先撮合、回款当天可用）；
2. 资金校验要把卖单回款算进"可用"，否则每次调仓都会误报缺口；
3. 可卖不足、单笔费用占比异常，必须在纸面上就标出来，而不是等成交回报来纠正。
"""
from __future__ import annotations

from tools import order_ticket

EQUITY = {"day": "2026-11-16", "account_id": 1, "cash": 1_000.0,
          "market_value": 0.0, "total_value": 1_000.0, "cumulative_return": 0.0}
POSITIONS = {"300210": {"code": "300210", "qty": 1_600, "sellable_qty": 1_600,
                        "avg_cost": 6.0, "last_price": 6.26, "market_value": 10_016.0}}


def fee_of(side: str, amount: float) -> float:      # noqa: ARG001 - 只按额算，够用
    return round(max(5.0, amount * 0.0003), 2)


def render(ticket, equity=EQUITY):
    return order_ticket.render(ticket, equity, "测试账本", "paper.yaml", "x.db")


def test_sells_are_printed_before_buys():
    """输入顺序是买在前，印出来必须是卖在前——挂单顺序跟着回测走。"""
    orders = [
        {"code": "301378", "side": "BUY", "qty": 300, "price": 42.44, "reason": "排名 1"},
        {"code": "300210", "side": "SELL", "qty": 100, "price": 6.26, "reason": "跌出缓冲区"},
    ]
    lines = render(order_ticket.build_ticket(orders, POSITIONS, EQUITY, fee_of))
    body = [line for line in lines if line.startswith("  1)") or line.startswith("  2)")]
    assert body[0].startswith("  1) 卖出 300210")
    assert body[1].startswith("  2) 买入 301378")


def test_sell_proceeds_count_as_available_cash():
    """卖单回款 + 期初现金 ≥ 买入需求 才算够。只拿期初现金比，每次调仓都会误报缺口。"""
    orders = [
        {"code": "300210", "side": "SELL", "qty": 100, "price": 10.0, "reason": ""},
        {"code": "301378", "side": "BUY", "qty": 150, "price": 10.0, "reason": ""},
    ]
    ticket = order_ticket.build_ticket(orders, {}, EQUITY, lambda side, amount: 0.0)
    assert ticket["proceeds"] == 1_000.0
    assert ticket["needed"] == 1_500.0
    assert ticket["available"] == 2_000.0
    assert ticket["shortfall"] == 0.0

    short = order_ticket.build_ticket(
        [{"code": "301378", "side": "BUY", "qty": 500, "price": 10.0, "reason": ""}],
        {}, EQUITY, lambda side, amount: 0.0)
    assert short["shortfall"] == 4_000.0
    assert any("缺口 4,000.00" in line for line in render(short))


def test_selling_more_than_sellable_is_flagged():
    orders = [{"code": "300210", "side": "SELL", "qty": 1_700, "price": 6.26, "reason": ""}]
    lines = render(order_ticket.build_ticket(orders, POSITIONS, EQUITY, fee_of))
    assert any("可卖不足" in line for line in lines)


def test_selling_a_code_not_in_positions_is_flagged():
    orders = [{"code": "999999", "side": "SELL", "qty": 100, "price": 6.26, "reason": ""}]
    lines = render(order_ticket.build_ticket(orders, POSITIONS, EQUITY, fee_of))
    assert any("账本里没有这只持仓" in line for line in lines)


def test_min_commission_on_a_tiny_order_is_called_out():
    """626 元的单笔，5 元地板就是 0.85%——上线时这类单必须看得见。"""
    orders = [{"code": "300210", "side": "SELL", "qty": 100, "price": 6.26, "reason": ""}]
    lines = render(order_ticket.build_ticket(orders, POSITIONS, EQUITY, fee_of))
    assert any("最低佣金 5 元就是这个形状" in line for line in lines)


def test_a_normal_sized_order_is_not_nagged():
    orders = [{"code": "301378", "side": "BUY", "qty": 300, "price": 42.44, "reason": ""}]
    lines = render(order_ticket.build_ticket(orders, POSITIONS, EQUITY, fee_of))
    assert not any("最低佣金 5 元就是这个形状" in line for line in lines)


def test_empty_ticket_says_so_and_does_not_pretend_to_be_an_error():
    lines = render(order_ticket.build_ticket([], POSITIONS, EQUITY, fee_of))
    assert any("委托：0 张" in line for line in lines)
    assert any("这不是异常" in line for line in lines)


def test_a_retried_sell_prints_the_new_reference_close():
    """卖单次日重挂时限价跟着新前收走。2026-10-27 的 603558 挂 12.29、未成交、
    10-29 在 11.82 成交——印 12.29 就是印了一张永远等不到的价。"""
    orders = [{"code": "603558", "side": "SELL", "qty": 800, "price": 12.29,
               "reason": "跌出缓冲区", "created_at": "2026-10-27 19:34:00"}]
    ticket = order_ticket.build_ticket(orders, {}, EQUITY, lambda side, amount: 0.0,
                                      closes={"603558": 11.82})
    line = ticket["lines"][0]
    assert line["limit"] == 11.82
    assert line["amount"] == round(800 * 11.82, 2)
    text = "\n".join(render(ticket))
    assert "重挂：原挂单价 12.29，按最新前收 11.82 挂" in text


def test_a_retry_without_a_reference_close_is_flagged_not_guessed():
    """取不到当日前收时，不能拿旧挂单价冒充有限价——那一天的价格已经变了。"""
    orders = [{"code": "603558", "side": "SELL", "qty": 800, "price": 12.29,
               "reason": "", "created_at": "2026-10-27 19:34:00"}]
    ticket = order_ticket.build_ticket(orders, {}, EQUITY, lambda side, amount: 0.0)
    text = "\n".join(render(ticket))
    assert "取不到净值日收盘价" in text
    assert "不要照它挂" in text
