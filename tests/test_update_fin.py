# Copyright https://aquantai.hongsu.top/

"""按季财务增量（`data/update_fin.py`）的硬约束。

与行情增量（test_update.py）同一套纪律，只是缺口按**报告期**而不是交易日：
缺口怎么算、并库去重保留哪一版、第二次跑是否真的不动文件、取数失败怎么报。

这里不联网：巨潮取数换成假的，被测的是"清单与季度窗口怎么传、结果怎么分类"。
口径推导本身（roe_ttm/bps/季度子集）在 research/test_invariants.py 里钉。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from data.cache import CacheError, ParquetStore, atomic_write_frame
from data.update_fin import (
    CASHFLOW_REBUILD_START,
    append_cashflow,
    append_fundamentals,
    cashflow_gap,
    cli,
    cninfo_fin_source,
    fin_gap,
    last_cashflow_stat,
    last_stat_cached,
    quarter_end,
    quarters_after,
    resolve_codes,
    update_cashflow,
    update_fundamentals,
)

FUND_COLS = ["code", "ann_date", "stat_date", "roe_ttm", "debt_ratio", "eps_ttm", "bps"]
CASH_COLS = ["code", "ann_date", "stat_date", "cfo_or", "cfo_np"]


def _fund(code: str, stat: str, ann: str, roe: float = 0.10) -> dict:
    return {"code": code, "ann_date": pd.Timestamp(ann), "stat_date": pd.Timestamp(stat),
            "roe_ttm": roe, "debt_ratio": 0.4, "eps_ttm": roe * 50, "bps": 50.0,
            "total_share": 1e9, "float_share": 1e9}


def _frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)[FUND_COLS + ["total_share", "float_share"]]


def _cash(code: str, stat: str, ann: str, cfo_or: float, cfo_np: float) -> dict:
    return {"code": code, "ann_date": pd.Timestamp(ann), "stat_date": pd.Timestamp(stat),
            "cfo_or": cfo_or, "cfo_np": cfo_np}


def _cash_frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)[CASH_COLS]


@pytest.fixture()
def store(tmp_path) -> ParquetStore:
    s = ParquetStore(tmp_path)
    atomic_write_frame(_frame([
        _fund("600000", "2025-09-30", "2025-10-30", 0.09),
        _fund("600000", "2025-12-31", "2026-03-30", 0.10),
    ]), s.table_path("fundamentals"))
    atomic_write_frame(pd.DataFrame([
        {"code": "600000", "name": "浦发银行", "list_date": pd.Timestamp("1999-11-10"),
         "delist_date": pd.NaT, "board": "主板"},
        {"code": "000001", "name": "平安银行", "list_date": pd.Timestamp("1991-04-03"),
         "delist_date": pd.NaT, "board": "主板"},
    ]), s.table_path("universe"))
    return s


# ---------------------------------------------------------------- 缺口
def test_quarter_end_maps_the_four_stat_dates():
    assert quarter_end(2026, 1) == date(2026, 3, 31)
    assert quarter_end(2026, 2) == date(2026, 6, 30)
    assert quarter_end(2026, 3) == date(2026, 9, 30)
    assert quarter_end(2026, 4) == date(2026, 12, 31)


def test_quarters_after_is_left_open_right_closed():
    """缓存已有的最新报告期不重取（左开），目标报告期要取到（右闭）。"""
    assert quarters_after(date(2025, 12, 31), date(2026, 9, 30)) == [
        (2026, 1), (2026, 2), (2026, 3)]
    assert quarters_after(date(2026, 3, 31), date(2026, 9, 30)) == [(2026, 2), (2026, 3)]
    assert quarters_after(date(2026, 9, 30), date(2026, 9, 30)) == []
    # 跨年：2025Q4 之后到 2026Q1
    assert quarters_after(date(2025, 9, 30), date(2026, 3, 31)) == [(2025, 4), (2026, 1)]


def test_last_stat_cached_reads_the_max(store):
    assert last_stat_cached(store) == date(2025, 12, 31)


def test_fin_gap_is_none_when_covered(store):
    assert fin_gap(store, date(2025, 12, 31)) is None
    assert fin_gap(store, date(2025, 6, 30)) is None
    assert fin_gap(store, date(2026, 9, 30)) == (date(2025, 12, 31), date(2026, 9, 30))


def test_fin_gap_refuses_an_empty_cache(tmp_path):
    """增量只能补缺口，不能凭空建库——空缓存要报成缓存错误，不是静默取全量。"""
    bare = ParquetStore(tmp_path)
    with pytest.raises(CacheError, match="空"):
        fin_gap(bare, date(2026, 9, 30))


# ---------------------------------------------------------------- 并库去重
def test_append_keeps_the_latest_announcement_per_report_period(store):
    """同一 (code, stat_date) 只留公告日最新的一版：下游 one_to_one 合并才不会炸。"""
    new = _frame([
        _fund("600000", "2025-12-31", "2026-08-30", 0.20),   # 更正：覆盖旧值
        _fund("600000", "2026-03-31", "2026-04-28", 0.15),   # 新报告期
    ])
    added = append_fundamentals(store, new)
    assert added == 1                                       # 更正不增行，新季度增 1 行
    out = store.frame("fundamentals")
    assert len(out) == 3
    assert not out.duplicated(["code", "stat_date"]).any()
    corrected = out[out["stat_date"] == pd.Timestamp("2025-12-31")].iloc[0]
    assert corrected["roe_ttm"] == 0.20                     # 最新公告胜出
    assert corrected["ann_date"] == pd.Timestamp("2026-08-30")


def test_append_zfills_code_and_sorts(store):
    new = _frame([_fund("1", "2026-03-31", "2026-04-28")])  # 代码不足 6 位
    append_fundamentals(store, new)
    out = store.frame("fundamentals")
    assert "000001" in set(out["code"])
    assert out["code"].is_monotonic_increasing


def test_identical_rows_do_not_rewrite_the_file(store):
    """取回来的全是已有报告期：新增 0 行，文件不能被重写（幂等的零成本退出）。"""
    path = store.table_path("fundamentals")
    before = path.stat().st_mtime_ns
    added = append_fundamentals(store, _frame([_fund("600000", "2025-12-31", "2026-03-30", 0.10)]))
    assert added == 0
    assert path.stat().st_mtime_ns == before


def test_append_refuses_missing_columns(store):
    with pytest.raises(CacheError, match="缺少列"):
        append_fundamentals(store, pd.DataFrame([{"code": "600000", "stat_date": "2026-03-31"}]))


def test_append_empty_frame_is_zero(store):
    assert append_fundamentals(store, pd.DataFrame()) == 0
    assert append_fundamentals(store, None) == 0


# ---------------------------------------------------------------- update 状态
def test_update_no_gap_is_zero_cost(store):
    result = update_fundamentals(store, end_stat=date(2025, 12, 31))
    assert result["status"] == "no-gap" and result["rows_added"] == 0


def test_update_dry_run_writes_nothing(store):
    path = store.table_path("fundamentals")
    before = path.stat().st_mtime_ns
    new = _frame([_fund("600000", "2026-03-31", "2026-04-28")])
    result = update_fundamentals(store, end_stat=date(2026, 9, 30), frame=new, dry_run=True)
    assert result["status"] == "dry-run" and result["rows_added"] == 0
    assert result["planned_rows"] == 1
    assert path.stat().st_mtime_ns == before


def test_update_appended(store):
    new = _frame([
        _fund("600000", "2026-03-31", "2026-04-28"),
        _fund("600000", "2026-06-30", "2026-08-30"),
    ])
    result = update_fundamentals(store, end_stat=date(2026, 9, 30), frame=new)
    assert result["status"] == "appended" and result["rows_added"] == 2
    assert result["stat_max"] == "2026-06-30"
    assert last_stat_cached(store) == date(2026, 6, 30)


def test_update_gap_but_no_frame_is_no_new_rows(store):
    """有缺口但取数由调用方负责、这次没给新行：no-new-rows，不是失败。"""
    result = update_fundamentals(store, end_stat=date(2026, 9, 30), frame=None)
    assert result["status"] == "no-new-rows" and result["rows_added"] == 0


def test_resolve_codes_sorts_dedupes_and_limits(store):
    assert resolve_codes(store) == ["000001", "600000"]
    assert resolve_codes(store, limit=1) == ["000001"]
    assert resolve_codes(store, ["600000", "600000", "000001"]) == ["000001", "600000"]


def test_resolve_codes_refuses_without_universe(tmp_path):
    with pytest.raises(CacheError, match="universe"):
        resolve_codes(ParquetStore(tmp_path))


# ---------------------------------------------------------------- 现金流（独立表）
def test_cashflow_gap_is_computed_apart_from_fundamentals(store, tmp_path):
    """两张表的缺口各算各的：指标表已齐时现金流可能还有一大段。

    `rebuild=True` 不看缓存到哪儿，一律从源端能复算的最早期（2021Q4）重来——换口径
    只能这么做，增量永远够不到缝左侧。
    """
    assert cashflow_gap(store, date(2026, 9, 30)) == (CASHFLOW_REBUILD_START, date(2026, 9, 30))
    assert cashflow_gap(store, date(2025, 1, 1), rebuild=True)[0] == CASHFLOW_REBUILD_START
    atomic_write_frame(_cash_frame([
        _cash("600000", "2025-09-30", "2025-10-30", 0.42, 1.30),
    ]), store.table_path("cashflow"))
    assert last_cashflow_stat(store) == date(2025, 9, 30)
    assert cashflow_gap(store, date(2026, 3, 31)) == (date(2025, 9, 30), date(2026, 3, 31))
    assert cashflow_gap(store, date(2025, 9, 30)) is None
    assert cashflow_gap(store, date(2025, 9, 30), rebuild=True) == (
        CASHFLOW_REBUILD_START, date(2025, 9, 30))


def test_append_cashflow_never_rewrites_before_the_seam(store):
    """缝左侧是旧快照：一行不动。缝右侧同一报告期以新口径为准。"""
    atomic_write_frame(_cash_frame([
        _cash("600000", "2021-06-30", "2021-08-28", 0.11, 0.90),   # 旧快照，缝左侧
        _cash("600000", "2021-12-31", "2022-03-30", 0.12, 0.91),   # 旧快照，正好在缝右侧
        _cash("600000", "2025-12-31", "2026-03-30", 0.40, 1.20),   # 旧值
    ]), store.table_path("cashflow"))
    counts = append_cashflow(store, _cash_frame([
        _cash("600000", "2021-12-31", "2022-03-30", 0.99, 1.99),
        _cash("600000", "2022-03-31", "2022-04-28", 0.30, 1.10),
        _cash("600000", "2025-12-31", "2026-03-30", 0.99, 1.99),
    ]), since=CASHFLOW_REBUILD_START)
    out = store.frame("cashflow").set_index(["code", "stat_date"])
    assert out.loc[("600000", pd.Timestamp("2021-06-30")), "cfo_or"] == 0.11   # 没被改
    assert out.loc[("600000", pd.Timestamp("2021-12-31")), "cfo_or"] == 0.99   # 缝右侧换新口径
    assert out.loc[("600000", pd.Timestamp("2025-12-31")), "cfo_np"] == 1.99
    assert out.loc[("600000", pd.Timestamp("2022-03-31")), "cfo_or"] == 0.30
    assert len(out) == 4
    assert counts["rows_added"] == 1 and counts["replaced"] == 2 and counts["kept_old"] == 0


def test_append_cashflow_keeps_old_rows_it_cannot_replace(store):
    """新通道没覆盖到的旧行要留着：删掉等于把"这一期有数据"抹成"从来没有"。"""
    atomic_write_frame(_cash_frame([
        _cash("600000", "2022-06-30", "2022-08-30", 0.21, 0.95),
    ]), store.table_path("cashflow"))
    counts = append_cashflow(store, _cash_frame([
        _cash("600000", "2022-09-30", "2022-10-30", 0.22, 0.96),
    ]), since=CASHFLOW_REBUILD_START)
    assert counts == {"rows_added": 1, "replaced": 0, "kept_old": 1,
                      "dropped_before_seam": 0}
    out = store.frame("cashflow")
    assert set(out["stat_date"].dt.strftime("%Y-%m-%d")) == {"2022-06-30", "2022-09-30"}


def test_append_cashflow_drops_rows_before_the_seam(store):
    """调用方多取了缝左侧的期（巨潮只有 5 个年度，取不到才是常态）：丢弃并记数。"""
    counts = append_cashflow(store, _cash_frame([
        _cash("600000", "2019-12-31", "2020-03-30", 0.10, 0.80),
        _cash("600000", "2021-12-31", "2022-03-30", 0.12, 0.91),
    ]), since=CASHFLOW_REBUILD_START)
    assert counts["dropped_before_seam"] == 1 and counts["rows_added"] == 1
    assert set(store.frame("cashflow")["stat_date"].dt.strftime("%Y-%m-%d")) == {"2021-12-31"}


def test_append_cashflow_refuses_missing_columns(store):
    with pytest.raises(CacheError, match="缺少列"):
        append_cashflow(store, pd.DataFrame([{"code": "600000", "stat_date": "2022-03-31"}]),
                        since=CASHFLOW_REBUILD_START)


def test_update_cashflow_reports_rebuild_counts(store):
    new = _cash_frame([
        _cash("600000", "2021-12-31", "2022-03-30", 0.12, 0.91),
        _cash("600000", "2026-03-31", "2026-04-28", 0.15, 1.05),
    ])
    result = update_cashflow(store, end_stat=date(2026, 3, 31), frame=new, rebuild=True)
    assert result["status"] == "appended" and result["rows_added"] == 2
    assert result["stat_max"] == "2026-03-31"
    assert result["since"] == str(CASHFLOW_REBUILD_START)
    again = update_cashflow(store, end_stat=date(2026, 3, 31), frame=new)
    assert again["status"] == "no-gap" and again["rows_added"] == 0


def test_update_cashflow_gap_but_no_frame_is_never_appended(store):
    """有缺口却没给数：状态叫 no-data，不叫 appended。缺口就是缺口。"""
    result = update_cashflow(store, end_stat=date(2026, 9, 30))
    assert result["status"] == "no-data" and result["rows_added"] == 0


# ---------------------------------------------------------------- 巨潮通道
def test_cninfo_source_yields_fundamentals_and_classified_summary(monkeypatch):
    """`{fundamentals, cashflow, summary}`，且 summary 带分类清单。

    同形是硬要求：`update_fundamentals` / `update_cashflow` 与 CLI 不该知道数据从哪来，
    也不该分两次去源端——现金流是和指标表**同一次往返**取回来的。
    """
    from data.sources import cninfo_fin

    seen: dict = {}
    frame = _frame([_fund("600000", "2026-03-31", "2026-04-28")])
    cash = _cash_frame([_cash("600000", "2026-03-31", "2026-04-28", 0.30, 1.10)])

    def fake_fetch(codes, quarters, *, workers=None):
        seen.update(codes=codes, quarters=quarters, workers=workers)
        return cninfo_fin.Run(frame=frame, periods=[date(2026, 3, 31)], cash=cash,
                              missing=["000003"], undated=["000004"])

    monkeypatch.setattr("data.sources.cninfo_fin.fetch_quarters", fake_fetch)
    with cninfo_fin_source(["600000", "000003"], [(2026, 1)]) as source:
        assert len(source["fundamentals"]) == 1
        assert len(source["cashflow"]) == 1
        summary = source["summary"]
    assert summary["rows"] == 1 and summary["cashflow_rows"] == 1
    assert summary["missed"] == ["000003"] and summary["undated"] == ["000004"]
    assert summary["failed"] == []
    assert seen["codes"] == ["600000", "000003"]
    assert seen["quarters"] == [(2026, 1)]
    assert seen["workers"] == cninfo_fin.WORKERS


def test_cninfo_source_refuses_an_empty_window_or_an_unknown_universe():
    with pytest.raises(CacheError, match="季度窗口为空"):
        with cninfo_fin_source(["600000"], []):
            pass
    # 它不派生股票池：没有清单就是没活干，不能悄悄取全市场。
    with pytest.raises(CacheError, match="具体代码清单"):
        with cninfo_fin_source(None, [(2026, 1)]):
            pass


def test_cli_runs_cninfo_and_refuses_a_removed_source(monkeypatch, tmp_path, store):
    """**不许有第二条通道可退**：只跑巨潮，`--source legacy` 让 argparse 直接拒绝。"""
    called: list[str] = []

    @contextmanager
    def _ctx(codes, quarters):
        called.append("cninfo")
        yield {"fundamentals": pd.DataFrame(), "cashflow": pd.DataFrame(),
               "summary": {"rows": 0, "cashflow_rows": 0, "missed": [], "failed": []}}

    monkeypatch.setattr("data.update_fin.cninfo_fin_source", _ctx)
    monkeypatch.setattr("core.settings.load_settings", lambda cfg=None: SimpleNamespace(
        paths=SimpleNamespace(root=tmp_path, raw_cache=None, data_store=tmp_path)))

    assert cli(["--end-stat", "2026-09-30", "--cache", str(tmp_path)]) == 0
    assert called == ["cninfo"]
    with pytest.raises(SystemExit):
        cli(["--end-stat", "2026-09-30", "--cache", str(tmp_path),
             "--source", "legacy"])
    assert called == ["cninfo"]
