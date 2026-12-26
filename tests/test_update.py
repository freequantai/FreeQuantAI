# Copyright https://aquantai.hongsu.top/

"""增量更新（`data/update.py`）的四条硬约束。

这里不测"能不能联网"——联网那部分在 `research/fetch.py`，早就跑过十六年。
这里测的是**写回**：缺口怎么算、写过之后内存里那一份是否同步、第二次跑是否
真的不动文件、一只股票失败会不会把整轮带塌。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from data.cache import CacheError, ParquetStore, atomic_write_frame
from data.update import (append_prices, gap, last_cached, rows_digest, single_weekday,
                         update)

COLUMNS = ["date", "code", "open", "high", "low", "close", "close_raw",
           "prev_close_raw", "volume", "amount"]


def _rows(code: str, days: list[str], price: float = 10.0) -> pd.DataFrame:
    return pd.DataFrame([
        {"date": pd.Timestamp(day), "code": code, "open": price, "high": price,
         "low": price, "close": price, "close_raw": price, "prev_close_raw": price,
         "volume": 1e6, "amount": 1e7}
        for day in days
    ])[COLUMNS]


@pytest.fixture()
def store(tmp_path) -> ParquetStore:
    s = ParquetStore(tmp_path)
    atomic_write_frame(_rows("000001", ["2025-12-29", "2025-12-30", "2025-12-31"]),
                       s.table_path("prices"))
    atomic_write_frame(pd.DataFrame([
        {"code": "000001", "name": "平安银行", "list_date": pd.Timestamp("1991-04-03"),
         "delist_date": pd.NaT, "board": "主板"},
    ]), s.table_path("universe"))
    atomic_write_frame(pd.DataFrame([
        {"date": pd.Timestamp("2025-12-31"), "code": "000905", "close": 5000.0},
    ]), s.table_path("index"))
    return s


def test_gap_is_computed_from_the_data_not_the_clock(store):
    assert last_cached(store) == date(2025, 12, 31)
    first, last = gap(store, date(2026, 1, 5))
    assert (first, last) == (date(2026, 1, 1), date(2026, 1, 5))
    # 缓存已经覆盖到目标日之后：没有缺口，不是"负区间"。
    assert gap(store, date(2025, 12, 31)) is None
    assert gap(store, date(2025, 12, 1)) is None


def test_update_appends_and_syncs_the_in_memory_frame(store):
    def fetch(code, start, end):
        assert start == "2026-01-01"                       # 缺口从最后一天的次日开始
        return _rows(code, ["2026-01-02", "2026-01-05"])

    result = update(store, end=date(2026, 1, 5), fetch=fetch,
                    fetch_index=lambda s, e: pd.DataFrame([
                        {"date": pd.Timestamp("2026-01-02"), "code": "000905", "close": 5100.0},
                        {"date": pd.Timestamp("2026-01-05"), "code": "000905", "close": 5150.0},
                    ]))
    assert result.rows == 2 and result.index_rows == 2
    assert last_cached(store) == date(2026, 1, 5)
    # 关键：store 的内存缓存也要看到新行，否则当天下一步还拿着旧行情。
    assert len(store.frame("prices")) == 5
    assert store.frame("prices")["date"].max() == pd.Timestamp("2026-01-05")
    assert store.frame("index")["close"].max() == 5150.0


def test_second_run_without_gap_touches_nothing(store):
    path = store.table_path("prices")
    before = path.stat().st_mtime_ns
    result = update(store, end=date(2025, 12, 31),
                    fetch=lambda *a: pytest.fail("没有缺口时不该取数"))
    assert result.skipped and result.rows == 0
    assert path.stat().st_mtime_ns == before


def test_rows_that_already_exist_do_not_rewrite_the_file(store):
    path = store.table_path("prices")
    before = path.stat().st_mtime_ns
    # 取回来的全是已有的日子：新增 0 行，文件不能被重写（13 张表里最贵的一张）。
    added = append_prices(store, _rows("000001", ["2025-12-30", "2025-12-31"]))
    assert added == 0
    assert path.stat().st_mtime_ns == before


def test_missing_columns_are_refused(store):
    with pytest.raises(CacheError):
        append_prices(store, pd.DataFrame([{"date": "2026-01-02", "code": "000001"}]))


def test_a_gap_that_is_all_weekend_is_not_fetched(tmp_path):
    """缺口两端都落在周六周日时，一只都不问。

    2026-11-15（周日）实测过一次：缺口 11-14~11-15，四五千只票各问一遍空数据，
    **1,005.8 秒**之后回来一句"4,944 只无数据（未上市/停牌/退市）"——整张股票池
    被写成退市的口气。周末交易所不开，这一段必然取不到东西，问题不在源端。
    """
    s = ParquetStore(tmp_path)
    atomic_write_frame(_rows("000001", ["2026-01-02"]), s.table_path("prices"))   # 周五
    atomic_write_frame(pd.DataFrame([
        {"code": "000001", "name": "平安银行", "list_date": pd.Timestamp("1991-04-03"),
         "delist_date": pd.NaT, "board": "主板"},
    ]), s.table_path("universe"))
    path = s.table_path("prices")
    before = path.stat().st_mtime_ns

    result = update(s, end=date(2026, 1, 4),                       # 周日
                    fetch=lambda *a: pytest.fail("全在周末的缺口不该取数"))
    assert result.skipped and result.rows == 0
    assert "周末" in result.note
    assert path.stat().st_mtime_ns == before


def test_a_monday_gap_is_still_fetched(tmp_path):
    """跳周末不能顺手把周一也跳掉：缺口里只要有一个工作日就照常问。

    这条是上一条的对手方。守卫改成"周末也跳"很容易写过头——那种错要到某个周一
    16:30 才发作，表现是"没有新的一天"，与节假日同形。
    """
    s = ParquetStore(tmp_path)
    atomic_write_frame(_rows("000001", ["2026-01-02"]), s.table_path("prices"))   # 周五
    atomic_write_frame(pd.DataFrame([
        {"code": "000001", "name": "平安银行", "list_date": pd.Timestamp("1991-04-03"),
         "delist_date": pd.NaT, "board": "主板"},
    ]), s.table_path("universe"))
    asked: list[tuple[str, str]] = []

    def fetch(code, start, end):
        asked.append((start, end))
        return _rows(code, ["2026-01-05"])

    result = update(s, end=date(2026, 1, 5), fetch=fetch)          # 周一
    assert asked == [("2026-01-03", "2026-01-05")]                 # 周六起，含周一
    assert result.rows == 1 and last_cached(s) == date(2026, 1, 5)


def test_one_weekend_plus_one_weekday_is_still_one_day():
    """交易所通道的"只补一天"，判的是工作日，不是日历天。

    缺口按日历算（`gap` 给 last+1 ~ end），所以 11-28 周六 ~ 11-30 周一在日历上是
    三天。若用 `start != stop` 去拦多日缺口，**每一个周一都会被拦下来**——主链路
    停摆，而且看起来像"更严格"。这条用例就是那一次的教训。
    """
    assert single_weekday(date(2026, 11, 28), date(2026, 11, 30)) == date(2026, 11, 30)
    assert single_weekday(date(2026, 11, 27), date(2026, 11, 27)) == date(2026, 11, 27)
    # 全在周末：没有可以取的日子（不是"一天"，是零天）。
    assert single_weekday(date(2026, 11, 28), date(2026, 11, 29)) is None
    # 跨了两个工作日：这才是真正要人工补的缺口。
    assert single_weekday(date(2026, 11, 26), date(2026, 11, 30)) is None


def test_one_failing_code_does_not_stop_the_others(store):
    def fetch(code, start, end):
        if code == "000002":
            raise RuntimeError("源端超时")
        return _rows(code, ["2026-01-02"])

    store.replace("universe", pd.concat([
        store.frame("universe"),
        pd.DataFrame([{"code": "000002", "name": "万科A", "list_date": pd.Timestamp("1991-01-29"),
                       "delist_date": pd.NaT, "board": "主板"}]),
    ], ignore_index=True))

    result = update(store, end=date(2026, 1, 2), fetch=fetch)
    assert result.rows == 1 and result.codes == 1
    assert "000002" in result.note


# ---------------------------------------------------------------- 证据
# 证据回答的问题与日志不同：日志说"跑没跑"，证据说"落进库的这批行是哪次取回来的"。
# 所以它必须与落盘同行，且能独立复核。


def test_evidence_records_the_rows_that_landed(store, tmp_path):
    fetched: dict[str, str] = {}

    def fetch(code, start, end):
        frame = _rows(code, ["2026-01-02"])
        fetched["digest"] = rows_digest(frame)
        return frame

    evidence_dir = tmp_path / "cache"
    result = update(store, end=date(2026, 1, 2), fetch=fetch, evidence_dir=evidence_dir)

    path = Path(result.evidence)
    # 文件名用缺口首日：一天一跳时就是那天，补多天时也不会互相覆盖。
    assert path == evidence_dir / "evidence" / "bars" / "2026-01-01.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["verdict"] == "ok"
    assert payload["result"]["rows"] == 1
    assert payload["params"]["start"] == "2026-01-01"
    # 指纹三方一致：写进证据的、返回给调用方的、按取回内容重算的。
    assert payload["content_sha256"] == result.digest == fetched["digest"]


def test_evidence_that_cannot_be_written_stops_the_round(store, tmp_path):
    """先写证据再落盘：证据坏了，prices 不能动。

    反过来（先落盘）会出现"数据进了库、这一轮记成失败"，而缺口已经被补平，
    下一跳不会重取，那份数据就永远没有证据。
    """
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    before = len(store.frame("prices"))

    with pytest.raises(CacheError, match="证据"):
        update(store, end=date(2026, 1, 2),
               fetch=lambda code, start, end: _rows(code, ["2026-01-02"]),
               evidence_dir=blocker)

    assert len(store.frame("prices")) == before


def test_the_digest_does_not_depend_on_row_order():
    frame = _rows("000001", ["2026-01-02", "2026-01-05"])
    assert rows_digest(frame) == rows_digest(frame.iloc[::-1]) != ""
    # 空帧给空串而不是空串的 sha256：让"没取到"在证据里看得出来。
    assert rows_digest(pd.DataFrame()) == ""


def test_a_round_that_brought_nothing_is_not_called_ok(store, tmp_path):
    result = update(store, end=date(2026, 1, 2),
                    fetch=lambda *a: None, evidence_dir=tmp_path)
    assert result.rows == 0
    assert "0 行且无失败" in result.note
    payload = json.loads(Path(result.evidence).read_text(encoding="utf-8"))
    assert payload["verdict"] == "empty"
