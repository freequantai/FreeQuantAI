# Copyright https://aquantai.hongsu.top/

"""深交所第二来源（`data/sources/szse_daily.py`）的边界测试。

这里最要紧的不是"能不能解析"，而是**坏消息怎么传出去**：

* 接口返回 0 行且 `error` 为 null 时，必须抛异常。2026-11-28 实测过两次：
  参数不对就是这个形状，与"那天休市"完全同形。当成"没数据"就会静默落空。
* 分页少一页不报错，只少给行。所以行数必须与服务端自报的 `recordcount` 对齐。
* 报表数字带千分位逗号（`"21,229.92"`），漏了它整表量额会变成 NaN，对账看起来
  像源端全坏。

所有用例走注入了的 transport，不联网。
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

from data.cache import ParquetStore, atomic_write_frame
from data.sources import szse_daily as sz

DAY = "2026-11-27"
COLUMNS = ["date", "code", "open", "high", "low", "close", "close_raw",
           "prev_close_raw", "volume", "amount"]


def _row(code: str, **overrides) -> dict:
    base = {"jyrq": DAY, "zqdm": code, "zqjc": "某股票", "qss": "10.00", "ks": "10.00",
            "zg": "10.50", "zd": "9.90", "ss": "10.20", "sdf": "2.00",
            "cjgs": "1,234.56", "cjje": "1,234.00", "syl1": "10.0"}
    base.update(overrides)
    return base


def _response(rows, *, recordcount=None, pagesize=10, pagecount=None, error=None) -> bytes:
    meta = {"tabkey": "tab1", "pagesize": pagesize,
            "recordcount": len(rows) if recordcount is None else recordcount,
            "pagecount": (1 if rows else 0) if pagecount is None else pagecount}
    return json.dumps([{"metadata": meta, "data": rows, "error": error}]).encode()


def _page_no(url: str) -> int:
    for part in url.split("&"):
        if part.startswith("PAGENO="):
            return int(part.split("=", 1)[1])
    return 1


def test_only_the_two_date_variant_produces_rows():
    """`1815_stock_snapshot` 只给一个日期会回"请指定日期"，必须两个都给。"""

    def transport(url: str) -> bytes:
        working = "1815_stock_snapshot" in url and "txtEndDate" in url
        return _response([_row("000001")] if working else [])

    probes = sz.discover(DAY, transport=transport, pause=0)
    assert [p.rows for p in probes] == [1, 0, 0]
    assert probes[0].combo == ("1815_stock_snapshot", "tab1", "txtBeginDate", "range")
    report = sz.fetch_day(DAY, transport=transport, pause=0, probes=probes)
    assert len(report.rows) == 1 and report.recordcount == 1


def test_zero_rows_everywhere_is_an_error_not_an_empty_day():
    def transport(url: str) -> bytes:
        return _response([])

    with pytest.raises(sz.EmptyResponse) as exc:
        sz.fetch_day(DAY, transport=transport, pause=0)
    # 报错要带上试过哪几组，否则半夜看到"没有数据"根本不知道该改什么。
    assert "1815_stock_snapshot" in str(exc.value)


def test_a_short_last_page_is_refused():
    """服务端自报 25 行、三页，第三页却是空的：少一页不报错，只少给行。"""

    def transport(url: str) -> bytes:
        page = _page_no(url)
        if page == 3:
            return _response([], recordcount=25, pagecount=3)
        return _response([_row(f"00000{page}")], recordcount=25, pagecount=3)

    with pytest.raises(sz.IncompleteResponse):
        sz.fetch_day(DAY, transport=transport, pause=0,
                     combo=("1815_stock_snapshot", "tab1", "txtBeginDate", "range"))


def test_rows_must_match_the_reported_recordcount():
    def transport(url: str) -> bytes:
        return _response([_row(f"00000{_page_no(url)}")], recordcount=25, pagecount=3)

    with pytest.raises(sz.IncompleteResponse, match="25"):
        sz.fetch_day(DAY, transport=transport, pause=0,
                     combo=("1815_stock_snapshot", "tab1", "txtBeginDate", "range"))


def test_a_throttled_page_walk_stops_at_the_budget():
    """分页是串行的：单页超时 × 800 页是"最差四小时"，不是上界。

    2026-11-28 实测，同一天连着整份重爬几次之后单页从 0.21s 掉到 2s 以上，一份超过
    20 分钟。没有整批预算，19:00 那一跳会挂着不动——既不成功也不报错。
    """
    import time

    def transport(url: str) -> bytes:
        time.sleep(0.3)
        return _response([_row(f"00000{_page_no(url)}")], recordcount=30, pagecount=3)

    with pytest.raises(sz.IncompleteResponse, match="限速"):
        sz.fetch_day(DAY, transport=transport, pause=0, budget=0.2,
                     combo=("1815_stock_snapshot", "tab1", "txtBeginDate", "range"))


def test_thousands_separators_are_real_shares_and_yuan():
    frame = sz.to_prices([_row("000001")])
    assert frame.loc[0, "close_raw"] == pytest.approx(10.20)
    assert frame.loc[0, "prev_close_raw"] == pytest.approx(10.00)
    # 1,234.56 万股 → 12,345,600 股；1,234.00 万元 → 12,340,000 元
    assert frame.loc[0, "volume"] == pytest.approx(12_345_600.0)
    assert frame.loc[0, "amount"] == pytest.approx(12_340_000.0)


def test_a_suspended_row_keeps_its_place_with_nan_prices():
    """停牌日报表里仍有一行，只是没有成交。丢掉它会让"覆盖了多少只"少算。"""
    frame = sz.to_prices([_row("000002", ss="--", ks="--", zg="--", zd="--",
                               cjgs="--", cjje="--")])
    assert len(frame) == 1
    assert pd.isna(frame.loc[0, "close_raw"]) and pd.isna(frame.loc[0, "volume"])


def test_compare_flags_the_one_price_that_differs(tmp_path):
    atomic_write_frame(pd.DataFrame([
        {"date": pd.Timestamp(DAY), "code": "000001", "open": 10.0, "high": 10.5,
         "low": 9.9, "close": 10.2, "close_raw": 10.20, "prev_close_raw": 10.00,
         "volume": 12_345_600.0, "amount": 12_340_000.0},
        {"date": pd.Timestamp(DAY), "code": "000002", "open": 10.0, "high": 10.5,
         "low": 9.9, "close": 10.2, "close_raw": 9.99, "prev_close_raw": 10.00,
         "volume": 12_345_600.0, "amount": 12_340_000.0},
    ])[COLUMNS], ParquetStore(tmp_path).table_path("prices"))
    report = sz.Report(day=DAY,
                       combo=("1815_stock_snapshot", "tab1", "txtBeginDate", "range"),
                       recordcount=2, pagesize=10, pagecount=1,
                       rows=[_row("000001"), _row("000002")], sha256="deadbeef",
                       fetched_at="2026-11-27T20:00:00+08:00", warnings=[])

    result = sz.compare(tmp_path, report)
    assert result["matched"] == 2
    assert result["only_in_szse"] == 0 and result["only_in_cache"] == 0
    assert result["mismatch_counts"]["close_raw"] == 1
    assert result["mismatch_samples"]["close_raw"][0]["code"] == "000002"
    # 量额一致时不该误报
    assert result["mismatch_counts"]["volume"] == 0


def test_compare_names_the_codes_that_only_one_side_has(tmp_path):
    """只报个数等于没报："38 只本地没有"必须能点出是哪几只，否则没人会去查。"""
    atomic_write_frame(pd.DataFrame([
        {"date": pd.Timestamp(DAY), "code": "000001", "open": 10.0, "high": 10.5,
         "low": 9.9, "close": 10.2, "close_raw": 10.20, "prev_close_raw": 10.00,
         "volume": 12_345_600.0, "amount": 12_340_000.0},
    ])[COLUMNS], ParquetStore(tmp_path).table_path("prices"))
    report = sz.Report(day=DAY,
                       combo=("1815_stock_snapshot", "tab1", "txtBeginDate", "range"),
                       recordcount=3, pagesize=10, pagecount=1,
                       rows=[_row("000001"), _row("000004"), _row("000005")],
                       sha256="deadbeef", fetched_at="2026-11-27T20:00:00+08:00",
                       warnings=[])

    result = sz.compare(tmp_path, report)
    assert result["only_in_szse"] == 2
    assert result["only_in_szse_sample"] == ["000004", "000005"]
    assert result["only_in_cache"] == 0 and result["only_in_cache_sample"] == []


def test_probe_says_out_loud_when_nothing_works(monkeypatch, capsys):
    monkeypatch.setattr(sz, "_default_transport", lambda url: _response([]))
    assert sz.main(["--probe", DAY]) == 1
    assert "没有一组参数取到行" in capsys.readouterr().out


def test_compare_from_reuses_the_landed_rows_without_the_network(monkeypatch, tmp_path,
                                                                  capsys):
    """证据已落盘时复算不该再爬一遍：联网函数换成"一调就失败"，仍要对出结果。"""

    def boom(url: str) -> bytes:  # pragma: no cover - 被调用即失败
        raise AssertionError("复算不该联网")

    monkeypatch.setattr(sz, "_default_transport", boom)
    cache = tmp_path / "cache"
    atomic_write_frame(pd.DataFrame([
        {"date": pd.Timestamp(DAY), "code": "000001", "open": 10.0, "high": 10.5,
         "low": 9.9, "close": 10.2, "close_raw": 10.20, "prev_close_raw": 10.00,
         "volume": 12_345_600.0, "amount": 12_340_000.0},
    ])[COLUMNS], ParquetStore(cache).table_path("prices"))
    atomic_write_frame(sz.to_prices([_row("000001"), _row("000002")]),
                       cache / "evidence" / "szse" / f"{DAY}.parquet")

    code = sz.main(["--compare-from", DAY, "--cache", str(cache),
                    "--report-dir", str(tmp_path / "reports")])
    assert code == 0
    out = capsys.readouterr().out
    assert "配对 1" in out and "只在深交所 1 只" in out
    payload = json.loads((tmp_path / "reports" / f"szse_compare_{DAY}.json")
                         .read_text(encoding="utf-8"))
    assert payload["source"] == "szse:evidence"
    assert payload["only_in_szse_sample"] == ["000002"]


def test_compare_from_without_landed_rows_fails_loudly(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sz, "STAGING_CACHE", tmp_path / "staging")
    assert sz.main(["--compare-from", DAY, "--cache", str(tmp_path)]) == 1
    assert "没有" in capsys.readouterr().out


def test_compare_from_falls_back_to_the_fetch_side_evidence(monkeypatch, tmp_path,
                                                            capsys):
    """发布副本里没有证据：用取数侧留下的那一份复算，而不是当"这天没对账"。"""
    staging = tmp_path / "staging"
    atomic_write_frame(sz.to_prices([_row("000001")]),
                       staging / "evidence" / "szse" / f"{DAY}.parquet")
    monkeypatch.setattr(sz, "STAGING_CACHE", staging)
    monkeypatch.setattr(sz, "_default_transport", lambda url: pytest.fail("不该联网"))

    cache = tmp_path / "published"
    atomic_write_frame(pd.DataFrame([
        {"date": pd.Timestamp(DAY), "code": "000001", "open": 10.0, "high": 10.5,
         "low": 9.9, "close": 10.2, "close_raw": 10.20, "prev_close_raw": 10.00,
         "volume": 12_345_600.0, "amount": 12_340_000.0},
    ])[COLUMNS], ParquetStore(cache).table_path("prices"))

    code = sz.main(["--compare-from", DAY, "--cache", str(cache),
                    "--report-dir", str(tmp_path / "reports")])
    assert code == 0
    assert "配对 1" in capsys.readouterr().out


def test_fetch_writes_evidence_next_to_the_cache(monkeypatch, tmp_path, capsys):
    def transport(url: str) -> bytes:
        return _response([_row("000001")])

    monkeypatch.setattr(sz, "_default_transport", transport)
    code = sz.main(["--fetch", DAY, "--cache", str(tmp_path)])
    assert code == 0

    payload = json.loads(
        (tmp_path / "evidence" / "szse" / f"{DAY}.json").read_text(encoding="utf-8"))
    assert payload["verdict"] == "ok"
    assert payload["result"] == {"recordcount": 1, "rows": 1}
    assert payload["params"]["mode"] == "range"
    assert len(payload["content_sha256"]) == 64
