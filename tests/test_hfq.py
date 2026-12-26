# Copyright https://aquantai.hongsu.top/

"""后复权衔接（`data/sources/hfq.py`）的边界测试。

这块代码只有一条判据：**除权日之外，推算值必须与缓存一模一样**。所以用例也都围着
"哪些差是预期的、哪些不是"写：

* 无除权日汇率不变，`hfq = raw × F`；
* 除权日按"前收"的比值滚因子，除权日本身不需要分红表——这是整条路线的立身之本；
* 前收只差半个报价单位以内是四舍五入，不是除权，不能被当成除权放过去；
* 缓存里的除权日旧值与推算值不一致属于**预期**，其余任何不一致都必须算失败。

不联网，全部用临时目录里的 parquet。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from data.cache import ParquetStore, atomic_write_frame
from data.sources import hfq

DAY = "2026-11-27"
PREV = "2026-11-26"


def _anchor(codes, *, close, raw=10.0) -> pd.DataFrame:
    """构造锚点行：`close` 可以是标量或与 codes 等长的序列。"""
    closes = np.broadcast_to(np.asarray(close, dtype=float), (len(codes),))
    return pd.DataFrame({
        "date": pd.Timestamp(PREV), "code": list(codes),
        "open": closes, "high": closes, "low": closes, "close": closes,
        "close_raw": raw, "prev_close_raw": raw, "amount": 1.0,
    })


def _today(rows) -> pd.DataFrame:
    return pd.DataFrame([{"date": pd.Timestamp(DAY), **row} for row in rows])


def _bar(code, *, close_raw, prev_close_raw, open_=None, high=None, low=None) -> dict:
    return {
        "code": code,
        "open": close_raw if open_ is None else open_,
        "high": close_raw if high is None else high,
        "low": close_raw if low is None else low,
        "close_raw": close_raw,
        "prev_close_raw": prev_close_raw,
        "volume": 1_000.0,
        "amount": 10_000.0,
    }


def test_no_corporate_action_rolls_the_factor_forward():
    """前收等于昨收：因子不动，四价整列乘同一个数。"""
    raw = _today([_bar("000001", close_raw=10.5, prev_close_raw=10.0)])
    roll = hfq.roll_factors(raw, _anchor(["000001"], close=20.0))

    assert roll.factors["000001"] == pytest.approx(2.0)
    assert roll.ex_rights == [] and roll.missing == []

    out = hfq.to_hfq(raw, roll.factors).iloc[0]
    # 10.5 不复权，因子 2 → 21.0 后复权。逐一验四列，别只验 close。
    for col in hfq.HFQ_COLUMNS:
        assert out[col] == pytest.approx(21.0)
    assert out["close_raw"] == pytest.approx(10.5)


def test_ex_rights_is_one_ratio_from_the_prev_close():
    """10 送 1：前收 10.0 → 9.0909…，因子按这个比值放大，除权日序列不断。

    这里断言的是**恒等式**而不是某个数：hfq_t / hfq_{t-1} 必须等于 close_raw_t /
    prev_close_raw_t。只要这条成立，就不需要分红表——前收已经替我们算好了。
    """
    anchor = _anchor(["000002"], close=30.0)          # F_{t-1} = 3
    raw = _today([_bar("000002", close_raw=9.5, prev_close_raw=9.090909)])
    roll = hfq.roll_factors(raw, anchor)

    assert roll.ex_rights == ["000002"]
    f = roll.factors["000002"]
    # F_t = F_{t-1} × close_raw_{t-1} / prev_close_raw_t = 3 × 10 / 9.0909…
    assert f == pytest.approx(3.0 * 10.0 / 9.090909, rel=1e-9)

    out = hfq.to_hfq(raw, roll.factors).iloc[0]
    true_return = 9.5 / 9.090909
    assert out["close"] / anchor["close"].iloc[0] == pytest.approx(true_return, rel=1e-6)


def test_rounding_is_not_an_ex_rights_event():
    """前收与昨收只差 1 分钱（小票四舍五入），不能按除权处理。"""
    raw = _today([_bar("000003", close_raw=10.0, prev_close_raw=10.004)])
    roll = hfq.roll_factors(raw, _anchor(["000003"], close=10.0))

    assert roll.ex_rights == []
    assert roll.factors["000003"] == pytest.approx(1.0 / 1.0004)


def test_missing_anchor_is_loud_not_defaulted():
    """没有历史就抛：默认给 1 会让一只老票在某天忽然跳一下，而且不报错。"""
    raw = _today([_bar("000001", close_raw=10.0, prev_close_raw=10.0),
                  _bar("600999", close_raw=8.0, prev_close_raw=8.0)])
    with pytest.raises(hfq.MissingAnchor) as exc:
        hfq.roll_factors(raw, _anchor(["000001"], close=10.0))

    assert exc.value.codes == ["600999"]
    assert "600999" in str(exc.value)


def test_default_is_for_new_listings_only():
    """显式给 1.0 时，缺锚点的那只按"当天不复权"处理，已锚定的那只不受影响。"""
    raw = _today([_bar("000001", close_raw=10.0, prev_close_raw=10.0),
                  _bar("301999", close_raw=8.0, prev_close_raw=8.0)])
    roll = hfq.roll_factors(raw, _anchor(["000001"], close=20.0), default=1.0)

    assert roll.missing == ["301999"]
    assert roll.factors["000001"] == pytest.approx(2.0)
    assert roll.factors["301999"] == pytest.approx(1.0)


def test_a_suspended_row_stays_empty():
    """停牌日有行没有价：换算后仍然是空，不填 0、不沿用昨收。"""
    raw = pd.DataFrame([{
        "date": pd.Timestamp(DAY), "code": "000001", "open": np.nan, "high": np.nan,
        "low": np.nan, "close_raw": np.nan, "prev_close_raw": np.nan,
        "volume": 0.0, "amount": 0.0,
    }])
    roll = hfq.roll_factors(raw, _anchor(["000001"], close=20.0), default=1.0)
    out = hfq.to_hfq(raw, roll.factors).iloc[0]

    assert pd.isna(out["close"]) and pd.isna(out["open"])


def test_output_columns_match_the_published_table():
    raw = _today([_bar("000001", close_raw=10.0, prev_close_raw=10.0)])
    out = hfq.to_hfq(raw, hfq.roll_factors(raw, _anchor(["000001"], close=10.0)).factors)

    assert list(out.columns) == ["date", "code", "open", "high", "low", "close",
                                 "close_raw", "prev_close_raw", "volume", "amount"]
    # 与存量一致：价格与量额都是 float32，否则每天落盘都会和上一批 dtype 不同。
    for col in ("open", "high", "low", "close", "close_raw", "volume", "amount"):
        assert out[col].dtype == np.float32, col


def _write_cache(root, prices: pd.DataFrame) -> None:
    atomic_write_frame(prices, ParquetStore(root).table_path("prices"))


def _write_evidence(root, frame: pd.DataFrame) -> None:
    atomic_write_frame(frame, root / "evidence" / "szse" / f"{DAY}.parquet")


def test_verify_treats_an_ex_rights_gap_as_expected(tmp_path):
    """缓存里的除权日旧因子：不一致，但不算失败。"""
    cached = pd.concat([
        _anchor(["000001", "000002"], close=[20.0, 30.0]),
        pd.DataFrame([
            {"date": pd.Timestamp(DAY), "code": "000001", "open": 21.0, "high": 21.0,
             "low": 21.0, "close": 21.0, "close_raw": 10.5, "prev_close_raw": 10.0,
             "amount": 1.0},
            {"date": pd.Timestamp(DAY), "code": "000002", "open": 27.0, "high": 27.0,
             "low": 27.0, "close": 27.0, "close_raw": 9.0, "prev_close_raw": 9.0,
             "amount": 1.0},
        ]),
    ])
    _write_cache(tmp_path, cached)
    _write_evidence(tmp_path, _today([
        _bar("000001", close_raw=10.5, prev_close_raw=10.0),
        # 除权：前收 10.0 → 9.0，缓存按旧因子 3 存的是 27.0，实际应为 30.0
        _bar("000002", close_raw=9.0, prev_close_raw=9.0),
    ]))

    result = hfq.verify(tmp_path, DAY)

    assert result["rows"] == 2
    assert result["ex_rights"] == ["000002"]
    assert result["counts"]["close"] == 1
    # 除权那处不一致被归到 expected，硬失败为零 —— CLI 因此退出 0。
    assert result["hard_mismatches"] == 0
    assert result["samples"]["close"][0]["ex_rights"] is True


def test_verify_counts_a_plain_deviation_as_a_hard_failure(tmp_path):
    """前收没变却对不上：推导本身错了，必须退出非零。"""
    cached = pd.concat([
        _anchor(["000001"], close=20.0),
        pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "000001", "open": 20.0,
                       "high": 20.0, "low": 20.0, "close": 20.0, "close_raw": 10.0,
                       "prev_close_raw": 10.0, "amount": 1.0}]),
    ])
    _write_cache(tmp_path, cached)
    # 13.0 应为 21.0，差 8%；四列全给同一个值，硬失败按列计。
    _write_evidence(tmp_path, _today([_bar("000001", close_raw=10.5, prev_close_raw=10.0)]))

    result = hfq.verify(tmp_path, DAY)

    assert result["ex_rights"] == []
    assert result["hard_mismatches"] == len(hfq.HFQ_COLUMNS)
    assert result["samples"]["close"][0] == {
        "code": "000001", "rolled": pytest.approx(21.0),
        "cached": pytest.approx(20.0), "ex_rights": False,
    }


def test_verify_skips_an_empty_row_when_picking_the_anchor(tmp_path):
    """停牌那天缓存里也有行，只是四价为空。锚点必须往前找，否则整只票被报成"缺锚点"。"""
    cache = pd.concat([
        _anchor(["000001"], close=20.0).assign(date=pd.Timestamp("2026-11-25")),
        pd.DataFrame([{"date": pd.Timestamp(PREV), "code": "000001", "open": np.nan,
                       "high": np.nan, "low": np.nan, "close": np.nan,
                       "close_raw": np.nan, "prev_close_raw": np.nan, "amount": 0.0}]),
        pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "000001", "open": 21.0,
                       "high": 21.0, "low": 21.0, "close": 21.0, "close_raw": 10.5,
                       "prev_close_raw": 10.0, "amount": 1.0}]),
    ])
    _write_cache(tmp_path, cache)
    _write_evidence(tmp_path, _today([
        _bar("000001", close_raw=10.5, prev_close_raw=10.0),
    ]))

    result = hfq.verify(tmp_path, DAY)

    # 锚点是 11-25 那行（F=2），不是 11-26 的空行：不应报缺锚点，也不应报不一致。
    assert result["missing"] == []
    assert result["rows"] == 1
    assert result["hard_mismatches"] == 0


def test_verify_ignores_a_suspended_target_day(tmp_path):
    """目标日本身停牌（缓存行为空）时，相对差算不出来，不该被算成硬失败。"""
    cache = pd.concat([
        _anchor(["000001"], close=20.0),
        pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "000001", "open": np.nan,
                       "high": np.nan, "low": np.nan, "close": np.nan,
                       "close_raw": np.nan, "prev_close_raw": np.nan, "amount": 0.0}]),
    ])
    _write_cache(tmp_path, cache)
    _write_evidence(tmp_path, _today([
        _bar("000001", close_raw=10.5, prev_close_raw=10.0),
    ]))

    result = hfq.verify(tmp_path, DAY)
    assert result["hard_mismatches"] == 0


def test_verify_without_landed_rows_fails_loudly(tmp_path, monkeypatch):
    # 兜底会去找 `research/cache` 的真实证据，测试里必须掐掉，否则这条用例会因为
    # 真机上真有 11-27 的证据而"通过"。
    monkeypatch.setattr(hfq, "EVIDENCE", tmp_path / "nowhere")
    _write_cache(tmp_path, _anchor(["000001"], close=20.0))
    with pytest.raises(FileNotFoundError):
        hfq.verify(tmp_path, DAY)


def test_verify_uses_the_fetch_side_evidence_for_the_published_copy(tmp_path,
                                                                   monkeypatch):
    """发布副本里没有证据：去取数侧找，而不是"这天没法校验"。"""
    staging = tmp_path / "staging"
    atomic_write_frame(_today([_bar("000001", close_raw=10.5, prev_close_raw=10.0)]),
                       staging / "evidence" / "szse" / f"{DAY}.parquet")
    monkeypatch.setattr(hfq, "EVIDENCE", staging)

    published = tmp_path / "published"
    _write_cache(published, pd.concat([
        _anchor(["000001"], close=20.0),
        pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "000001", "open": 21.0,
                       "high": 21.0, "low": 21.0, "close": 21.0, "close_raw": 10.5,
                       "prev_close_raw": 10.0, "amount": 1.0}]),
    ]))

    result = hfq.verify(published, DAY)
    assert result["rows"] == 1 and result["hard_mismatches"] == 0


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hfq, "EVIDENCE", tmp_path / "nowhere")
    _write_cache(tmp_path, _anchor(["000001"], close=20.0))
    # 没有落盘行 → 2（无法校验），不是 0，也不是崩栈。
    assert hfq.main(["--verify", DAY, "--cache", str(tmp_path)]) == 2
    assert "无法校验" in capsys.readouterr().out

    _write_evidence(tmp_path, _today([_bar("000001", close_raw=10.5, prev_close_raw=10.0)]))
    _write_cache(tmp_path, pd.concat([
        _anchor(["000001"], close=20.0),
        pd.DataFrame([{"date": pd.Timestamp(DAY), "code": "000001", "open": 21.0,
                       "high": 21.0, "low": 21.0, "close": 21.0, "close_raw": 10.5,
                       "prev_close_raw": 10.0, "amount": 1.0}]),
    ]))
    assert hfq.main(["--verify", DAY, "--cache", str(tmp_path)]) == 0
    assert "零误差" in capsys.readouterr().out
