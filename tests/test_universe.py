# Copyright https://aquantai.hongsu.top/

"""按日生成股票池（11.9）与它的三条边界。

股票池是所有下游数字的分母：多一只、少一只，年化就能差几个点（19.4 的 N=4 与
N=6 差 4pp）。所以这里钉的不是"跑得通"，而是三件具体的错：

1. **退市日排他。** 退市当天起不能再买，所以当天不在池里；但底表里那一行必须还在，
   否则 2010 年的池子会凭空少掉一批 2015 年才退市的票（6.6 的幸存者偏差）。
2. **上市日之前不存在。** 用最新快照回溯会把 2020 年上市的票塞进 2015 年的池子。
3. **未来行情不能改变过去。** 20 日均额是滚动窗口，多给几天未来数据，
   as-of 当天的值必须一模一样——这是"回测时不要偷偷看到明天"的最小可证伪形式。
"""

from __future__ import annotations

import pandas as pd
import pytest

from core.data_portal import DataPortal
from database.db import Database
from database.repository import Repository
from strategy.universe import ScreenRules, build_universe_history, compute_universe_history

RULES = ScreenRules(
    boards=("主板", "创业板"),
    min_listed_days=0,
    min_amount_20d=0.0,
    price_min=2.0,
    price_max=200.0,
    amount_window=2,          # 合成数据只有 6 天，窗口取 2 才看得出滚动
)


@pytest.fixture()
def portal(store) -> DataPortal:
    return DataPortal(store, benchmark_code="000905")


def _pool(bars, portal, days, rules=RULES) -> pd.DataFrame:
    return compute_universe_history(bars, portal.listings(), days, rules)


def _slice(df: pd.DataFrame, day: str) -> pd.DataFrame:
    rows = df[df["trade_date"] == day]
    return rows.set_index("code")


def test_delist_date_is_exclusive_and_the_row_stays(portal):
    bars = portal.bars(as_of="2020-01-09")
    pool = _pool(bars, portal, ["2020-01-06", "2020-01-07"])

    before = _slice(pool, "2020-01-06")
    after = _slice(pool, "2020-01-07")
    assert before.loc["600002", "is_listed"] == 1
    # 退市当天起不能再买：is_listed = 0，但这一行仍然在（底表是登记簿）
    assert after.loc["600002", "is_listed"] == 0
    assert after.loc["600002", "in_universe"] == 0


def test_stock_does_not_exist_before_its_list_date(portal):
    bars = portal.bars(as_of="2020-01-09")
    pool = _pool(bars, portal, ["2020-01-07", "2020-01-08"])

    assert _slice(pool, "2020-01-07").loc["300750", "is_listed"] == 0
    assert _slice(pool, "2020-01-08").loc["300750", "is_listed"] == 1


def test_new_listing_needs_a_full_amount_window(portal):
    bars = portal.bars(as_of="2020-01-09")
    pool = _pool(bars, portal, ["2020-01-08", "2020-01-09"])

    day1 = _slice(pool, "2020-01-08").loc["300750"]
    # 上市第一天只有 1 条行情，20 日（这里 2 日）均额是 NaN → 已上市但不入选
    assert day1["is_listed"] == 1 and day1["in_universe"] == 0

    day2 = _slice(pool, "2020-01-09").loc["300750"]
    assert day2["in_universe"] == 1


def test_price_band_and_board_filter(portal):
    bars = portal.bars(as_of="2020-01-09")
    low_band = _pool(bars, portal, ["2020-01-09"], ScreenRules(
        boards=("主板", "创业板"), min_listed_days=0, min_amount_20d=0.0,
        price_min=2.0, price_max=25.0, amount_window=2))
    assert _slice(low_band, "2020-01-09").loc["300750", "in_universe"] == 0   # 31.5 元在带外
    assert _slice(low_band, "2020-01-09").loc["600000", "in_universe"] == 1

    main_board = _pool(bars, portal, ["2020-01-09"], ScreenRules(
        boards=("主板",), min_listed_days=0, min_amount_20d=0.0,
        price_min=2.0, price_max=200.0, amount_window=2))
    # 创业板整板不在池内：不是价格问题，是规则问题
    assert _slice(main_board, "2020-01-09").loc["300750", "in_universe"] == 0


def test_amount_threshold_is_in_wan_yuan():
    """7.2 的 5,000 是**万元**，而 `prices.amount` 是**元**。

    差这 10,000 倍不会报错，只会让"20 日均额 ≥ 5,000 万元"退化成"≥ 5,000 元"，
    于是全市场都进池，报告里只有"入池 4,400 只"这么一行，看不出哪里错了。
    第零阶段的 research/data.py 是 `amount / 1e4` 之后才比的，这里必须同口径——
    否则回测的池子与已验证的池子根本不是同一个。
    """
    days = pd.to_datetime(["2020-01-02", "2020-01-03", "2020-01-06"])
    rows = []
    for code, amount in (("600000", 6e7), ("600001", 4e7)):   # 6,000 万元 / 4,000 万元
        for day in days:
            rows.append({"date": day, "code": code, "close": 10.0, "amount": amount})
    listings = pd.DataFrame([
        {"code": code, "list_date": pd.Timestamp("2010-01-04"), "delist_date": pd.NaT,
         "board": "主板"}
        for code in ("600000", "600001")
    ])
    rules = ScreenRules(boards=("主板",), min_listed_days=0, min_amount_20d=5_000.0,
                        price_min=2.0, price_max=200.0, amount_window=2)

    pool = compute_universe_history(pd.DataFrame(rows), listings, list(days), rules)
    last = _slice(pool, "2020-01-06")

    assert last.loc["600000", "in_universe"] == 1     # 6,000 万元 ≥ 5,000 万元
    assert last.loc["600001", "in_universe"] == 0     # 4,000 万元不够


def test_missing_bar_means_suspended_not_delisted(portal):
    bars = portal.bars(as_of="2020-01-09")
    quiet = bars[~((bars["code"] == "600001") & (bars["date"] == pd.Timestamp("2020-01-06")))]
    pool = _pool(quiet, portal, ["2020-01-06"])

    row = _slice(pool, "2020-01-06").loc["600001"]
    assert row["is_listed"] == 1       # 还在市
    assert row["is_suspended"] == 1    # 但当天没有成交
    assert row["in_universe"] == 0     # 停牌不能买


def test_a_stock_that_does_not_exist_yet_is_not_suspended(portal):
    # 底表是登记簿：2010 年的日子会带出 2019 年才上市的票。它们没有当天行情，
    # 但那是"还不存在"，不是"停牌"。混为一谈会让"今日停牌 X 只"这个数彻底失真。
    bars = portal.bars(as_of="2020-01-09")
    pool = _pool(bars, portal, ["2020-01-07"])
    before = _slice(pool, "2020-01-07").loc["300750"]

    assert before["is_listed"] == 0
    assert before["is_suspended"] == 0
    assert before["in_universe"] == 0


def test_future_bars_cannot_change_the_past(portal):
    full = _pool(portal.bars(as_of="2020-01-09"), portal, ["2020-01-03", "2020-01-06"])
    cut = _pool(portal.bars(as_of="2020-01-06"), portal, ["2020-01-03", "2020-01-06"])
    pd.testing.assert_frame_equal(full, cut)


def test_limitdown_count_is_causal_and_board_aware():
    """7.2 的"60 日跌停次数 ≤ 2"：这条规则曾经只是 config 里的一个数字。

    `config.yaml` 写着 `max_limitdown_60d: 2`，`Settings` 也读进了对象，但
    `ScreenRules` 没有对应字段、`_assemble` 也没有这一项——"配了"和"生效了"之间
    断了一截，2026 年整年回放里 research 剔掉的 4 只票照样买了进来。

    这里用**同一条价格路径、不同板块/时代**的票钉三件事：
    - 主板的 −10% 三天 = 3 次跌停 > 2，出池；
    - **注册制前（2020-08-24 之前）创业板也是 10%**：同一条路径同样是 3 次跌停，
      一样出池。这条原来写成"创业板是 20%，一次都不算，留在池里"——那是拿今天的
      制度回看 2020 年 1 月，而当时创业板还没注册制。日线不动，结论反了。
    - 注册制后（2020-09）创业板是 20%：同一条路径一次都不算，留在池里。
    - 计数是因果滚动：第 4 天只能看到前 3 天的跌停，看不到以后。
    """
    crash = [10.0, 9.0, 8.1, 7.29, 7.29, 7.29]      # 连续三根 −10%
    calm = [10.0, 10.0, 10.0, 10.0, 10.0, 10.0]

    def pool_of(days: list[str]) -> pd.DataFrame:
        stamps = pd.to_datetime(days)
        rows = [{"date": day, "code": code, "close": close, "amount": 6e7}
                for code, path in {"600000": crash, "300750": crash, "600001": calm}.items()
                for day, close in zip(stamps, path)]
        listings = pd.DataFrame([
            {"code": "600000", "list_date": pd.Timestamp("2010-01-04"),
             "delist_date": pd.NaT, "board": "主板"},
            {"code": "600001", "list_date": pd.Timestamp("2010-01-04"),
             "delist_date": pd.NaT, "board": "主板"},
            {"code": "300750", "list_date": pd.Timestamp("2010-01-04"),
             "delist_date": pd.NaT, "board": "创业板"},
        ])
        rules = ScreenRules(boards=("主板", "创业板"), min_listed_days=0,
                            min_amount_20d=0.0, price_min=2.0, price_max=200.0,
                            amount_window=2, max_limitdown_60d=2)
        return compute_universe_history(pd.DataFrame(rows), listings,
                                        [pd.Timestamp(d) for d in stamps], rules)

    # ---- 注册制前：创业板 10%，与主板同一条路径、同一个结论
    early = ["2020-01-02", "2020-01-03", "2020-01-06",
             "2020-01-07", "2020-01-08", "2020-01-09"]
    pool = pool_of(early)
    # 第 2 天（只有 1 次跌停）还在池里：规则是"≤ 2 次"，不是"一次都不许"
    assert _slice(pool, "2020-01-03").loc["600000", "in_universe"] == 1
    last = _slice(pool, "2020-01-07")
    assert last.loc["600000", "in_universe"] == 0
    assert last.loc["300750", "in_universe"] == 0      # 2020-01 的创业板也是 10%
    assert last.loc["600001", "in_universe"] == 1

    # 放宽到 3 次，主板那只就回来了——证明出池确实是这一条判的，不是别的条件
    stamps = pd.to_datetime(early)
    rows = [{"date": day, "code": code, "close": close, "amount": 6e7}
            for code, path in {"600000": crash, "300750": crash, "600001": calm}.items()
            for day, close in zip(stamps, path)]
    listings = pd.DataFrame([
        {"code": "600000", "list_date": pd.Timestamp("2010-01-04"),
         "delist_date": pd.NaT, "board": "主板"},
        {"code": "300750", "list_date": pd.Timestamp("2010-01-04"),
         "delist_date": pd.NaT, "board": "创业板"},
    ])
    loose = compute_universe_history(
        pd.DataFrame(rows), listings, [pd.Timestamp(d) for d in early],
        ScreenRules(boards=("主板", "创业板"), min_listed_days=0, min_amount_20d=0.0,
                    price_min=2.0, price_max=200.0, amount_window=2,
                    max_limitdown_60d=3))
    assert _slice(loose, "2020-01-07").loc["600000", "in_universe"] == 1

    # ---- 注册制后：创业板 20%，−10% 只是普通下跌，一次跌停都不算
    late = ["2020-09-01", "2020-09-02", "2020-09-03",
            "2020-09-04", "2020-09-07", "2020-09-08"]
    reformed = _slice(pool_of(late), "2020-09-04")
    assert reformed.loc["300750", "in_universe"] == 1
    assert reformed.loc["600000", "in_universe"] == 0


def test_rules_reject_impossible_configurations():
    with pytest.raises(ValueError):
        ScreenRules(price_min=10.0, price_max=5.0)
    with pytest.raises(ValueError):
        ScreenRules(boards=())
    with pytest.raises(ValueError):
        ScreenRules(amount_window=1)
    with pytest.raises(ValueError):
        ScreenRules(limitdown_window=0)
    with pytest.raises(ValueError):
        ScreenRules(max_limitdown_60d=-1)


def test_build_writes_one_row_per_day_and_is_idempotent(portal, calendar):
    db = Database.memory()
    repo = Repository(db)
    try:
        days = calendar[:3]
        written = build_universe_history(portal, repo, days, rules=RULES, lookback_days=10)
        assert written == len(days) * 4      # 每天 4 只（底表 4 只，含已退市）

        rows = repo.universe_history("2020-01-03")
        assert {r["code"] for r in rows} == {"600000", "600001", "600002", "300750"}
        # 行业快照没导入 → sw1 为 NULL，而不是退回静态 parquet
        assert all(r["sw1"] is None for r in rows)

        build_universe_history(portal, repo, days, rules=RULES, lookback_days=10)
        assert db.row_count("universe_history") == len(days) * 4    # 重算覆盖，不是追加
    finally:
        db.close()


def test_universe_and_listings_are_different_questions(portal):
    # universe(as_of=) 回答"今天的池子"；listings() 回答"登记簿里有谁"。
    assert "600002" not in set(portal.universe(as_of="2020-01-09")["code"])
    assert "600002" in set(portal.listings()["code"])
