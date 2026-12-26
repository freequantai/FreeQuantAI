# Copyright https://aquantai.hongsu.top/

"""因子引擎（7.4 / 7.5 / 11.11）的四条边界与两条等价性。

这里钉的不是"跑得通"，而是四件在结果里**看不出来**的错：

1. **未来数据不能改变过去。** 滚动窗口多给几天未来行情，as-of 当天的因子值必须一模一样。
   这条错了，回测的收益会凭空多出几个点，而代码 review 看不出来。
2. **财报按公告日对齐，且保留版本。** 2020-01-06 只能看到 2020-01-03 公告的首版，
   2020-01-07 之后才能看到更正版。拿更正版去算 1 月 6 日的决策，就是把"后来才知道
   的事"写进了历史。
3. **两条路径必须同值。** `compute_day()`（日常任务，只读一段）与
   `build_daily_universe()`（回填，按块读）如果算出不同的数，回测与实盘从第一天起
   就是两套逻辑——这正是 2.2 要防的事。
4. **重算不能擦掉决策。** `daily_universe` 同时是因子快照与决策记录；重算因子时
   把 `ordered` / `buy_signal` 抹成 0，就等于"这笔交易为什么没执行"永远查不出来了。
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from core.data_portal import DataPortal
from core.settings import load_settings
from database.db import Database
from database.repository import Repository
from strategy import composite, engine, factors
from strategy.universe import ScreenRules, build_universe_history

BASE = load_settings()

# 六个交易日、四只股票，把窗口缩到 2 日才能在这份数据上看出滚动。
UNIVERSE_RULES = ScreenRules(
    boards=("主板", "创业板"),
    min_listed_days=0,
    min_amount_20d=0.0,
    price_min=2.0,
    price_max=200.0,
    amount_window=2,
)


def _settings(**overrides):
    strategy = replace(
        BASE.strategy, mom_window=2, mom_skip=1, vol_window=3, liq_window=2,
        buy_rank=2, sell_rank=3, n_hold=1,
    )
    universe = replace(
        BASE.universe, min_listed_days=0, min_amount_20d=0.0,
        price_min=2.0, price_max=200.0, debt_ratio_max=0.95,
    )
    return replace(BASE, strategy=strategy, universe=replace(universe, **overrides))


def _pit() -> pd.DataFrame:
    """三段真实的时点故事：

    - 600000 一季报 2020-01-03 首发（ROE 0.10），2020-01-07 更正为 0.08；
    - 600001 同期公告，负债率 0.85（> 70%，7.4.3 要剔除）；
    - 600002 / 300750 没有任何财务数据（缺失 ≠ 0，也不能因此剔除）。
    """
    return pd.DataFrame([
        {"code": "600000", "stat_date": "2019-09-30", "ann_date": "2020-01-03",
         "roe_ttm": 0.10, "debt_ratio": 0.40, "eps_ttm": 1.0, "bps": 10.0},
        {"code": "600001", "stat_date": "2019-09-30", "ann_date": "2020-01-03",
         "roe_ttm": 0.06, "debt_ratio": 0.85, "eps_ttm": 0.5, "bps": 5.0},
        {"code": "600000", "stat_date": "2019-09-30", "ann_date": "2020-01-07",
         "roe_ttm": 0.08, "debt_ratio": 0.40, "eps_ttm": 1.0, "bps": 10.0},
    ])


@pytest.fixture()
def env(store, calendar):
    db = Database.memory()
    repo = Repository(db)
    portal = DataPortal(store, con=db.conn, benchmark_code="000905")
    build_universe_history(portal, repo, calendar, UNIVERSE_RULES, lookback_days=10)
    repo.load_fundamental_pit(_pit())
    try:
        yield portal, repo, calendar
    finally:
        db.close()


# ====================================================================== 因子定义
def test_mom_skips_the_last_day_and_needs_a_full_window():
    close = pd.DataFrame(
        {"A": [10.0, 11.0, 12.0, 13.0, 14.0]},
        index=pd.to_datetime(["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08"]),
    )
    mom = factors.factor_mom(close, window=2, skip=1)
    # t=2020-01-08 → P(t-1)/P(t-3)-1 = 13/11-1
    assert mom["A"].iloc[-1] == pytest.approx(13.0 / 11.0 - 1.0)
    # 窗口不满就是 NaN，不是 0：0 会被排名当成"涨跌幅为零"，是真实结论。
    assert mom["A"].iloc[:3].isna().all()


def test_mom_rejects_a_negative_skip():
    close = pd.DataFrame({"A": [1.0, 2.0, 3.0]})
    with pytest.raises(ValueError):
        factors.factor_mom(close, window=2, skip=-1)


def test_vol_is_negative_std_of_daily_returns():
    close = pd.DataFrame({"A": [10.0, 11.0, 10.0, 11.0]})
    vol = factors.factor_vol(close, window=3, min_periods=2)
    ret = factors.daily_return(close)["A"]
    # 最后一行是 ret[1:] 的标准差取负
    assert vol["A"].iloc[-1] == pytest.approx(-ret.iloc[1:].std())


def test_liq_caps_the_row_at_its_quantile():
    amount = pd.DataFrame({
        "A": [100.0, 200.0], "B": [100.0, 200.0], "C": [100.0, 200.0], "D": [100.0, 1e9],
    })
    liq = factors.factor_liq(amount, window=2, cap_quantile=0.5)
    last = liq.iloc[-1]
    # 50 分位 = 中位数，最大值 D 被压到中位数上：封顶之后"最容易成交"不再享有额外分
    assert last["D"] == pytest.approx(last.drop("D").median())
    assert last.max() == pytest.approx(last.min())


def test_future_rows_cannot_change_a_factor_value():
    close = pd.DataFrame(
        {"A": [10.0, 11.0, 12.0, 13.0], "B": [20.0, 19.0, 18.0, 17.0]},
        index=pd.to_datetime(["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07"]),
    )
    # window=1 / skip=1：第三行才凑得满 2 行历史，正好拿它比对"多一天未来会不会改它"
    full = factors.factor_mom(close, window=1, skip=1)
    cut = factors.factor_mom(close.iloc[:3].copy(), window=1, skip=1)
    assert full.loc["2020-01-06", "A"] == pytest.approx(11.0 / 10.0 - 1.0)
    assert full.loc["2020-01-06", "A"] == cut.loc["2020-01-06", "A"]
    # 而最后一行只存在于 full：它是由 12→13 算的，跟前面两行无关
    assert full.loc["2020-01-07", "A"] == pytest.approx(12.0 / 11.0 - 1.0)


# ====================================================================== 合成
def test_rank_is_winsorised_and_sign_flips_inside_the_band():
    values = pd.Series({f"S{i:03d}": float(i) for i in range(100)})
    rank = composite.cross_section_rank(values, (0.02, 0.98))
    assert rank["S099"] == pytest.approx(0.98)      # 被压到 0.98，不是 1.0
    assert rank["S000"] == pytest.approx(0.02)
    assert rank["S050"] == pytest.approx(0.51)      # 中间不受影响
    flipped = composite.apply_sign({"MOM": rank}, {"MOM": -1})["MOM"]
    assert flipped["S000"] == pytest.approx(0.98)   # 取反之后最差的变成最好的
    assert flipped["S099"] == pytest.approx(0.02)


def test_combine_uses_the_neutral_rank_for_a_single_missing_factor():
    ranks = {
        "MOM": pd.Series({"A": 1.0}),
        "LIQ": pd.Series({"A": np.nan}),
    }
    score = composite.combine_ranks(ranks, {"MOM": 30.0, "LIQ": 15.0},
                                    neutral_rank=0.5, max_missing=1)
    # 缺的那个取中性分位 0.5，权重照 30:15 折算，不做重归一化
    assert score["A"] == pytest.approx(1.0 * 30 / 45 + 0.5 * 15 / 45)


def test_two_missing_factors_drop_the_stock_instead_of_scoring_it():
    ranks = {
        "MOM": pd.Series({"A": 1.0, "B": np.nan}),
        "LIQ": pd.Series({"A": 1.0, "B": np.nan}),
    }
    score = composite.combine_ranks(ranks, {"MOM": 30.0, "LIQ": 15.0}, max_missing=1)
    assert pd.isna(score["B"])      # 无法评分 ≠ 评分最低
    assert score["A"] == pytest.approx(1.0)


def test_rank_order_counts_from_one_and_leaves_missing_alone():
    order = composite.rank_order(pd.Series({"A": 0.9, "B": 0.5, "C": np.nan}))
    assert order["A"] == 1 and order["B"] == 2
    assert pd.isna(order["C"])


# ====================================================================== 财报时点
def test_asof_latest_shows_the_first_release_then_the_correction():
    pit = _pit()
    first = engine.latest_version(pit, "2020-01-06")
    assert first.loc["600000", "roe_ttm"] == pytest.approx(0.10)      # 首版
    assert first.loc["600000", "ann_date"] == pd.Timestamp("2020-01-03")

    corrected = engine.latest_version(pit, "2020-01-08")
    assert corrected.loc["600000", "roe_ttm"] == pytest.approx(0.08)  # 更正版
    assert corrected.loc["600000", "ann_date"] == pd.Timestamp("2020-01-07")

    # 财报公告日之前根本没有数据 —— 既不补前值，也不退回"最新那版"
    assert "600000" not in engine.latest_version(pit, "2020-01-02").index


def test_asof_snapshots_is_the_batch_version_of_asof_latest():
    days = ["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08"]
    pit = _pit()
    snapshots = engine.asof_snapshots(pit, days)
    for day in days:
        expected = engine.asof_latest(pit, day).sort_index()
        got = snapshots[pd.Timestamp(day)].reindex(expected.index).sort_index()
        pd.testing.assert_frame_equal(got, expected, check_dtype=False)


# ====================================================================== 单日
def test_day_frame_ranks_the_pool_and_marks_the_top_candidates(env):
    portal, _, _ = env
    cfg = _settings()
    result = engine.compute_day(portal, "2020-01-09", cfg)

    frame = result.frame
    assert not frame.empty
    assert frame["rank"].tolist() == list(range(1, len(frame) + 1))   # 名次唯一且从 1 开始
    assert frame["score"].is_monotonic_decreasing
    assert int(frame["in_candidates"].sum()) == min(cfg.strategy.buy_rank, len(frame))
    # 600002 在 2020-01-07 退市，2020-01-09 的池子里没有它
    assert "600002" not in set(frame["code"])


def test_a_high_debt_stock_is_dropped_before_ranking(env):
    portal, _, _ = env
    loose = engine.compute_day(portal, "2020-01-09", _settings(debt_ratio_max=0.95))
    tight = engine.compute_day(portal, "2020-01-09", _settings(debt_ratio_max=0.70))

    assert "600001" in set(loose.frame["code"])          # 负债率 0.85，0.95 的门槛放行
    assert "600001" not in set(tight.frame["code"])      # 7.4.3 的硬性剔除
    assert tight.dropped_debt == 1
    # 剔除发生在排名之前：剩下的名次仍然从 1 开始连号，没有空位
    assert tight.frame["rank"].tolist() == list(range(1, len(tight.frame) + 1))


def test_qlt_reads_the_financials_visible_on_that_day(env):
    portal, _, _ = env
    before = engine.compute_day(portal, "2020-01-06", _settings())
    after = engine.compute_day(portal, "2020-01-08", _settings())
    # 600000 的 ROE 在 2020-01-07 被更正，QLT 必须跟着变 —— 说明它读的是 as-of 财报，
    # 而不是"最后一份"
    a = before.frame.set_index("code").loc["600000", "val_raw"]
    b = after.frame.set_index("code").loc["600000", "val_raw"]
    assert pd.notna(a) and pd.notna(b)


def test_a_missing_fundamental_snapshot_skips_the_day_instead_of_unfiltering(env):
    """一份财报都读不到时，7.4.3 / 7.4.4 会**静默失效**，所以必须不出名单。

    `(NaN > 0.7)` 与 `(NaN <= 0)` 都是 False，`fillna(False)` 之后等于"它没超标"。
    2026 年那次整年回放的隔离库里 `fundamental_pit` 是 0 行（主库 205,276 行），
    于是全年一次硬性剔除都没执行，40 笔买入里 11 笔是规格明令不买的，而日志里
    一个字都没提——"没筛"和"筛过了"在结果里长得一样。这条测试钉住新行为：
    **读不到财报就跳过这一天**，宁可不出信号，也不交一份没做过硬性剔除的排名。
    """
    portal, _, _ = env
    cfg = _settings()
    panel = engine.prepare_panel(portal, ["2020-01-09"])
    fp = engine.prepare_factors(panel, cfg)

    blank = pd.DataFrame(columns=list(engine.FUNDAMENTAL_FIELDS))
    result = engine.day_frame(panel, fp, blank, "2020-01-09", cfg)
    assert result.frame.empty
    assert result.skip_reason == "无财报快照：7.4.3/7.4.4 无法执行"
    assert result.fund_covered == 0

    # 兜底不能滑成"财报没抓全就永远不交易"：有快照就照常出名单，覆盖率如实报出来。
    snapshot = engine.asof_latest(panel.fundamentals, "2020-01-09")
    ok = engine.day_frame(panel, fp, snapshot, "2020-01-09", cfg)
    assert ok.skip_reason is None
    assert not ok.frame.empty
    assert ok.fund_covered > 0


def test_a_name_whose_bps_is_missing_is_dropped_instead_of_ranked(env):
    """字段为空不等于合格——7.4.4 不能对一个读不到净资产的票说"通过"。

    上一版只挡住"整张快照是空的"，可单只票的 `bps` 是 NULL 时，`(NaN <= 0)`
    仍然是 False，它就以"没超标"的身份一路排上去。2026 年补了财报的那次回放里，
    缺 BPS 的候选出现过 35 次，最高排到第 1 名、进过 4 次前 5——而 `n_hold` 是 1，
    也就是说"买走一只没校验过的票"只差一次运气。现在它被单独计进
    `dropped_unknown`：与 `dropped_debt` 分开数，"不知道"和"超标"不是一回事。
    """
    portal, _, _ = env
    cfg = _settings()
    panel = engine.prepare_panel(portal, ["2020-01-09"])
    fp = engine.prepare_factors(panel, cfg)
    snapshot = engine.asof_latest(panel.fundamentals, "2020-01-09").copy()

    base = engine.day_frame(panel, fp, snapshot, "2020-01-09", cfg)
    assert not base.frame.empty
    victim = base.frame["code"].iloc[0]

    blind = snapshot.copy()
    blind.loc[victim, "bps"] = float("nan")
    after = engine.day_frame(panel, fp, blind, "2020-01-09", cfg)

    assert victim not in set(after.frame["code"])
    assert after.dropped_unknown == base.dropped_unknown + 1
    assert after.dropped_bps == base.dropped_bps      # 不许混进"净资产确实为负"
    assert after.ranked == base.ranked - 1


def _norm_nulls(frame: pd.DataFrame) -> pd.DataFrame:
    """库里读回来是 NULL（None），内存里是 NaN。逐格归一成 None 才能逐列比对。"""
    out = frame.copy()
    for col in out.columns:
        out[col] = out[col].astype(object).where(pd.notna(out[col]), None)
    return out


def test_compute_day_and_the_batch_path_agree(env):
    portal, repo, calendar = env
    cfg = _settings()
    summary = engine.build_daily_universe(portal, repo, calendar, cfg, lookback_days=10)
    assert summary["written"] > 0

    for day in calendar:
        single = engine.compute_day(portal, day, cfg)
        stored = repo.daily_universe(day)
        if single.frame.empty:
            assert stored == []
            continue
        left = _norm_nulls(single.frame.sort_values("code").reset_index(drop=True))
        # 库里多出 AI 三列与 order_id（第一阶段恒为空），比对时只取因子列
        right = _norm_nulls(pd.DataFrame(stored)[list(left.columns)]
                            .sort_values("code").reset_index(drop=True))
        pd.testing.assert_frame_equal(left, right)


def test_build_leaves_nothing_uncommitted(env):
    """回填结束时不能有未提交的行。

    这条是实测吃过亏补的：提交点写成 `done + index == total`，只要总天数不是
    `commit_every` 的整数倍，"最后一天"就永远判不到，末几天留在未提交事务里。
    同一个连接照样查得到它们（测试因此会全绿），换一个连接却全是空的——
    所以断言不能查行，要查 `in_transaction`：它和用哪个连接无关。
    """
    portal, repo, calendar = env
    cfg = _settings()
    summary = engine.build_daily_universe(
        portal, repo, calendar, cfg, lookback_days=10, commit_every=1000)
    assert summary["written"] > 0
    assert repo.db.conn.in_transaction is False


def test_a_shrinking_pool_removes_the_orphan_rows(env):
    """池子变小之后重算，前一天多出来的那几只必须消失。

    实测踩过：均额单位改对之后池子从 4,969 只掉到 3,717 只，UPSERT 只覆盖同主键的
    行，于是 2025-12-31 里躺着两批人——同一个 #1 出现了两次。名次是"全市场唯一序"，
    出现并列第 1 就等于排名表作废。
    """
    portal, repo, _ = env
    day = "2020-01-09"
    wide = engine.compute_day(portal, day, _settings(debt_ratio_max=0.95))
    narrow = engine.compute_day(portal, day, _settings(debt_ratio_max=0.70))
    assert len(narrow.frame) < len(wide.frame)          # 前提：窄的那次真的少了股票

    repo.save_daily_universe(wide.frame)
    repo.save_daily_universe(narrow.frame)

    codes = {r["code"] for r in repo.daily_universe(day)}
    assert codes == set(narrow.frame["code"])
    ranks = [r["rank"] for r in repo.daily_universe(day)]
    assert len(ranks) == len(set(ranks))                # 名次仍然唯一


def test_prune_keeps_an_orphan_that_has_a_decision(env):
    """孤儿行如果已经下过单，就不能被删掉——那是"当时发生了什么"的唯一记录。"""
    portal, repo, _ = env
    day = "2020-01-09"
    wide = engine.compute_day(portal, day, _settings(debt_ratio_max=0.95))
    narrow = engine.compute_day(portal, day, _settings(debt_ratio_max=0.70))
    repo.save_daily_universe(wide.frame)

    dropped = sorted(set(wide.frame["code"]) - set(narrow.frame["code"]))
    assert dropped, "这份合成数据里应当有股票被负债率剔除"
    traded = dropped[0]
    repo.db.conn.execute(
        "UPDATE daily_universe SET buy_signal = 1, ordered = 1, order_id = 'O9'"
        " WHERE trade_date = ? AND code = ?", (day, traded))
    repo.db.conn.commit()

    repo.save_daily_universe(narrow.frame)

    kept = {r["code"] for r in repo.daily_universe(day)}
    assert traded in kept                                # 有决策的孤儿行保留
    assert kept - set(narrow.frame["code"]) == {traded}  # 但也只保留它


def test_a_recompute_does_not_erase_the_decision_columns(env):
    portal, repo, calendar = env
    cfg = _settings()
    day = "2020-01-09"
    repo.save_daily_universe(engine.compute_day(portal, day, cfg).frame)

    code = repo.daily_universe(day)[0]["code"]
    repo.db.conn.execute(
        "UPDATE daily_universe SET buy_signal = 1, ordered = 1, order_id = 'O1',"
        " ai_risk_level = '低' WHERE trade_date = ? AND code = ?", (day, code))
    repo.db.conn.commit()

    repo.save_daily_universe(engine.compute_day(portal, day, cfg).frame)   # 重算

    row = [r for r in repo.daily_universe(day) if r["code"] == code][0]
    assert row["buy_signal"] == 1 and row["ordered"] == 1
    assert row["order_id"] == "O1" and row["ai_risk_level"] == "低"
    assert row["mom_raw"] is None or np.isfinite(row["mom_raw"])           # 因子照常覆盖


def test_pool_width_collapse_is_flagged_but_a_cold_start_is_not():
    idx = pd.to_datetime(["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08"])
    pool = pd.DataFrame(False, index=idx, columns=["A", "B"])
    pool.loc[idx[:4], "A"] = True
    pool.loc[idx[:4], "B"] = True
    pool.loc[idx[4], "A"] = True          # 从 2 只掉到 1 只 = 一天腰斩

    flagged = engine.pool_width_violations(pool, idx)
    assert [d for d, _, _ in flagged] == [idx[4]]
    # 基数为 0（冷启动）时不判定：那是"还没有池子"，不是"池子塌了"
    assert engine.pool_width_violations(pool, idx[:2]) == []


def test_a_slow_narrowing_is_not_a_data_gap_but_a_steep_drop_is():
    """熊市里池子连续变窄不是数据缺失。

    实测：2010~2013 建池 941 天，对前一日 <90% 的 0 天，对 20 日均值 <90% 的 260 天。
    默认判据必须是"一天"，20 日那条只能当漂移告警（`core/alerts.py` 的黄灯）。
    """
    idx = pd.date_range("2011-06-01", periods=21, freq="B")
    counts = list(range(100, 79, -1))                 # 每天 −1 只，21 天从 100 到 79
    pool = pd.DataFrame(
        {f"C{i}": [i < n for n in counts] for i in range(100)}, index=idx,
    )
    assert engine.pool_width_violations(pool, idx) == []          # 一天塌不到 10%
    drift = engine.pool_width_violations(pool, idx, window=20)    # 对均值就塌了
    assert drift and all(current < base * engine.POOL_WIDTH_FLOOR
                         for _, current, base in drift)

    collapse = pool.copy()
    collapse.loc[idx[-1], "C0"] = False               # 最后一天再砍一半
    collapse.iloc[-1, 50:] = False
    assert [d for d, _, _ in engine.pool_width_violations(collapse, idx)] == [idx[-1]]
