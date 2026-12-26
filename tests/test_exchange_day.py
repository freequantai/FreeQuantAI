# Copyright https://aquantai.hongsu.top/

"""交易所装配层（`data/sources/exchange_day.py`）的边界测试。

这一层做的不是"再解析一遍"，而是三件换源时最容易悄悄改语义的事：

* **停牌日**：交易所说"没成交"，缓存里一直是"昨收 + 量额为空"。填错就换了停牌语义；
* **后复权因子**：从缓存昨日的锚点往前滚。锚点找错（取到停牌那一行）会得到 NaN，
  再被当成"这票没有历史"，全市场按"从未除权"落盘——不报错，只是每天错一点；
* **IPO 与缓存残缺的区别**：前者可以给 1.0，后者必须抛。两者都表现为"没有锚点"。

所有用例用假的 `Report`，不联网；上证/深交所的解析已由各自模块的用例覆盖。
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from data.sources import exchange_day as ex
from data.sources import hfq, sse_daily, szse_daily

DAY = "2026-11-27"
PREV = "2026-11-26"
COMBO = ("1815_stock_snapshot", "tab1", "txtBeginDate", "range")


def _szse_report(rows: list[dict], day: str = DAY) -> szse_daily.Report:
    body = [{"jyrq": day, **r} for r in rows]
    return szse_daily.Report(day=day, combo=COMBO, recordcount=len(body), pagesize=10,
                             pagecount=1, rows=body, sha256="x", fetched_at="t", warnings=[])


def _sse_report(quotes: list[tuple], day: str = DAY) -> sse_daily.Report:
    """`quotes` 是 (代码, 昨收, 开, 高, 低, 收, 量, 额)。"""
    body = [sse_daily.Quote(code=c, date=int(day.replace("-", "")), time=150100, name="x",
                            prev_close=p, open=o, high=h, low=lo, last=last,
                            volume=v, amount=a)
            for c, p, o, h, lo, last, v, a in quotes]
    return sse_daily.Report(day=day, quotes=body, not_listed=[], suspended=[], sha256="x",
                            fetched_at="t", workers=1)


def _sz_row(code: str, prev: str, close: str, vol: str = "1,000") -> dict:
    return {"zqdm": code, "qss": prev, "ks": close, "zg": close, "zd": close,
            "ss": close, "cjgs": vol, "cjje": "10,000"}


def _history(rows: list[tuple]) -> pd.DataFrame:
    """(代码, 日期, close=后复权, close_raw) 的历史；`close_raw` 为 0 表示停牌。"""
    frame = pd.DataFrame([{"date": pd.Timestamp(d), "code": c, "open": cl, "high": cl,
                           "low": cl, "close": cl, "close_raw": raw, "prev_close_raw": raw,
                           "volume": 1.0, "amount": 1.0}
                          for c, d, cl, raw in rows])
    return frame


def test_market_of_splits_by_prefix():
    assert ex.market_of("600000") == "sse"
    assert ex.market_of("688111") == "sse"
    assert ex.market_of("000001") == "szse"
    assert ex.market_of("300750") == "szse"


def test_anchor_skips_a_suspended_last_row():
    """锚点要取"最后一次真正有价"的行：取到停牌那行会得到 NaN 因子，再被当成没有历史。"""
    history = _history([("600000", PREV, 10.0, 10.0),
                        ("600000", "2026-11-25", np.nan, np.nan)])
    anchor = ex.anchor_rows(history).set_index("code")
    assert anchor.loc["600000", "close"] == 10.0
    assert anchor.loc["600000", "date"] == pd.Timestamp(PREV)


def test_a_suspended_row_carries_yesterday_and_keeps_volume_empty():
    raw = pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "600381", "open": np.nan,
                         "high": np.nan, "low": np.nan, "close_raw": np.nan,
                         "prev_close_raw": np.nan, "volume": np.nan, "amount": np.nan}])
    anchor = ex.anchor_rows(_history([("600381", PREV, 3.84, 3.84)]))
    filled, quiet = ex.carry_suspended(raw, anchor)
    assert quiet == ["600381"]
    # 四价填昨收（账本一直看到的是这个形状），量额保持空：没有成交就是没有成交。
    assert filled.loc[0, "close_raw"] == 3.84
    assert filled.loc[0, "open"] == 3.84 and filled.loc[0, "high"] == 3.84
    assert filled.loc[0, "prev_close_raw"] == 3.84
    assert np.isnan(filled.loc[0, "volume"]) and np.isnan(filled.loc[0, "amount"])


def test_an_unknown_code_is_an_ipo_and_gets_factor_one():
    raw = pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "301999", "open": 20.0,
                         "high": 20.0, "low": 20.0, "close_raw": 20.0,
                         "prev_close_raw": 20.0, "volume": 1.0, "amount": 1.0}])
    history = _history([("600000", PREV, 10.0, 10.0)])
    rolled, ipos = ex.roll(raw, ex.anchor_rows(history), history)
    assert ipos == ["301999"]
    assert rolled.factors.loc["301999"] == 1.0


def test_a_code_with_history_but_no_usable_anchor_must_fail():
    """缓存里有它、却没有一条有价的行：这是残缺，给 1.0 等于宣称它从没除过权。"""
    raw = pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "600000", "open": 10.0,
                         "high": 10.0, "low": 10.0, "close_raw": 10.0,
                         "prev_close_raw": 10.0, "volume": 1.0, "amount": 1.0}])
    history = _history([("600000", PREV, np.nan, np.nan)])
    with pytest.raises(hfq.MissingAnchor) as exc:
        ex.roll(raw, ex.anchor_rows(history), history)
    assert "600000" in str(exc.value)


def test_assemble_rolls_hfq_continuously_across_an_ex_rights_day():
    """除权日：交易所给的"前收"就是除权参考价，滚出来的 hfq 必须与昨日连续。"""
    history = _history([("600000", PREV, 11.0, 10.0)])
    # 10 送 1：交易所前收 9.090909，开盘 9.09；后复权应回到 11 元附近。
    sse = _sse_report([("600000", 9.090909, 9.09, 9.2, 9.0, 9.09, 1000.0, 9000.0)])
    day = ex.assemble(DAY, codes=["600000"], history=history, sse_report=sse,
                      index_frame=pd.DataFrame(columns=["date", "code", "close"]))
    row = day.prices.set_index("code").loc["600000"]
    assert day.ex_rights == ["600000"]
    # 昨日 F = 11/10 = 1.1；今天 10 送 1，前收 9.090909 ⇒ 比例 10/9.090909 = 1.1，
    # 于是 F_t = 1.21、hfq = 9.09 × 1.21 ≈ 11.0 —— 与昨日的后复权收盘连续（真实收益 0%）。
    # 差在 1e-3 量级是因为 9.09 本身只有两位小数。
    assert row["close"] == pytest.approx(11.0, rel=1e-3)
    assert row["close_raw"] == pytest.approx(9.09)
    assert row["date"] == pd.Timestamp(DAY)


def test_assemble_outputs_the_cache_column_contract():
    history = _history([("600000", PREV, 10.0, 10.0), ("000001", PREV, 12.0, 12.0)])
    sse = _sse_report([("600000", 10.0, 10.1, 10.2, 10.0, 10.1, 1000.0, 10000.0)])
    szse = _szse_report([_sz_row("000001", "12", "12.1")])
    day = ex.assemble(DAY, codes=["600000", "000001"], history=history,
                      sse_report=sse, szse_report=szse,
                      index_frame=pd.DataFrame(columns=["date", "code", "close"]))
    assert list(day.prices.columns) == ex.PRICE_COLUMNS
    assert day.prices["close"].dtype == np.float32
    assert sorted(day.prices["code"]) == ["000001", "600000"]
    assert day.markets.keys() == {"sse", "szse"}


def test_szse_returning_the_whole_market_is_filtered_to_the_pool():
    """深交所报表是全市场（含 B 股、优先股），落盘只认股票池里的那一批。"""
    history = _history([("000001", PREV, 12.0, 12.0)])
    szse = _szse_report([_sz_row("000001", "12", "12.1"),
                         _sz_row("200001", "5", "5.1"),      # 深市 B 股
                         _sz_row("140001", "1", "1.0")])     # 优先股
    day = ex.assemble(DAY, codes=["000001"], history=history, szse_report=szse,
                      index_frame=pd.DataFrame(columns=["date", "code", "close"]))
    assert list(day.prices["code"]) == ["000001"]


def test_a_code_without_any_exchange_row_is_reported_not_invented():
    history = _history([("000001", PREV, 12.0, 12.0), ("000002", PREV, 8.0, 8.0)])
    szse = _szse_report([_sz_row("000001", "12", "12.1")])
    day = ex.assemble(DAY, codes=["000001", "000002"], history=history, szse_report=szse,
                      index_frame=pd.DataFrame(columns=["date", "code", "close"]))
    assert day.missing == ["000002"]
    assert list(day.prices["code"]) == ["000001"]


def test_an_empty_market_return_is_refused():
    """一个代码都没落到股票池里：宁可不落盘，也不落一份"今天全市场没交易"。"""
    history = _history([("000001", PREV, 12.0, 12.0)])
    szse = _szse_report([_sz_row("200001", "5", "5.1")])
    with pytest.raises(ex.SourceError):
        ex.assemble(DAY, codes=["000001"], history=history, szse_report=szse,
                    index_frame=pd.DataFrame(columns=["date", "code", "close"]))


def test_no_codes_at_all_is_refused():
    with pytest.raises(ex.SourceError):
        ex.assemble(DAY, codes=[], history=_history([]))


def test_evidence_lands_in_its_own_directory(tmp_path):
    """装配结果与两市的证据分开存：那边记"交易所说了什么"，这边记"我们装配成了什么"。"""
    history = _history([("000001", PREV, 12.0, 12.0)])
    day = ex.assemble(DAY, codes=["000001"], history=history,
                      szse_report=_szse_report([_sz_row("000001", "12", "12.1")]),
                      index_frame=pd.DataFrame(columns=["date", "code", "close"]))
    rows = ex.write_evidence(tmp_path, day)
    assert rows == tmp_path / "evidence" / "exchange" / f"{DAY}.parquet"
    back = pd.read_parquet(rows)
    assert list(back["code"]) == ["000001"]
    payload = json.loads((rows.parent / f"{DAY}.json").read_text(encoding="utf-8"))
    assert payload["kind"] == "exchange-day"
    assert payload["result"]["rows"] == 1


def test_cli_refuses_a_multi_day_gap(tmp_path):
    """沪市云行情补不了历史缺口：多日缺口必须明确拒绝，而不是补一半。"""
    from data.cache import ParquetStore, atomic_write_frame
    from data.update import cli

    store = ParquetStore(tmp_path)
    rows = [{"date": pd.Timestamp("2026-11-20"), "code": "000001", "open": 1.0,
             "high": 1.0, "low": 1.0, "close": 1.0, "close_raw": 1.0,
             "prev_close_raw": 1.0, "volume": 1.0, "amount": 1.0}]
    atomic_write_frame(pd.DataFrame(rows), store.table_path("prices"))
    atomic_write_frame(pd.DataFrame([{"code": "000001", "name": "x",
                                      "list_date": pd.Timestamp("1991-04-03"),
                                      "delist_date": pd.NaT, "board": "主板"}]),
                       store.table_path("universe"))
    code = cli(["--end", "2026-11-27", "--cache", str(tmp_path), "--source", "exchange"])
    assert code == 2
