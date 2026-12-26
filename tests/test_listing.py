# Copyright https://aquantai.hongsu.top/

"""交易所上市名录（`data/sources/listing.py`）的边界测试。

这一层最容易犯的错不是解析，是**合并方式**：名录里只有"现在还在上市"的票，退市股不在
里面。按整表 `keep="last"` 合并，新名单会把老行的 `delist_date` 抹成空，"已退市"变成
"在册"，而这一步不报错。所以用例的重心是"只加不改"。

另外两条与两市适配器同源的边界：分页少给（行数必须等于服务端自报）、空与失败同形
（0 行一律抛）。全部走注入的 transport，不联网。
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

from data.cache import ParquetStore, atomic_write_frame
from data.sources import listing

DAY = "2026-11-27"


def _sse_body(rows: list[dict], total: int | None = None) -> bytes:
    page = {"beginPage": 1, "pageSize": 2000, "pageNo": 1, "pageCount": 1,
            "total": len(rows) if total is None else total, "data": rows}
    return b"jsonpCallback(" + json.dumps({"pageHelp": page}).encode() + b")"


def _sse_row(code: str, name: str, day: str = "1999-11-10") -> dict:
    return {"SECURITY_CODE_A": code, "COMPANY_ABBR": name, "LISTING_DATE": day,
            "LISTING_BOARD": "0"}


def _szse_body(rows: list[dict], page: int, pages: int, total: int | None = None) -> bytes:
    meta = {"tabkey": "tab1", "pageno": page, "pagecount": pages,
            "recordcount": len(rows) if total is None else total}
    return json.dumps([{"metadata": meta, "data": rows}]).encode()


def _szse_row(code: str, name: str = "x") -> dict:
    return {"bk": "主板", "agdm": code, "agjc": f"<a href='#'><u>{name}</u></a>",
            "agssrq": "1991-04-03"}


def test_board_of_knows_the_pool_and_the_excluded_boards():
    assert listing.board_of("600000") == "主板"
    assert listing.board_of("002594") == "主板"
    assert listing.board_of("300750") == "创业板"
    assert listing.board_of("688111") == "科创板"
    assert listing.board_of("830799") == "其他"


def test_html_wrapped_short_names_are_cleaned():
    """深市简称是 `<a><u>万  科Ａ</u></a>`：带着标签落盘，代码表就没法看了。"""
    assert listing._clean_name("<a href='x'><u>万  科Ａ</u></a>") == "万 科Ａ"


def test_sse_listing_parses_jsonp_and_keeps_six_digit_codes():
    rows = [_sse_row("600000", "浦发银行"), _sse_row("600000R", "配股")]
    frame = listing.sse_listing(transport=lambda url: _sse_body(rows))
    assert list(frame["code"]) == ["600000"]
    assert list(frame["name"]) == ["浦发银行"]


def test_sse_listing_refuses_a_short_page():
    """分页少给不会报错，只会让股票池少几只。硬拦。"""
    body = _sse_body([_sse_row("600000", "浦发银行")], total=1604)
    with pytest.raises(listing.SourceError) as exc:
        listing.sse_listing(transport=lambda url: body)
    assert "自报" in str(exc.value)


def test_sse_listing_refuses_an_empty_page():
    with pytest.raises(listing.SourceError):
        listing.sse_listing(transport=lambda url: _sse_body([], total=0))


def test_szse_listing_walks_every_page():
    pages = {1: [_szse_row("000001"), _szse_row("000002")],
             2: [_szse_row("000004")]}

    def transport(url: str) -> bytes:
        page = int(url.split("PAGENO=")[1].split("&")[0])
        return _szse_body(pages[page], page=page, pages=2, total=3)

    frame = listing.szse_listing(transport=transport, pause=0)
    assert sorted(frame["code"]) == ["000001", "000002", "000004"]
    assert list(frame["name"]) == ["x", "x", "x"]


def test_szse_listing_refuses_a_missing_row():
    """两页都取到但加起来不等于 recordcount：少一行的"完整"最危险。"""
    def transport(url: str) -> bytes:
        page = int(url.split("PAGENO=")[1].split("&")[0])
        return _szse_body([_szse_row("000001")], page=page, pages=2, total=5)

    with pytest.raises(listing.SourceError) as exc:
        listing.szse_listing(transport=transport, pause=0)
    assert "自报" in str(exc.value)


def test_fetch_drops_boards_outside_the_pool():
    sh = [_sse_row("600000", "浦发银行"), _sse_row("688111", "金山办公")]
    sz = [_szse_row("000001", "平安银行"), _szse_row("300750", "宁德时代"),
          {"bk": "主板", "agdm": "830799", "agjc": "北交所", "agssrq": "2021-11-15"}]

    def transport(url: str) -> bytes:
        if "sse" in url and "szse" not in url:
            return _sse_body(sh)
        page = int(url.split("PAGENO=")[1].split("&")[0])
        return _szse_body(sz, page=page, pages=1, total=len(sz))

    frame = listing.fetch(transport=transport, pause=0)
    assert list(frame.columns) == listing.UNIVERSE_COLUMNS
    assert sorted(frame["code"]) == ["000001", "300750", "600000"]
    assert frame["delist_date"].isna().all()


def _store(tmp_path) -> ParquetStore:
    store = ParquetStore(tmp_path)
    atomic_write_frame(pd.DataFrame([
        {"code": "600000", "name": "浦发银行", "list_date": pd.Timestamp("1999-11-10"),
         "delist_date": pd.NaT, "board": "主板"},
        # 退市股：名录里永远不会有它，合并方式一错就会被"复活"。
        {"code": "000003", "name": "PT金田A", "list_date": pd.Timestamp("1991-07-03"),
         "delist_date": pd.Timestamp("2002-06-14"), "board": "主板"},
    ]), store.table_path("universe"))
    return store


def test_refresh_only_adds_and_never_touches_an_existing_row(tmp_path):
    store = _store(tmp_path)
    frame = pd.DataFrame([
        {"code": "600000", "name": "浦发银行", "list_date": pd.Timestamp("1999-11-10"),
         "delist_date": pd.NaT, "board": "主板"},
        {"code": "301999", "name": "新股", "list_date": pd.Timestamp("2026-11-20"),
         "delist_date": pd.NaT, "board": "创业板"},
    ])
    result = listing.refresh(store, frame)
    assert result["added"] == 1 and result["added_codes"] == ["301999"]
    back = store.frame("universe").set_index("code")
    assert back.loc["000003", "delist_date"] == pd.Timestamp("2002-06-14")
    assert back.loc["301999", "board"] == "创业板"


def test_compare_names_what_is_missing_and_what_is_delisted(tmp_path):
    store = _store(tmp_path)
    frame = pd.DataFrame([
        {"code": "600000", "name": "浦发银行", "list_date": pd.Timestamp("1999-11-10"),
         "delist_date": pd.NaT, "board": "主板"},
        {"code": "001234", "name": "新上市", "list_date": pd.Timestamp("2026-11-20"),
         "delist_date": pd.NaT, "board": "主板"},
    ])
    result = listing.compare(store, frame)
    assert result["missing"] == ["001234"]
    assert result["extra_sample"] == ["000003"]
