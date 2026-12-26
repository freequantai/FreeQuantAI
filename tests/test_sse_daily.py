# Copyright https://aquantai.hongsu.top/

"""上交所云行情（`data/sources/sse_daily.py`）的边界测试。

这个来源最大的坑不是解析，是**它永远回最近一个时段**：盘中问、问休市日、问过去的某天，
拿到的都是"看起来完全正常"的一批数——四位小数、量额齐全、涨跌幅自洽。所以用例的重心是
两道闸门（日期、时间）和"少几只怎么办"：

* 时间早于 15:00：盘中价不是日线，必须拒；
* 日期不是当天：问错日子，必须拒（少量是停牌，超过容忍线就是问错了）；
* 404 是"没这只票"，不是"今天没数据"，记下来但不致命；
* 网络失败重试后仍失败：不许落一份少几行的"完整"数据。

字段顺序的用例直接抄 2026-11-27 600000 的真实响应，并与我们缓存里的行对过。
所有用例走注入了的 transport，不联网。
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from data.cache import ParquetStore, atomic_write_frame
from data.sources import sse_daily as sse

DAY = "2026-11-27"
PREV = "2026-11-26"
# 2026-11-27 600000 的真实 snap（截到成交额），缓存里的行是 close_raw=10.55、
# prev_close_raw=10.72、volume=79,873,024、amount=844,421,824。
REAL_SNAP = ["浦发银行", 10.72, 10.69, 10.72, 10.44, 10.55, -0.17, -1.59,
             79873021, 844421832, 1072495, 40508552, 39364469]
COLUMNS = ["date", "code", "open", "high", "low", "close", "close_raw",
           "prev_close_raw", "volume", "amount"]


def _snap(code: str, *, date: int = 20261127, at: int = 162901,
          body=None) -> bytes:
    return json.dumps({"code": code, "date": date, "time": at,
                       "snap": REAL_SNAP if body is None else body}).encode()


def _codes(n: int) -> list[str]:
    return [f"60{i:04d}" for i in range(n)]


def _transport(codes: list[str], **kwargs):
    def transport(url: str) -> bytes:
        code = url.rsplit("/", 1)[-1]
        if code not in codes:
            raise sse.NoSuchCode(code)
        return _snap(code, **kwargs)
    return transport


def _write_cache(root, codes, day: str = PREV) -> None:
    """两天的缓存：前一日用来出代码表，当日用来对账。"""
    rows = [{"date": pd.Timestamp(day), "code": c, "open": 10.0, "high": 10.5,
             "low": 9.9, "close": 10.2, "close_raw": 10.2, "prev_close_raw": 10.1,
             "volume": 1.0, "amount": 1.0} for c in codes]
    rows += [{"date": pd.Timestamp(DAY), "code": c, "open": 10.1, "high": 10.6,
              "low": 10.0, "close": 10.2, "close_raw": 10.2, "prev_close_raw": 10.1,
              "volume": 1.0, "amount": 1.0} for c in codes]
    atomic_write_frame(pd.DataFrame(rows)[COLUMNS],
                       ParquetStore(root).table_path("prices"))


def test_parse_maps_the_array_by_position():
    quote, _raw = sse.snap("600000", transport=lambda url: _snap("600000"))
    assert quote.name == "浦发银行"
    # 昨收是第 2 位、收盘是最新价那一位：这两位换了，后复权会整体错一个因子。
    assert quote.prev_close == 10.72 and quote.last == 10.55
    assert quote.open == 10.69 and quote.high == 10.72 and quote.low == 10.44
    assert quote.volume == 79_873_021 and quote.amount == 844_421_832
    assert quote.date == 20261127 and quote.time == 162901


def test_a_short_snapshot_is_refused():
    """少一位就会把成交额当成交量。结构变了必须停，不能按位硬取。"""
    with pytest.raises(sse.SourceError) as exc:
        sse.snap("600000", transport=lambda url: _snap("600000", body=REAL_SNAP[:6]))
    assert "结构不认识" in str(exc.value)


def test_intraday_snapshot_is_not_a_closing_bar():
    with pytest.raises(sse.StaleSnapshot) as exc:
        sse.fetch_day(DAY, ["600000"], transport=_transport(["600000"], at=143000),
                      retries=0)
    assert "盘中价" in str(exc.value)


def test_a_future_date_is_impossible():
    with pytest.raises(sse.StaleSnapshot):
        sse.fetch_day(DAY, ["600000"], transport=_transport(["600000"], date=20261201),
                      retries=0)


def test_a_few_suspended_codes_are_tolerated_but_many_are_not():
    """两只停牌是市场常态；一半代码都停在上一交易日，就是日期问错了。"""
    codes = _codes(30)
    stale = {"600003", "600007"}

    def transport(url: str) -> bytes:
        code = url.rsplit("/", 1)[-1]
        return _snap(code, date=20261126 if code in stale else 20261127)

    report = sse.fetch_day(DAY, codes, transport=transport, retries=0)
    assert len(report.quotes) == 28 and report.suspended == sorted(stale)

    # 20 只里 8 只停在上一日：超过 max(5, 2%) 的容忍线。
    wrong_day = _codes(20)
    with pytest.raises(sse.StaleSnapshot):
        sse.fetch_day(DAY, wrong_day, transport=_transport(wrong_day, date=20261126),
                      retries=0)


def test_404_is_a_missing_code_not_a_missing_day():
    codes = _codes(6)
    transport = _transport(codes[1:])          # 第一只是"没这只票"
    report = sse.fetch_day(DAY, codes, transport=transport, retries=0)
    assert len(report.quotes) == 5
    assert report.not_listed == [codes[0]]
    assert report.evidence()["result"] == {"rows": 5, "not_listed": 1, "suspended": 0}


def test_a_network_failure_aborts_instead_of_dropping_rows():
    codes = _codes(4)

    def transport(url: str) -> bytes:
        code = url.rsplit("/", 1)[-1]
        if code == codes[2]:
            raise TimeoutError("读超时")
        return _snap(code)

    with pytest.raises(sse.IncompleteSnapshot) as exc:
        sse.fetch_day(DAY, codes, transport=transport, retries=0)
    assert codes[2] in str(exc.value)


def test_a_suspended_code_lands_empty_not_zero():
    """停牌那天快照是 `开=高=低=0`、`收=前收`。0 元不是价格，必须落成空。

    2026-11-27 的真实形状（600381、603398）。落成 0 的话，high ≥ max(open, close)
    这条不变量会被打破在任何"看行情"的地方，而且收益率会变成 -100%。
    """
    body = ["某某股份", 3.84, 0.0, 0.0, 0.0, 3.84, 0.0, 0.0, 0.0, 0.0]
    report = sse.fetch_day(DAY, ["600381"],
                           transport=lambda url: _snap("600381", body=body),
                           retries=0)
    frame = report.to_prices().iloc[0]
    for col in ("open", "high", "low", "volume", "amount"):
        assert pd.isna(frame[col]), col
    # 收盘价与前收仍是真实数字，保留：它们是滚后复权因子要用的。
    assert frame["close_raw"] == 3.84 and frame["prev_close_raw"] == 3.84


def test_to_prices_leaves_close_raw_and_no_close():
    codes = _codes(3)
    report = sse.fetch_day(DAY, codes, transport=_transport(codes), retries=0)
    frame = report.to_prices()
    assert list(frame.columns) == ["date", "code", "prev_close_raw", "open", "high",
                                   "low", "close_raw", "volume", "amount"]
    # 后复权由 hfq 模块用"前收"滚出来，这一步只给不复权价。
    assert "close" not in frame.columns
    assert frame["close_raw"].tolist() == [10.55] * 3
    assert frame["prev_close_raw"].tolist() == [10.72] * 3
    assert frame["date"].tolist() == [pd.Timestamp(DAY)] * 3


def test_codes_from_cache_keeps_only_the_asked_side(tmp_path):
    _write_cache(tmp_path, ["600000", "600004", "000001", "300750"])
    assert sse.codes_from_cache(tmp_path, DAY) == ["600000", "600004"]


def test_fetch_writes_evidence_next_to_the_cache(monkeypatch, tmp_path, capsys):
    codes = ["600000", "600004"]
    _write_cache(tmp_path, codes)
    monkeypatch.setattr(sse, "_default_transport", _transport(codes))

    assert sse.main(["--fetch", DAY, "--cache", str(tmp_path)]) == 0

    payload = json.loads(
        (tmp_path / "evidence" / "sse" / f"{DAY}.json").read_text(encoding="utf-8"))
    assert payload["kind"] == "sse" and payload["verdict"] == "ok"
    assert payload["result"]["rows"] == 2
    assert len(payload["content_sha256"]) == 64
    frame = pd.read_parquet(tmp_path / "evidence" / "sse" / f"{DAY}.parquet")
    assert sorted(frame["code"]) == codes
    assert "2 只" in capsys.readouterr().out


def test_compare_from_reuses_the_landed_rows(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sse, "_default_transport", lambda url: pytest.fail("不该联网"))
    monkeypatch.setattr(sse, "STAGING_CACHE", tmp_path / "nowhere")
    codes = ["600000", "600004", "600009"]
    _write_cache(tmp_path, codes)
    atomic_write_frame(pd.DataFrame([
        {"date": pd.Timestamp(DAY), "code": c, "prev_close_raw": 10.72, "open": 10.69,
         "high": 10.72, "low": 10.44, "close_raw": 10.55, "volume": 1.0, "amount": 1.0}
        for c in codes]),
        tmp_path / "evidence" / "sse" / f"{DAY}.parquet")

    # 缓存里 close_raw 是 10.2，证据里是 10.55：三只都该被报成不一致。
    assert sse.main(["--compare-from", DAY, "--cache", str(tmp_path),
                     "--report-dir", str(tmp_path / "reports")]) == 0
    out = capsys.readouterr().out
    assert "配对 3" in out and "close_raw 不一致 3" in out
    payload = json.loads((tmp_path / "reports" / f"sse_compare_{DAY}.json")
                         .read_text(encoding="utf-8"))
    assert payload["source"] == "sse:evidence" and payload["sse_rows"] == 3


def test_compare_reports_the_sse_labels(monkeypatch, tmp_path, capsys):
    codes = ["600000", "600004"]
    _write_cache(tmp_path, codes)
    monkeypatch.setattr(sse, "_default_transport", _transport(codes))

    assert sse.main(["--compare", DAY, "--cache", str(tmp_path),
                     "--report-dir", str(tmp_path / "reports")]) == 0
    payload = json.loads((tmp_path / "reports" / f"sse_compare_{DAY}.json")
                         .read_text(encoding="utf-8"))
    # 键名必须带 sse，不能沿用深交所的 szse：否则两份报告混在一起看会认错来源。
    assert payload["sse_rows"] == 2 and payload["only_in_sse"] == 0
    assert "szse" not in json.dumps(payload)
    assert payload["mismatch_counts"]["close_raw"] == 2


def test_cli_refuses_a_stale_snapshot_without_writing(tmp_path, monkeypatch, capsys):
    codes = ["600000"]
    _write_cache(tmp_path, codes)
    monkeypatch.setattr(sse, "_default_transport", _transport(codes, at=140000))

    assert sse.main(["--compare", DAY, "--cache", str(tmp_path)]) == 2
    assert "不落盘" in capsys.readouterr().out
    assert not (tmp_path / "evidence" / "sse" / f"{DAY}.parquet").exists()


def test_a_stuck_handshake_hits_the_budget_instead_of_hanging():
    """2026-11-28 实测：并发高时云行情拒接连接，8 条全卡在 SYN_SENT。

    `TIMEOUT × RETRIES` 不构成整批的上界（1,700 × 3 × 20s 是几小时），19:00 那一跳
    会挂着不动——既不成功也不报错，值守那边只看到"还没跑完"。所以整批要有墙钟预算，
    到点就认一次明确的失败。
    """
    import time

    def transport(url: str) -> bytes:
        time.sleep(1.0)
        return _snap(url.rsplit("/", 1)[-1])

    with pytest.raises(sse.IncompleteSnapshot) as exc:
        sse.fetch_day(DAY, _codes(4), transport=transport, workers=2,
                      retries=0, budget=0.2)
    message = str(exc.value)
    assert "没回" in message
    assert "降 workers" in message
