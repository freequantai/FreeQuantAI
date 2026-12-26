# Copyright https://aquantai.hongsu.top/

"""`data.realtime` 的字段口径与失败行为。

这些测试**不打网络**：载荷是 2026-11-17 实测拿到的那几行原文（88 段），按下标断言。
理由与整个项目一致——把"哪个下标是什么"钉死在测试里，改 parser 的人会立刻看到 diff。
"""
from __future__ import annotations

from datetime import datetime

import pytest


def _body(**fields) -> str:
    """按实测的 88 段造一行：`fields` 的键就是下标。"""
    parts = [""] * 88
    for key, value in fields.items():
        parts[int(key.lstrip("_"))] = str(value)
    return "~".join(parts)


def _payload(*lines: tuple[str, str]) -> str:
    return "".join(f'v_{symbol}="{body}";\n' for symbol, body in lines)


# 贵州茅台：涨停 1599.29 / 跌停 1308.51 是实测值，-1 的情况另测。
MAOTAI = _body(_1="贵州茅台", _2="600519", _3="1457.70", _4="1453.90", _5="1458.88",
               _6="35116", _30="20261117161443", _31="3.80", _32="0.26",
               _33="1461.60", _34="1437.71", _36="35116", _37="509459",
               _38="0.28", _39="22.18", _46="6.72", _47="1599.29", _48="1308.51",
               _51="1450.77")
# 停牌/退市样本：现价 0、成交量 0、涨跌 0，涨停跌停给 -1。
SUSPENDED = _body(_1="诺思兰德", _2="430047", _3="0.00", _4="8.17", _5="0.00",
                  _6="0", _30="20261117090000", _33="0.00", _34="0.00",
                  _36="0", _37="0.00", _38="0.00", _39="-35.67",
                  _46="9.68", _47="-1", _48="-1", _51="0.00")
# 指数：中证500，五档全 0（指数没有盘口）。
INDEX = _body(_1="中证500", _2="000905", _3="6283.01", _4="6297.18", _5="6252.19",
              _30="20261117161409", _31="-14.17", _32="-0.23", _33="6376.51",
              _34="6234.40", _36="125081151", _37="25933586", _38="1.12",
              _39="26.86", _46="0.00", _47="-1", _48="-1", _51="6291.82")


def test_the_payload_layout_is_the_one_measured():
    """下标 → 含义，逐条钉住。改 parser 的人会立刻看到这里红。"""
    from data import realtime

    quotes = realtime.parse_text(_payload(("sh600519", MAOTAI)))
    q = quotes["600519"]
    assert q.name == "贵州茅台"
    assert q.price == 1457.70
    assert q.prev_close == 1453.90
    assert q.open == 1458.88
    assert q.high == 1461.60 and q.low == 1437.71
    assert q.volume == 35116            # 手
    assert q.amount == 509459           # 万元
    assert q.turnover == 0.28
    assert q.pe == 22.18 and q.pb == 6.72
    assert q.limit_up == 1599.29 and q.limit_down == 1308.51
    assert q.avg == 1450.77
    assert q.change == 3.80 and q.change_pct == 0.26
    assert q.stamp == datetime(2026, 11, 17, 16, 14, 43)
    assert q.suspended is False
    assert q.mark == 1457.70


def test_a_suspended_stock_falls_back_to_prev_close_and_says_so():
    """停牌不能显示成"跌了 100%"，也不能让市值掉一整个仓位。"""
    from data import realtime

    q = realtime.parse_text(_payload(("bj430047", SUSPENDED)))["430047"]
    assert q.suspended is True
    assert q.mark == 8.17               # 是昨收，不是 0
    assert q.vs_prev_pct is None        # 也不给一个假的 -100%
    assert q.limit_up is None and q.limit_down is None   # -1 不是价格


def test_an_index_is_declared_not_guessed_because_codes_collide():
    """`000905` 既是中证 500 也是厦门港务，`000001` 既是上证指数也是平安银行。"""
    from data import realtime

    assert realtime.board_symbol("000905") == "sz000905"
    assert realtime.board_symbol("000905", index=True) == "sh000905"
    assert realtime.board_symbol("600519") == "sh600519"
    assert realtime.board_symbol("688981") == "sh688981"
    assert realtime.board_symbol("900901") == "sh900901"     # 沪 B
    assert realtime.board_symbol("300210") == "sz300210"
    assert realtime.board_symbol("000001") == "sz000001"
    assert realtime.board_symbol("200011") == "sz200011"     # 深 B
    assert realtime.board_symbol("430047") == "bj430047"
    assert realtime.board_symbol("830799") == "bj830799"
    assert realtime.board_symbol("920001") == "bj920001"

    quotes = realtime.parse_text(_payload(("sh000905", INDEX)))
    assert quotes["000905"].price == 6283.01
    assert quotes["000905"].change_pct == -0.23


def test_an_empty_body_is_a_code_that_does_not_exist():
    """不存在的代码回的是空串，不是一行 0——跳过它，别把 0 填进表里。"""
    from data import realtime

    text = 'v_sz999999="";\n' + _payload(("sh600519", MAOTAI))
    quotes = realtime.parse_text(text)
    assert list(quotes) == ["600519"]


def test_a_half_line_is_skipped_rather_than_filled_with_zeros():
    """字段不足 40 段的行不解析：宁可少一只，也不拿半行去填价格。"""
    from data import realtime

    text = 'v_sh600000="1~浦发银行~600000~10.00";\n' + _payload(("sh600519", MAOTAI))
    quotes = realtime.parse_text(text)
    assert "600000" not in quotes and "600519" in quotes


def test_a_big_list_is_split_into_requests_of_at_most_sixty():
    """一次最多 60 只（实测 120 也能回，但那是别人的公共服务，留一半余量）。"""
    from data import realtime

    seen: list[str] = []

    def fake_getter(query: str, timeout: float) -> str:
        seen.append(query)
        return ""

    codes = [f"{300000 + i:06d}" for i in range(130)]
    quotes, errors = realtime.fetch(codes, getter=fake_getter)
    assert len(seen) == 3
    assert max(len(q.split(",")) for q in seen) == 60
    assert quotes == {}
    # 一个都没回来是"没有回报"，不是"通道坏了"——这批 fake 没抛异常。
    assert errors and "130 只没有回报" in errors[0]


def test_one_failed_batch_does_not_blank_the_page():
    """一批掉了要给出一行警告，其它批照样显示。"""
    from data import realtime

    calls = {"n": 0}

    def flaky(query: str, timeout: float) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError("timed out")
        return f'v_sh600519="{MAOTAI}";'

    codes = [f"{300000 + i:06d}" for i in range(90)]
    quotes, errors = realtime.fetch(codes, getter=flaky)
    assert quotes["600519"].price == 1457.70
    assert len(errors) == 2                      # 一批失败 + 少了的那些
    assert "第 2/2 批（30 只）失败：TimeoutError" in errors[0]


def test_all_batches_failing_raises_because_the_channel_is_down():
    """通道坏了与"今天没成交"是两件事，页面上的处理不一样。"""
    from data import realtime

    def dead(query: str, timeout: float) -> str:
        raise OSError("[WinError 10053] 你的主机中的软件中止了一个已建立的连接。")

    with pytest.raises(realtime.QuoteError) as info:
        realtime.fetch(["600519"], getter=dead)
    assert "10053" in str(info.value)


def test_missing_codes_are_reported_not_silently_dropped():
    """少了一只就要说少了哪只：页面上一格"—"和一个不存在的代码是两回事。"""
    from data import realtime

    quotes, errors = realtime.fetch(["600519", "000001"],
                                    getter=lambda q, t: _payload(("sh600519", MAOTAI)))
    assert "600519" in quotes and "000001" not in quotes
    assert errors and "1 只没有回报" in errors[0] and "000001" in errors[0]


def test_the_index_codes_are_requested_with_the_others_in_one_batch():
    """持仓 5 只 + 指数 1 只 → 一次请求，前缀各不相同。"""
    from data import realtime

    seen: list[str] = []

    def fake_getter(query: str, timeout: float) -> str:
        seen.append(query)
        return _payload(("sh600519", MAOTAI), ("sh000905", INDEX))

    quotes, errors = realtime.fetch(["600519", "300210"], index_codes=["000905"],
                                    getter=fake_getter)
    assert seen == ["sh600519,sz300210,sh000905"]
    # 股票按代码存，指数按 symbol 存：同码时两者才不会互相覆盖。
    assert set(quotes) == {"600519", "sh000905"}
    assert errors and "1 只没有回报" in errors[0]      # 300210 这次没回


def test_an_index_and_a_stock_sharing_a_code_do_not_overwrite_each_other():
    """`000905` 是我的持仓（厦门港务）也是基准（中证500）时，两只必须同时在。

    用代码做键时它们会互相覆盖——一只 25 元的持仓会显示成 6,283.01，看得见但错得离谱。
    """
    from data import realtime

    stock = _body(_1="厦门港务", _2="000905", _3="25.10", _4="24.80", _5="24.90",
                  _30="20261117150000", _31="0.30", _32="1.21", _33="25.40",
                  _34="24.70", _36="100000", _37="25000", _38="1.00", _39="30.00",
                  _46="1.50", _47="27.28", _48="22.32", _51="25.00")
    text = _payload(("sz000905", stock), ("sh000905", INDEX))
    quotes, errors = realtime.fetch(["000905"], index_codes=["000905"],
                                    getter=lambda q, t: text)
    assert quotes["000905"].name == "厦门港务" and quotes["000905"].price == 25.10
    assert quotes["sh000905"].name == "中证500" and quotes["sh000905"].price == 6283.01
    assert errors == []
    assert realtime.latest_stamp(quotes) == datetime(2026, 11, 17, 16, 14, 9)


def test_the_stamp_of_a_frame_is_the_newest_one_in_the_batch():
    """一帧里各只的成交时刻不同（停牌的更旧），要用最新的那个说“几点的价”。"""
    from data import realtime

    quotes = realtime.parse_text(_payload(("sh600519", MAOTAI), ("bj430047", SUSPENDED)))
    assert realtime.latest_stamp(quotes) == datetime(2026, 11, 17, 16, 14, 43)
    assert realtime.latest_stamp({}) is None


def test_the_freshness_note_tells_whether_this_frame_is_now():
    """收盘后 / 午休 / 上一个交易日，每 3 秒刷的都是同一个数。

    不说清，人就会把一张冻结的表当成还在走的盘——这比没有这一页更危险。
    """
    from data import realtime

    # 0. 盘中：不是现在的价就不该有提示
    assert realtime.fresh_note(datetime(2026, 11, 17, 9, 59, 57),
                              datetime(2026, 11, 17, 10, 0, 2)) is None
    # 1. 上一个交易日（盘前、周末、假期）
    note = realtime.fresh_note(datetime(2026, 11, 14, 15, 0, 3), datetime(2026, 11, 17, 8, 50))
    assert note and "不是今天" in note
    # 2. 收盘后
    note = realtime.fresh_note(datetime(2026, 11, 17, 15, 0, 3), datetime(2026, 11, 17, 21, 40))
    assert note and "已收盘" in note and "不再变化" in note
    # 3. 午间休市
    note = realtime.fresh_note(datetime(2026, 11, 17, 11, 30, 1), datetime(2026, 11, 17, 12, 5))
    assert note and "午间休市" in note
    # 4. 没有时间戳：不知道就说不知道
    note = realtime.fresh_note(None, datetime(2026, 11, 17, 10, 0))
    assert note and "没有时间戳" in note
