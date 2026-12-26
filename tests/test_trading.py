# Copyright https://aquantai.hongsu.top/

"""第三阶段的验收：能生成订单、能撮合成交、能更新现金持仓、能挡重复单、能守交易限制。

五条验收对应五组断言，另外把第九章与 8.3.4 里"错了也看不出来"的几处单独钉住：

- 涨跌停用原始价、按板块取比例、限价在整数分上四舍五入——三处错一处，
  回测就会凭空多出或丢掉一批成交；
- 开盘涨停买不到要顺延下一位候选，而不是等到下一个调仓日；
- T+1 只限制股份、不限制资金，所以同日先卖后买能完成换手；
- 8.3.4 的检查顺序是明文规定，`order_attempts.rejected_by` 的分布要能当诊断用；
- 同一天跑两次不能再下一轮单。

合成数据只有八只股票、八个交易日：要验的是规则，不是收益。用真实缓存（308 MB，
3~5 秒）去测，失败时反而分不清是规则错了还是数据变了。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

from core.data_portal import DataPortal
from core.settings import load_settings
from database.db import Database
from database.repository import Repository
from trading import account as account_module
from trading import broker, engine, risk, rules

BASE = load_settings()
# 两处只为测试让步的改动，都不是策略参数：
#   `corr_window=5`：8.3.3 要 60 个收益率观测才判相关性，这份合成数据没有十年；
#   `rebalance_days=1`：每天都调仓，一个用例里就能走完"下单→T+1 成交→次日可卖"。
# 相关性判据与调仓锚点本身各有单元测试，不靠这里覆盖。
SETTINGS = replace(
    BASE,
    strategy=replace(BASE.strategy, rebalance_days=1),
    risk=replace(BASE.risk, corr_window=5),
)

HISTORY = pd.to_datetime([
    "2019-12-16", "2019-12-17", "2019-12-18", "2019-12-19", "2019-12-20",
    "2019-12-23", "2019-12-24", "2019-12-25", "2019-12-26", "2019-12-27",
    "2019-12-30", "2019-12-31",
])
ACTION = pd.to_datetime([
    "2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07",
    "2020-01-08", "2020-01-09", "2020-01-10", "2020-01-13",
])
DAYS = HISTORY.append(ACTION)
# 动作日从这段历史之后开始。前面那 12 天是给 8.3.3 攒收益率样本的：相关性要
# `corr_window` 个观测，样本不够时 risk 会**按高相关拒绝**（而不是放行），
# 所以没有这段历史，第一天的买单会被自己的风控全部挡掉。
H = len(HISTORY)


def DAY(index: int):
    """第 `index` 个动作日（0 = 2020-01-02）。"""
    return DAYS[H + index]

# 价格差开，让 8.2 的仓位算出来的手数各不相同（8,333 元 ÷ 10~17 元）。
PRICES = {"600001": 10.0, "600002": 11.0, "600003": 12.0, "600004": 13.0,
          "600005": 14.0, "600006": 15.0, "600007": 16.0, "600008": 17.0}
RANKED = {code: i + 1 for i, code in enumerate(PRICES)}


# ---------------------------------------------------------------- 合成数据
def _prices(opens=None, closes=None, refs=None) -> pd.DataFrame:
    """`opens` / `closes` / `refs` 形如 `{code: {day_index: 价格}}`，只在要打破常量的那天给。

    `refs` 覆盖的是 `prev_close_raw`（交易所给的**除权参考价**），用来造除权事件。
    """
    opens = opens or {}
    closes = closes or {}
    refs = refs or {}
    rows = []
    for code, base in PRICES.items():
        prev = base
        for index, day in enumerate(DAYS):
            close = closes.get(code, {}).get(index, base)
            open_price = opens.get(code, {}).get(index, close)
            reference = refs.get(code, {}).get(index, prev)
            rows.append({
                "date": day, "code": code,
                "open": open_price,
                "high": max(open_price, close) * 1.01,
                "low": min(open_price, close) * 0.99,
                "close": close, "close_raw": close, "prev_close_raw": reference,
                "volume": 1_000_000.0, "amount": 30_000.0,
            })
            prev = close
    return pd.DataFrame(rows)


def _universe() -> pd.DataFrame:
    return pd.DataFrame([
        {"code": code, "name": f"样本{code[-1]}", "list_date": pd.Timestamp("2000-01-01"),
         "delist_date": pd.NaT, "board": "主板"}
        for code in PRICES
    ])


def _store(opens=None, closes=None, refs=None):
    from data.cache import FrameStore

    return FrameStore({"prices": _prices(opens, closes, refs), "universe": _universe()})


def _portal(opens=None, closes=None, refs=None) -> DataPortal:
    return DataPortal(_store(opens, closes, refs), benchmark_code="000905")


@pytest.fixture()
def db():
    return Database.memory()


@pytest.fixture()
def repo(db) -> Repository:
    repo = Repository(db)
    repo.ensure_account(SETTINGS.account.initial_cash, date(2020, 1, 2))
    return repo


def _save_ranks(repo: Repository, day, ranked=None) -> None:
    """把名次写进 daily_universe。列名与 11.11 的表一一对应。"""
    ranked = RANKED if ranked is None else ranked
    frame = pd.DataFrame([
        {
            "trade_date": day, "code": code,
            "mom_raw": 0.1, "mom_pct": 0.9, "liq_raw": 1_000.0, "liq_pct": 0.5,
            "vol_raw": 0.02, "vol_pct": 0.5, "val_raw": 0.05, "val_pct": 0.5,
            "qlt_raw": 0.10, "qlt_pct": 0.5, "score": 1.0, "rank": rank,
            "in_candidates": 1, "outside_buffer": 0, "buy_signal": 0,
            "skip_reason": None, "ordered": 0,
        }
        for code, rank in ranked.items()
    ])
    repo.save_daily_universe(frame)


# ====================================================================== 第九章
def test_round_tick_is_half_up_not_bankers():
    # Python 的 round(2.675, 2) 得 2.67（银行家舍入），交易所的限价是四舍五入。
    assert round(2.675, 2) == 2.67
    assert rules.round_tick(2.675, 0.01) == 2.68


def test_limit_prices_follow_the_board():
    up, down = rules.limit_prices(10.00, SETTINGS.trading.main_limit)
    assert (up, down) == (11.00, 9.00)
    # 10.03 元的跌停价是 9.03（-9.97%），不是 9.02——这一分钱决定"封死"还是"没封死"。
    up, down = rules.limit_prices(10.03, SETTINGS.trading.main_limit)
    assert down == 9.03

    ratio = rules.limit_ratio("300750", SETTINGS.trading)
    assert ratio == pytest.approx(SETTINGS.trading.chinext_limit)   # 创业板 20%
    assert rules.limit_ratio("600000", SETTINGS.trading) == pytest.approx(SETTINGS.trading.main_limit)
    assert rules.limit_ratio("600000", SETTINGS.trading, is_st=True) == pytest.approx(
        SETTINGS.trading.st_limit)


def test_a_half_cent_limit_lands_on_the_exchange_side():
    """前收与开盘价在 parquet 里是 **float32**。14.95 存成 14.949999809265137，
    乘 1.1 得 16.44499978，落在半分的**下侧**——先乘后舍入给 16.44，而交易所有效的
    涨停价是 16.45。修法是**先把前收归到分**再乘，不是给口径闸门开口子：开口子等于
    把"这根 bar 是坏的"和"这根 bar 是好的"混成一件事。"""
    noisy_prev = float(np.float32(14.95))
    assert noisy_prev < 14.95                       # 行情里就是这个数
    assert noisy_prev * 1.1 < 16.445                # 先乘就已经在半分的下侧
    up, down = rules.limit_prices(noisy_prev, SETTINGS.trading.main_limit)
    assert up == 16.45
    assert down == 13.46                            # 14.95 × 0.9 = 13.455
    # 一根合规的"16.45 元开盘"不能再被判成坏数据，而应判成"开盘涨停、买不到"。
    bar = {"open": float(np.float32(16.45)), "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=noisy_prev,
                                 ratio=SETTINGS.trading.main_limit,
                                 slippage_rate=SETTINGS.cost.slippage_rate)
    assert not decision.fillable and decision.at_limit == "UP"


def test_the_three_limit_price_copies_agree():
    """建池（`research/data.py`）、筛股（`strategy/universe.py`）、撮合（本模块）各有一份
    限价实现——这是"同一个事实写了三遍"的典型形状，三份必须逐分一致。分歧不会报错，
    只会让研究侧与账户侧在同一根 bar 上给出不同的"是不是跌停"。"""
    project = Path(__file__).resolve().parent.parent
    for path in (str(project / "research"), str(project)):
        if path not in sys.path:
            sys.path.insert(0, path)
    from research import data as research_data
    from strategy import universe as universe_module

    prices = [14.95, 10.03, 20.10, 9.99, 6.05, 33.33, 2.05, 100.05, 0.95]
    for ratio in (0.05, 0.10, 0.20, 0.30):
        for up in (True, False):
            mine = [rules.limit_prices(p, ratio)[0 if up else 1] for p in prices]
            theirs = universe_module._limit_tick(pd.Series(prices), ratio, up=up).tolist()
            research = research_data.limit_prices_raw(pd.Series(prices), ratio, up).tolist()
            assert mine == pytest.approx(theirs, abs=1e-9)
            assert mine == pytest.approx(research, abs=1e-9)


def test_buy_at_open_limit_up_does_not_fill():
    bar = {"open": 11.00, "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=10.00,
                                 ratio=SETTINGS.trading.main_limit,
                                 slippage_rate=SETTINGS.cost.slippage_rate)
    assert not decision.fillable
    assert decision.at_limit == "UP"
    assert "顺延" in decision.reason


def test_sell_at_open_limit_down_defers_to_next_day():
    bar = {"open": 9.00, "volume": 1_000.0}
    decision = rules.decide_fill("SELL", bar, prev_close_raw=10.00,
                                 ratio=SETTINGS.trading.main_limit,
                                 slippage_rate=SETTINGS.cost.slippage_rate)
    assert not decision.fillable
    assert decision.at_limit == "DOWN"


def test_five_percent_band_is_recognised_from_the_price_alone():
    """主板 ST 的 5% 带：没有 ST 标记也要认出来（9.1 / 7.2，2026-11-14）。

    源端没有历史 ST 标记，`is_st` 一直是 False，于是 5% 带在撮合层等于不存在：
    `000638` 的 +5% 涨停开盘被判"能买"、−5% 跌停开盘被判"能卖"。判据改成"价格停在
    哪一档限价上"——候选带由代码给（主板 10% 与 5%），认定由价格给。
    """
    args = dict(slippage_rate=SETTINGS.cost.slippage_rate, tick=0.01, limit_tolerance=0.0015)
    bands = rules.limit_ratios("600000", SETTINGS.trading)
    assert bands == (0.10, 0.05)

    # 前收 10.00：5% 涨停价 10.50。只在 10% 一档时"能买"，给出候选带后"买不到"。
    bar = {"open": 10.50, "volume": 1_000.0}
    assert rules.decide_fill("BUY", bar, prev_close_raw=10.00,
                             ratio=0.10, **args).fillable
    blocked = rules.decide_fill("BUY", bar, prev_close_raw=10.00, ratio=0.10,
                                ratios=bands, **args)
    assert not blocked.fillable and blocked.at_limit == "UP"
    assert "5%" in blocked.reason

    # 反过来：10% 涨停价 11.00 不能被说成"5% 带"。单侧不等式会犯这个错。
    ten = rules.decide_fill("BUY", {"open": 11.00, "volume": 1_000.0}, prev_close_raw=10.00,
                            ratio=0.10, ratios=bands, **args)
    assert not ten.fillable and "10%" in ten.reason

    # 卖出侧对称：−5% 是跌停，卖不掉、顺延。
    down = rules.decide_fill("SELL", {"open": 9.50, "volume": 1_000.0}, prev_close_raw=10.00,
                             ratio=0.10, ratios=bands, **args)
    assert not down.fillable and down.at_limit == "DOWN"


def test_bands_follow_the_board_and_the_era():
    """同一个代码在不同时代属于不同制度，这件事必须能被代码回答（9.1，2026-11-14）。

    2020-08-24 创业板注册制：涨跌幅 10% → 20%，ST 一并 20%。不分时代的两个方向都错：
    改革前 300 的 −10% 跌停认不出（17 年全样本 15,501 根 bar），改革后又把 300 的
    普通 −5% 交易日误认成跌停（6,432 根）。所以候选带要按 (板块, 时代) 给。
    """
    t = SETTINGS.trading
    # 创业板：改革前 (10%, 5%)，改革后 (20%,)
    assert rules.limit_ratios("300750", t, when="2020-01-02") == (t.main_limit, t.st_limit)
    assert rules.limit_ratios("300750", t, when="2020-09-01") == (t.chinext_limit,)
    # 不传日期按现行制度（实盘），回测必须传日期
    assert rules.limit_ratios("300750", t) == (t.chinext_limit,)
    # 主板不分时代：两档一直都在，由价格说停在哪一档
    assert rules.limit_ratios("600000", t, when="2010-01-04") == (t.main_limit, t.st_limit)
    # 科创板 20%、北交所 30%，各自一档且不是同一个数
    assert rules.limit_ratios("688981", t) == (t.star_limit,)
    assert rules.limit_ratios("830799", t) == (t.bse_limit,)
    assert t.star_limit != t.bse_limit

    # 落到价格上：前收 10.00、开盘 9.00。改革前的创业板这是跌停（卖不掉），
    # 改革后只是普通下跌（能卖）。
    args = dict(slippage_rate=SETTINGS.cost.slippage_rate)
    early = rules.decide_fill("SELL", {"open": 9.00, "volume": 1e6}, prev_close_raw=10.00,
                              ratio=t.main_limit,
                              ratios=rules.limit_ratios("300750", t, when="2020-01-02"),
                              **args)
    late = rules.decide_fill("SELL", {"open": 9.00, "volume": 1e6}, prev_close_raw=10.00,
                             ratio=t.main_limit,
                             ratios=rules.limit_ratios("300750", t, when="2020-09-01"),
                             **args)
    assert not early.fillable and early.at_limit == "DOWN"
    assert late.fillable


def test_suspension_is_no_bar_or_zero_volume():
    args = dict(prev_close_raw=10.0, ratio=0.10, slippage_rate=0.0)
    assert not rules.decide_fill("BUY", None, **args).fillable
    assert not rules.decide_fill("BUY", {"open": 10.0, "volume": 0.0}, **args).fillable
    assert rules.decide_fill("BUY", {"open": 10.0, "volume": 1.0}, **args).fillable


def test_tolerance_treats_one_tick_short_of_the_limit_as_sealed():
    # 10.99 只差一分钱就涨停，判为贴板（容差 = 最多一个最小变动单位）。
    # 放宽一点会把"差一分钱没封住"的票当成封死；收紧一点会被 0.01 的取整骗过去。
    bar = {"open": 10.99, "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=10.00, ratio=0.10,
                                 slippage_rate=SETTINGS.cost.slippage_rate)
    assert not decision.fillable and decision.at_limit == "UP"


# ====================================================================== 10.3a 可成交限价单
def _limit_args(**extra):
    base = dict(slippage_rate=0.0, ratios=(0.10, 0.05))
    base.update(extra)
    return base


def test_limit_buy_pays_the_open_when_it_is_already_better():
    """开盘价已经低于限价 → 按**开盘价**成交，不是按限价（10.3a）。"""
    bar = {"open": 9.90, "high": 10.05, "low": 9.80, "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=10.00, ratio=0.10,
                                 limit_price=10.00, **_limit_args())
    assert decision.fillable and decision.price == 9.90


def test_limit_buy_fills_at_the_limit_only_after_the_day_comes_back():
    """开盘跳空高于限价、但日内回落到限价 → 按限价成交。"""
    bar = {"open": 10.20, "high": 10.30, "low": 9.98, "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=10.00, ratio=0.10,
                                 limit_price=10.00, **_limit_args())
    assert decision.fillable and decision.price == 10.00


def test_limit_buy_misses_when_the_day_never_comes_back():
    """开盘高于限价、日内最低也没回到限价 → 没成交，由 9.2 顺延下一位候选。"""
    bar = {"open": 10.20, "high": 10.30, "low": 10.01, "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=10.00, ratio=0.10,
                                 limit_price=10.00, **_limit_args())
    assert not decision.fillable
    assert "限价 10.00 未触及" in decision.reason


def test_limit_sell_mirrors_the_buy_side():
    ok = rules.decide_fill("SELL", {"open": 10.10, "high": 10.20, "low": 10.05,
                                    "volume": 1_000.0},
                           prev_close_raw=10.00, ratio=0.10, limit_price=10.00, **_limit_args())
    assert ok.fillable and ok.price == 10.10
    touch = rules.decide_fill("SELL", {"open": 9.90, "high": 10.02, "low": 9.85,
                                       "volume": 1_000.0},
                              prev_close_raw=10.00, ratio=0.10, limit_price=10.00,
                              **_limit_args())
    assert touch.fillable and touch.price == 10.00
    miss = rules.decide_fill("SELL", {"open": 9.90, "high": 9.99, "low": 9.80,
                                      "volume": 1_000.0},
                             prev_close_raw=10.00, ratio=0.10, limit_price=10.00,
                             **_limit_args())
    assert not miss.fillable and "未触及" in miss.reason


def test_limit_order_does_not_bypass_the_limit_up_rule():
    """10.3a 只替换成交价，不替换 9.2 的第一层判定：开盘涨停仍然买不到。

    没有这一条，限价单就成了绕过涨跌停的后门——限价挂在涨停价上，等于"只要开盘
    涨停也照样买进"，那 9.2 整节就白写了。
    """
    bar = {"open": 11.00, "high": 11.00, "low": 11.00, "volume": 1_000.0}
    decision = rules.decide_fill("BUY", bar, prev_close_raw=10.00, ratio=0.10,
                                 limit_price=11.00, **_limit_args())
    assert not decision.fillable and decision.at_limit == "UP"


def test_limit_reference_re_anchors_on_retry():
    """卖单次日重试不许用挂单日的旧收盘价，否则一路跌的票永远撞不到限价（10.3a）。

    首次试探时前收就是挂单日的收盘，两者相等；重试时前收跟着走。所以限价取
    **成交日的前收盘价**这一条，把两件事一句话说完。
    """
    order = {"price": 10.00}
    assert engine._limit_reference({"prev_close_raw": 10.00}, order) == 10.00
    # 跌到 9.00 之后重试：限价跟着变成 9.00，开盘 9.05 才有机会成交。
    assert engine._limit_reference({"prev_close_raw": 9.00}, order) == 9.00
    # 取不到前收才退回挂单价；两个都没有就不能传限价。
    assert engine._limit_reference({}, order) == 10.00
    assert engine._limit_reference({"prev_close_raw": 0.0}, {"price": 0}) is None


def test_limit_orders_flag_is_off_by_default():
    """10.3a 默认关：三个实验配置里另外两个跑着的（8.2.1、7.6.1a）也不许被顺手打开。

    这不是形式检查。`bt_band_r` 是为补位实验复制的配置，复制时最容易把新开关一起
    带进去；那会让两次实验互相污染，谁的功劳都说不清。
    """
    assert BASE.trading.limit_orders is False
    store = Path(__file__).resolve().parents[1] / "data_store"
    names = ("bt_band.yaml", "bt_band_n.yaml", "bt_band_r.yaml")
    if not all((store / name).is_file() for name in names):
        pytest.skip("实验配置不在（data_store 未随源码分发）")
    for name in names:
        assert load_settings(store / name).trading.limit_orders is False, name


# ====================================================================== 10.3b 分侧限价
def test_limit_sides_split_both_into_one_side():
    """`limit_orders_sides` 把 10.3a 的布尔拆成"哪几侧走限价"（10.3b）。"""
    both = replace(BASE, trading=replace(BASE.trading, limit_orders=True))
    assert engine._limit_sides(both) == frozenset({"BUY", "SELL"})
    sell = replace(BASE, trading=replace(BASE.trading, limit_orders=True,
                                         limit_orders_sides="sell"))
    assert engine._limit_sides(sell) == frozenset({"SELL"})
    buy = replace(BASE, trading=replace(BASE.trading, limit_orders=True,
                                        limit_orders_sides="buy"))
    assert engine._limit_sides(buy) == frozenset({"BUY"})
    # 开关关着的时候 sides 说什么都不算：老配置必须逐字节不变。
    assert engine._limit_sides(BASE) == frozenset()


def test_limit_orders_sides_rejects_a_typo():
    """拼错不许静默退回 both——那会把 10.3b 悄悄变成 10.3a 的重跑。"""
    from core.settings import SettingsError, _limit_sides

    assert _limit_sides("SELL") == "sell"
    assert _limit_sides(" all ") == "both"
    with pytest.raises(SettingsError):
        _limit_sides("seil")


def test_sell_only_keeps_the_buy_side_paying_slippage():
    """10.3b 的实质：同一个开盘价，卖侧按限价规则、买侧仍按"开盘 + 8bp"。

    这一条钉的是"分侧真的分开了"。如果两边都走限价或都不走，年化会落在 9.00%
    或 7.00% 附近，跑一次十六年也分不清是哪种接错——所以在这里钉死。
    """
    bar = {"open": 10.05, "high": 10.20, "low": 9.90, "volume": 1_000.0}
    prev = 10.00
    bought = rules.decide_fill("BUY", bar, prev_close_raw=prev, ratio=0.10,
                               slippage_rate=BASE.cost.slippage_rate)
    # 10.05 × 1.0008 = 10.05804，按 0.01 元取整到 10.06——买侧**付**了这 8bp。
    assert bought.fillable and bought.price == 10.06
    sold = rules.decide_fill("SELL", bar, prev_close_raw=prev, ratio=0.10,
                             slippage_rate=BASE.cost.slippage_rate, limit_price=prev)
    assert sold.fillable and sold.price == 10.05


def test_10_3b_config_wires_the_sell_side_only():
    """配置文件真的把 10.3b 接上了：卖侧限价、买侧吃 8bp 滑点。"""
    store = Path(__file__).resolve().parents[1] / "data_store"
    if not (store / "bt_band_s.yaml").is_file() or not (store / "bt_band_a.yaml").is_file():
        pytest.skip("实验配置不在（data_store 未随源码分发）")
    cfg = load_settings(store / "bt_band_s.yaml")
    assert engine._limit_sides(cfg) == frozenset({"SELL"})
    # 买侧不吃限价，所以滑点必须留在基线的 8bp 上；置 0 就变成 10.3a 了。
    assert cfg.cost.slippage_rate == BASE.cost.slippage_rate
    # 新基线（10.3a）两侧都走限价，且滑点 0——两个配置不能被一次改动同时带偏。
    base = load_settings(store / "bt_band_a.yaml")
    assert engine._limit_sides(base) == frozenset({"BUY", "SELL"})
    assert base.cost.slippage_rate == 0.0


def test_slippage_never_exits_the_limit_band():
    """滑点是执行假设，不是市场约束：加完滑点越界时夹住并标记，不判"买不到"。

    这条路径在当前参数下几乎走不到（贴板在更早一步就被判掉了），所以直接测夹取
    函数本身——它是一道保险，保险也要有测试。
    """
    assert rules._apply_slippage(11.00, 1.0008, 9.00, 11.00, 0.01) == (11.00, True)
    assert rules._apply_slippage(9.00, 0.9992, 9.00, 11.00, 0.01) == (9.00, True)
    assert rules._apply_slippage(10.00, 1.0008, 9.00, 11.00, 0.01) == (10.01, False)


def test_adjusted_open_is_folded_back_to_raw_before_matching():
    """`prices` 的 open 是后复权、prev_close_raw 不是（6.1.1 第 5 条）。

    2026 段行情重取之后 open 变成了后复权：一只 9.21 元的票开盘价被写成 20.48，
    与昨收 9.16 一比就成了"开盘涨停"。2026 全年 **228 张买单**（占买单 86%）因此
    被挡掉，现金常年 30%——不报错、不打日志，只有把保证金曲线摆出来才看得见。
    执行层进门前必须用同一根 bar 的 close ÷ close_raw 折回原始价。
    """
    bar = {"code": "600001", "open": 20.4785, "high": 20.63, "low": 20.37,
           "close": 20.4785, "close_raw": 9.21, "prev_close_raw": 9.16,
           "volume": 1_000_000.0}
    raw = engine._in_raw_prices(bar)
    assert raw["open"] == pytest.approx(9.21, abs=1e-6)
    assert raw["high"] == pytest.approx(20.63 * 9.21 / 20.4785, abs=1e-6)
    decision = rules.decide_fill("BUY", raw, prev_close_raw=bar["prev_close_raw"],
                                 ratio=SETTINGS.trading.main_limit,
                                 slippage_rate=SETTINGS.cost.slippage_rate)
    assert decision.fillable
    assert decision.price == pytest.approx(9.21 * 1.0008, abs=0.01)

    # 因子为 1 的 bar 一个数都不许动（停牌、次新股、没有分红的票都走这条路）。
    assert engine._in_raw_prices({**bar, "close_raw": 20.4785})["open"] == 20.4785


def test_open_above_the_limit_band_raises_instead_of_looking_like_a_seal():
    """口径错了要抛，不能表达成"买不到"。

    "开盘涨停买不到"是一个合法结果，系统会顺延下一位、继续跑；口径错也是这个结果，
    但它会安静地吞掉整段行情。判据用"高于涨停价一个最小变动单位"——这种成交在
    交易所不存在，出现即口径错。
    """
    with pytest.raises(rules.DataCaliberError):
        rules.decide_fill("BUY", {"open": 20.48, "volume": 1e6}, prev_close_raw=9.16,
                          ratio=SETTINGS.trading.main_limit,
                          slippage_rate=SETTINGS.cost.slippage_rate)
    # 贴板与贴板之下仍然走原来的判定，不抛。
    assert not rules.decide_fill("BUY", {"open": 10.08, "volume": 1e6}, prev_close_raw=9.16,
                                 ratio=0.10, slippage_rate=0.0).fillable


def test_t_plus_one_only_blocks_same_day():
    day = date(2020, 1, 6)
    assert rules.sellable_qty(500, 0, day, day) == 0
    assert rules.sellable_qty(500, 500, date(2020, 1, 3), day) == 500
    # 周五买、周一卖：自然日差 3，仍然可卖。
    assert rules.sellable_qty(500, 0, date(2020, 1, 3), date(2020, 1, 6)) == 500


def test_exrights_is_detected_by_the_reference_price():
    assert rules.exrights_ratio(10.00, 10.00) is None
    assert rules.exrights_ratio(7.00, 10.00) == pytest.approx(0.7)


# ====================================================================== 账本
def _state(cash=50_000.0) -> account_module.AccountState:
    return account_module.AccountState(account_id=1, initial_cash=cash, cash=cash)


def test_buy_then_sell_moves_cash_by_amount_plus_fee():
    state = _state()
    state.apply_buy("600001", 800, 10.0, fee=5.0, day=date(2020, 1, 2))
    assert state.cash == pytest.approx(50_000 - 8_000 - 5)
    # 成本含买入费用：8,005 ÷ 800（库里的精度是 4 位小数）
    assert state.holdings["600001"].avg_cost == pytest.approx(10.00625, abs=1e-4)
    assert state.holdings["600001"].sellable_qty == 0

    state.refresh_sellable(date(2020, 1, 3), t_plus=1)
    assert state.holdings["600001"].sellable_qty == 800

    realized = state.apply_sell("600001", 800, 11.0, fee=5.0, day=date(2020, 1, 3))
    assert realized == pytest.approx((11.0 - 10.00625) * 800 - 5, abs=0.05)
    assert "600001" not in state.holdings         # 清仓要整只消失
    assert state.fees_paid == pytest.approx(10.0)


def test_buy_must_be_whole_lots_and_sell_cannot_exceed_settled():
    state = _state()
    with pytest.raises(account_module.AccountError):
        state.apply_buy("600001", 150, 10.0, fee=5.0, day=date(2020, 1, 2))
    state.apply_buy("600001", 200, 10.0, fee=5.0, day=date(2020, 1, 2))
    with pytest.raises(account_module.AccountError):
        state.apply_sell("600001", 100, 10.0, fee=5.0, day=date(2020, 1, 2))  # T+1


def test_expected_inflow_is_not_cash_but_counts_as_available():
    state = _state(cash=0.0)
    state.expect(1_000.0)
    assert state.cash == 0.0                      # cash 是事实
    assert state.available_cash == 1_000.0        # expected_inflow 是预期
    state.settle_expected(1_000.0)
    assert state.available_cash == 0.0


def test_replay_reproduces_the_ledger():
    trades = [
        {"code": "600001", "side": "BUY", "qty": 800, "price": 10.0, "fee": 5.0},
        {"code": "600001", "side": "SELL", "qty": 800, "price": 11.0, "fee": 5.0},
    ]
    summary = account_module.replay(trades)
    assert summary.realized_pnl == pytest.approx((11.0 - 10.00625) * 800 - 5, abs=1e-6)
    assert summary.positions == {}


def test_consistency_flags_negative_cash():
    state = _state(cash=-10.0)
    assert state.consistency()["ok"] is False


# ====================================================================== 撮合与费用
def _bar(open_price, prev, volume=1_000.0):
    return {"open": open_price, "prev_close_raw": prev, "volume": volume}


def test_match_uses_open_plus_slippage_and_minimum_commission():
    result = broker.match("BUY", 800, _bar(10.0, 10.0), settings=SETTINGS, code="600001")
    assert result.filled
    assert result.price == pytest.approx(10.01)          # 10.0 × 1.0008 → 10.008 → 10.01
    # 佣金 8,008 × 0.03% = 2.4 被 5 元地板托住，再加过户费 0.08。
    assert result.fee == pytest.approx(5.08)
    assert result.qty == 800


def test_match_shrinks_to_affordable_lots():
    result = broker.match("BUY", 800, _bar(10.0, 10.0), settings=SETTINGS, code="600001",
                          available_cash=4_100.0)
    assert result.filled and result.qty == 400           # 4,004 + 5 元费用 ≤ 4,100
    none = broker.match("BUY", 800, _bar(10.0, 10.0), settings=SETTINGS, code="600001",
                        available_cash=500.0)
    assert not none.filled and "资金不足" in none.reason


def test_sell_fee_includes_stamp_tax():
    result = broker.match("SELL", 800, _bar(10.0, 10.0), settings=SETTINGS, code="600001")
    assert result.filled and result.price == pytest.approx(9.99)   # 10.0 × 0.9992 → 9.992
    amount = 800 * result.price
    expected = max(amount * 0.0003, 5.0) + amount * 0.0005 + amount * 0.00001
    assert result.fee == pytest.approx(expected, abs=0.01)


# ====================================================================== 风控链
def test_check_order_is_the_spec_order_verbatim():
    assert risk.CHECK_ORDER == (
        "数据有效性", "交易规则", "单只金额", "单只权重", "总仓位",
        "持仓数量", "行业集中度", "相关性", "重复订单", "账户一致性",
    )


def _ctx(**kwargs) -> risk.RiskContext:
    holdings = kwargs.pop("holdings", {})
    return risk.RiskContext(
        day=date(2020, 1, 6), total_value=kwargs.pop("total_value", 50_000.0),
        available_cash=kwargs.pop("available_cash", 50_000.0),
        market_value=kwargs.pop("market_value", 0.0),
        holdings=holdings, prices=kwargs.pop("prices", dict(PRICES)),
        settings=SETTINGS, **kwargs,
    )


def test_first_failing_check_decides_the_label():
    ctx = _ctx()
    # 金额高于上限 → 由"单只金额"拒绝，不是"单只权重"（权重其实也超了）。
    verdict = risk.check_buy(ctx, risk.Intent("600001", risk.BUY, 1000, 10.0))
    assert not verdict.allowed and verdict.rejection.check == "单只金额"


def test_the_amount_band_scales_with_the_account_at_both_ends():
    """8.3.4 的第 3、4 步都按权重判，不按 5,333 / 9,000 这两个绝对数判。

    十六年回放跑到 2020-06-18 时总资产 31,714.67、现金满仓、market_value 0.00，
    攒了 110,103 条"价格盲区"——[5,333, 5,708] 这个窗口只覆盖 53.33~57.08 元，
    等于一只都买不进去，账户在 100% 现金里躺了半年。
    """
    ctx = _ctx(total_value=31_714.0, available_cash=31_714.0, market_value=0.0)
    # 3,300 元 = 10.4%，低于 10.7% 的下限（3,393 元）→ 还是拒。
    low = risk.check_buy(ctx, risk.Intent("600001", risk.BUY, 300, 11.0))
    assert not low.allowed and low.rejection.check == "单只金额"
    # 4,400 元 = 13.9%，在区间内 → 必须放行。5,333 那个绝对下限已经不再拦它。
    ok = risk.check_buy(ctx, risk.Intent("600001", risk.BUY, 400, 11.0))
    assert ok.allowed, ok.rejection and ok.rejection.note
    # 6,000 元 = 18.9%，高于 18% 的上限（5,708 元）→ 拒。
    high = risk.check_buy(ctx, risk.Intent("600001", risk.BUY, 600, 10.0))
    assert not high.allowed and high.rejection.check == "单只金额"


def test_missing_industry_is_skipped_not_passed():
    ctx = _ctx()
    verdict = risk.check_buy(ctx, risk.Intent("600001", risk.BUY, 800, 10.0))
    assert verdict.allowed
    assert "行业集中度(无行业数据)" in verdict.skipped


def test_duplicate_order_is_blocked():
    ctx = _ctx(pending={("600001", risk.BUY): 800})
    verdict = risk.check_buy(ctx, risk.Intent("600001", risk.BUY, 800, 10.0))
    assert not verdict.allowed and verdict.rejection.check == "重复订单"


def test_planned_sells_free_a_slot():
    holding = account_module.Holding("600001", 800, 800, 10.0, last_price=10.0)
    holdings = {"600001": holding}
    for code in ("600002", "600003", "600004", "600005", "600006"):
        holdings[code] = account_module.Holding(code, 500, 500, 10.0, last_price=10.0)
    intent = risk.Intent("600007", risk.BUY, 500, 16.0)

    blocked = risk.check_buy(_ctx(holdings=holdings), intent)
    assert not blocked.allowed and blocked.rejection.check == "持仓数量"

    freed = risk.check_buy(_ctx(holdings=holdings, leaving={"600002"}), intent)
    assert freed.allowed


def test_planned_sells_free_exposure_too():
    """7.6.1 先卖后买：正在卖出的那只不能算进"成交后的仓位"。

    手上 1 只（8,000，正在卖）+ 5 只满仓（42,000），总资产 5 万。第 6 笔买 8,000
    在"成交后仓位"里应当是 (50,000 − 8,000 + 8,000) ÷ 50,000 = 100%，刚好不超；
    把正在卖的那 8,000 也算进去就成了 116%，第 6 只永远买不到——每次换手少买一只，
    账面上只表现为"现金一直闲着"。
    """
    holdings = {"600001": account_module.Holding("600001", 800, 800, 10.0, last_price=10.0)}
    for code in ("600002", "600003", "600004", "600005", "600006"):
        holdings[code] = account_module.Holding(code, 700, 700, 12.0, last_price=12.0)
    intent = risk.Intent("600007", risk.BUY, 500, 16.0)
    base = dict(holdings=holdings, market_value=50_000.0)

    blocked = risk.check_buy(_ctx(**base), intent)
    assert not blocked.allowed and blocked.rejection.check == "总仓位"

    freed = risk.check_buy(_ctx(**base, leaving={"600001"}), intent)
    assert freed.allowed


def test_kill_switch_round_trip(repo):
    assert risk.is_killed(repo) is False
    risk.kill_switch(repo, date(2020, 1, 6), "人工触发")
    assert risk.is_killed(repo) is True
    risk.resume(repo, date(2020, 1, 7), "人工恢复")
    assert risk.is_killed(repo) is False


def test_anomaly_needs_every_new_position_to_drop():
    closes = {code: 9.0 for code in PRICES}
    prev = {code: 10.0 for code in PRICES}
    assert len(risk.detect_data_anomaly(closes, prev, list(PRICES), -0.08)) == len(PRICES)
    closes["600001"] = 9.5                        # 一只没跌够
    assert len(risk.detect_data_anomaly(closes, prev, list(PRICES), -0.08)) == len(PRICES) - 1


# ====================================================================== 一日闭环
def test_sizing_band_is_a_weight_band_not_two_yuan_constants():
    """8.1 的 10.7%～18% 才是生效规则，5,333～9,000 是它在 5 万本金上的取值。

    把元写死成永久常量，会在总资产的两端各造一个死区：84,112（= 9,000 ÷ 10.7%）
    以上"≤ 9,000"与"≥ 10.7%"无解；3.2 万（= 6 × 5,333）以下六个仓位各 5,333
    就超过总资产。两个死区都是实测撞出来的，账户都冻结在 100% 现金里。
    """
    risk_cfg = SETTINGS.risk
    # 初始资金上两个写法必须重合（配置校验强制 amount_min / initial == weight_min）。
    floor, ceiling = engine.sizing_band(50_000.0, SETTINGS)
    assert floor == pytest.approx(5_350.0) and ceiling == pytest.approx(9_000.0)
    assert 0.0 <= floor - risk_cfg.amount_min < 20.0
    assert ceiling == pytest.approx(risk_cfg.amount_max)

    # 60,000 ÷ 6 = 10,000，仍在 18%（10,800）以内，不砍。
    qty, amount, note = engine.position_sizing(60_000.0, 10.0, SETTINGS)
    assert note == "" and (qty, amount) == (1_000, 10_000.0)

    # 5 万上：8,333 ÷ 10 元只够 8 手，落在 8,000 元（16%），区间内。
    qty, amount, note = engine.position_sizing(50_000.0, 10.0, SETTINGS)
    assert note == "" and (qty, amount) == (800, 8_000.0)

    # 两端都必须在区间内且不为零，否则 8.3.4 会把每一张买单都拒掉。
    for total in (12_000.0, 31_714.0, 100_000.0, 200_000.0, 1_000_000.0):
        qty, amount, note = engine.position_sizing(total, 10.0, SETTINGS)
        assert qty > 0 and note == "", f"总资产 {total:,.0f} 买不了"
        assert risk_cfg.weight_min <= amount / total <= risk_cfg.weight_max


def test_sizing_refuses_prices_in_the_blind_zone():
    # 8.2 明写的盲区：50 元时 1 手是 5,000 元，低于 5,333 的下限，而 2 手要 10,000
    # 又超过初始资金上 18% 的上限（9,000）。这个价位"买得到但买不满"，只能不做。
    qty, amount, note = engine.position_sizing(50_000.0, 50.0, SETTINGS)
    assert qty == 0 and "价格盲区" in note


def test_size_rule_nearest_only_moves_inside_the_same_band():
    """8.2.1：`nearest` 只在**已经合法的区间**内换手数，不动任何一个数。

    默认 `floor` 是现行规则，所以下面第一段必须与 `test_sizing_band_...` 逐位相同；
    换成 `nearest` 之后，5 万本金 / 28 元这一档从 2 手（5,600，11.2%）变成
    3 手（8,400，16.8%）——两者都落在 10.7%～18% 里，9,000 的硬顶没有被碰。
    48 元仍然是盲区（2 手 9,600 超过 9,000），说明"区间内最近"不会把
    8.2 的盲区偷偷填掉。
    """
    nearest = replace(SETTINGS, risk=replace(SETTINGS.risk, size_rule="nearest"))
    assert SETTINGS.risk.size_rule == "floor"

    # 默认行为不变
    assert engine.position_sizing(50_000.0, 28.0, SETTINGS)[:2] == (200, 5_600.0)

    qty, amount, note = engine.position_sizing(50_000.0, 28.0, nearest)
    assert note == "" and (qty, amount) == (300, 8_400.0)
    assert amount <= SETTINGS.risk.weight_max * 50_000.0

    for price in (2.0, 10.0, 19.9, 28.0, 45.0, 62.0, 83.3, 200.0):
        for total in (12_000.0, 50_000.0, 74_018.0, 200_000.0):
            qty, amount, note = engine.position_sizing(total, price, nearest)
            if qty == 0:
                continue
            floor_amt, ceiling_amt = engine.sizing_band(total, nearest)
            assert floor_amt - 1e-9 <= amount <= ceiling_amt + 1e-9, (price, total, amount)
    assert engine.position_sizing(50_000.0, 48.0, nearest)[0] == 0


def test_rebalance_day_is_anchored_on_the_calendar():
    calendar = [d.date() for d in DAYS]
    assert engine.is_rebalance_day(calendar, calendar[0], 20) is True
    assert engine.is_rebalance_day(calendar, calendar[H + 3], 20) is False


def test_empty_account_builds_on_the_first_day_even_off_cycle(repo):
    """新账户从调仓周期中间起步：第一天就建仓，不捧着现金白等 19 个交易日。

    回测里日历第一天本来就是调仓日（index 0），所以这条只在实盘/演练从周期中间
    起步时才起作用；建好仓之后立刻恢复"非调仓日不买"（7.6.1）。
    """
    settings = replace(SETTINGS, strategy=replace(SETTINGS.strategy, rebalance_days=20))
    calendar = [d.date() for d in DAYS]
    assert engine.is_rebalance_day(calendar, DAY(0).date(), 20) is False

    portal = _portal()
    _save_ranks(repo, DAY(0).date())
    first = engine.run_session(portal, repo, DAY(0), settings)
    assert first.rebalance is True
    assert len(first.planned) == settings.strategy.n_hold
    assert any("空账户首次建仓" in note for note in first.notes)

    _save_ranks(repo, DAY(1).date())
    second = engine.run_session(portal, repo, DAY(1), settings)
    assert second.rebalance is False
    assert [plan.code for plan in second.planned if plan.side == risk.BUY] == []


def test_buy_sizing_shrinks_to_the_cash_on_hand():
    """现金不够时按整手往下砍到付得起，而不是挂一张必然被"账户一致性"拒掉的单。

    整笔放弃的代价是空位空到下一个调仓日（最多 20 个交易日），而 8.1 的权重区间
    本来就允许单笔小于目标；砍到下限以下则不做——5 元最低佣金会把半仓的成本率
    抬到 0.5% 以上。
    """
    # 10 元 × 100 股；目标 9,000 元 = 9 手。现金 7,000 → 砍到 6 手 6,000 元。
    assert engine._fit_cash(900, 10.0, 7_000.0, 5_333.0, SETTINGS) == (600, 6_000.0)
    # 现金 6,000 差 5.06 元手续费，5 手只有 5,000 < 5,333 下限 → 不做。
    assert engine._fit_cash(900, 10.0, 6_000.0, 5_333.0, SETTINGS) == (0, 0.0)


def test_shrinking_never_rejects_an_order_8_2_already_accepted():
    """收缩只能因为"现金不够"，不能因为"金额不够大"。

    下限一度写成 `max(5,333, 10.7% × 总资产)`，于是在总资产 5.9 万（下限
    6,347）时，价格落在 (53.3, 63.4) 的票只能买 1 手 = 5,333~6,340 元：够不着
    下限、2 手又超 9,000 的目标，整笔被否，而且它后面那几个空位也一起被扔掉
    （早期实现里是 `return` 而不是 `continue`）。2010-12-30 就是这样：一次调仓
    卖了 4 只、只买了 1 只，年末只有 3 只持仓、57.9% 现金。

    现在下限统一由 `engine.sizing_band()` 给（10.7% × 总资产），`_fit_cash` 只回答
    "现金够不够"这一个问题；这条测试把那个下限显式传进去，钉的就是它不会自己
    再叠一条更严的规则。
    """
    # 60 元 × 100 股 = 6,000 元：在 10.7% 的下限之上，就该买。
    assert engine._fit_cash(100, 60.0, 100_000.0, 5_333.0, SETTINGS) == (100, 6_000.0)
    # 60 元 × 100 股 = 6,000 元，现金只有 5,000：这才是真买不起。
    assert engine._fit_cash(100, 60.0, 5_000.0, 5_333.0, SETTINGS) == (0, 0.0)


def test_unranked_holding_does_not_trigger_the_buffer(repo):
    """没有名次 ≠ 排名下滑：掉出池子不卖，交回给 7.7.3 的强制换仓期。

    与 `research/evaluate.simulate()` 的判据保持一致（`np.isfinite(r) and r > sell_rank`）。
    把它当成缓冲区卖出，等于让"掉出池子"多换一笔手。
    """
    for index in range(3):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(_portal(), repo, DAY(0), SETTINGS)
    engine.run_session(_portal(), repo, DAY(1), SETTINGS)          # T+1 成交

    ranked = dict(RANKED)
    ranked.pop("600001")                    # 掉出池子：当天没有名次
    _save_ranks(repo, DAY(2).date(), ranked)
    third = engine.run_session(_portal(), repo, DAY(2), SETTINGS)
    assert [plan.code for plan in third.planned if plan.side == risk.SELL] == []


def test_one_day_loop_generates_orders_then_fills_them(repo):
    day1, day2 = DAY(0).date(), DAY(1).date()
    portal = _portal()
    _save_ranks(repo, day1)
    _save_ranks(repo, day2)

    first = engine.run_session(portal, repo, day1, SETTINGS)
    assert first.rebalance is True
    assert len(first.planned) == SETTINGS.strategy.n_hold
    assert all(plan.side == risk.BUY for plan in first.planned)
    assert len(repo.open_orders()) == SETTINGS.strategy.n_hold
    assert repo.account()["cash"] == pytest.approx(50_000.0)    # 下单不扣现金，只冻结

    second = engine.run_session(portal, repo, day2, SETTINGS)
    assert second.filled == SETTINGS.strategy.n_hold
    assert repo.account()["cash"] < 50_000.0
    assert len(repo.positions(repo.account()["id"])) == SETTINGS.strategy.n_hold
    assert len(repo.trades()) == SETTINGS.strategy.n_hold
    # 成交价是 T+1 开盘价 × (1+滑点)，不是 T 日收盘价。
    trade = repo.trades()[0]
    assert trade["price"] > trade["price"] * 0.99
    assert second.equity["total_value"] < 50_000.0               # 费用是真实成本


def test_running_the_same_day_twice_places_no_second_round(repo):
    day1 = DAY(0).date()
    portal = _portal()
    _save_ranks(repo, day1)

    engine.run_session(portal, repo, day1, SETTINGS)
    again = engine.run_session(portal, repo, day1, SETTINGS)
    assert again.planned == []                          # 还挂着的买单已经占了位置
    assert again.filled == 0                            # 今天下的单不能拿今天的开盘价成交
    assert len(repo.open_orders()) == SETTINGS.strategy.n_hold


def test_t_plus_one_blocks_selling_the_day_after_the_buy(repo):
    portal = _portal()
    for index in range(3):
        _save_ranks(repo, DAY(index).date())

    engine.run_session(portal, repo, DAY(0), SETTINGS)      # 下单
    filled = engine.run_session(portal, repo, DAY(1), SETTINGS)   # T+1 开盘成交
    assert filled.filled == SETTINGS.strategy.n_hold
    account = account_module.AccountState.from_repo(repo)
    assert all(h.sellable_qty == 0 for h in account.holdings.values())

    engine.run_session(portal, repo, DAY(2), SETTINGS)      # 再过一天就该解锁
    account = account_module.AccountState.from_repo(repo)
    assert all(h.sellable_qty == h.qty for h in account.holdings.values())


def test_limit_up_open_is_skipped_and_the_next_candidate_is_bought(repo):
    # 第 1 名（600001，昨收 10.00）在成交日开盘正好涨停 11.00。
    portal = _portal(opens={"600001": {H + 1: 11.00}})
    for index in range(2):
        _save_ranks(repo, DAY(index).date())

    engine.run_session(portal, repo, DAY(0), SETTINGS)
    second = engine.run_session(portal, repo, DAY(1), SETTINGS)

    assert [item["code"] for item in second.cancelled] == ["600001"]
    assert any("顺延补位" in note for note in second.notes)
    # 补位买的是第 7 名 600007（涨停的那只当天不再重试），明天开盘才成交。
    assert [plan.code for plan in second.planned] == ["600007"]
    held = {row["code"] for row in repo.positions(repo.account()["id"])}
    assert "600001" not in held and len(held) == SETTINGS.strategy.n_hold - 1
    assert [o["code"] for o in repo.open_orders()] == ["600007"]

    engine.run_session(portal, repo, DAY(2), SETTINGS)
    held = {row["code"] for row in repo.positions(repo.account()["id"])}
    assert len(held) == SETTINGS.strategy.n_hold and "600007" in held


def test_deferred_sell_keeps_the_position_and_retries(repo):
    """跌停卖不掉：订单留在挂单里，持仓不动，记一条 卖单失效。"""
    portal = _portal()
    for index in range(4):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(portal, repo, DAY(0), SETTINGS)
    engine.run_session(portal, repo, DAY(1), SETTINGS)

    # 第三天 600001 一字跌停开盘，同时排名掉出卖出缓冲区；第四天继续跌停。
    crash = {"600001": {H + 2: 9.00, H + 3: 8.10}}
    portal = _portal(opens=crash, closes={"600001": {H + 2: 9.00, H + 3: 8.10}})
    ranked = dict(RANKED)
    ranked["600001"] = 200                       # 跌出 sell_rank（120）
    _save_ranks(repo, DAY(2).date(), ranked)

    third = engine.run_session(portal, repo, DAY(2), SETTINGS)
    assert [plan.code for plan in third.planned if plan.side == risk.SELL] == ["600001"]
    assert repo.open_orders(repo.account()["id"])

    fourth = engine.run_session(portal, repo, DAY(3), SETTINGS)
    assert [item["code"] for item in fourth.deferred] == ["600001"]
    # 持仓原样留着，等下一个交易日再试；卖单仍挂在库里。
    assert "600001" in {row["code"] for row in repo.positions(repo.account()["id"])}
    assert repo.risk_events("卖单失效")
    assert [o["code"] for o in repo.open_orders()] == ["600001"]


def test_exrights_sale_fills_on_the_close_before_the_gap(repo):
    """9.3 末段：明天除权 → **今天收盘价成交**，不允许持仓跨过除权日。

    判据是"下一根的 `prev_close_raw` ≠ 今天的 `close_raw`"。这条规则错过两次：
    先是一段死代码（窗口只取到 T 日，`rows.iloc[index + 1]` 永远越界，于是"今年
    没有除权事件"）；后来检测修好了，成交却按 10.3 挂在次日开盘——而除权日的开盘价
    就是除权后的价格，规则要躲的那笔缺口一分不少地落回账上。十六年回放里 65 笔
    除权卖出平均 **-8.26%**，其中约 6.7pp 是缺口本身（= 1 − 除权比例），折合约
    4.5pp/年；第零阶段脚本不复权、不判除权，同一批持仓没有这笔亏损。
    """
    for index in range(4):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(_portal(), repo, DAY(0), SETTINGS)
    engine.run_session(_portal(), repo, DAY(1), SETTINGS)      # T+1 开盘成交
    before = account_module.AccountState.from_repo(repo)
    cash_before = before.cash

    # DAY(2) 收盘时看得到 DAY(3) 的除权参考价 9.00（今天收盘 10.00），比例 0.9。
    exrights = {"600001": {H + 3: 9.00}}
    third = engine.run_session(_portal(refs=exrights), repo, DAY(2), SETTINGS)
    sells = [plan for plan in third.planned if plan.side == risk.SELL]
    assert [plan.code for plan in sells] == ["600001"]
    assert sells[0].reason == engine.EXIT_REASONS["exrights"]

    # 当天成交：成交价 = 今天收盘 10.00 × (1 − 0.08% 滑点) 取整，不是明天那个 9.00。
    assert [item["code"] for item in third.executed] == ["600001"]
    assert third.executed[0]["price"] == pytest.approx(9.99)
    trade = repo.db.conn.execute(
        "SELECT traded_at, price FROM trades WHERE code = '600001' AND side = 'SELL'"
    ).fetchone()
    assert str(trade["traded_at"])[:10] == DAY(2).date().isoformat()

    after = account_module.AccountState.from_repo(repo)
    assert "600001" not in after.holdings                    # 位置今天就没了
    assert after.cash > cash_before                          # 回款当天到账
    # 不能留下 "600001 的卖单还在挂"；空出来的位置当天就该被下一只补上（这里补的是
    # 600007），所以只断言"没有残留的卖单"，而不是"一张挂单都没有"。
    assert [o["code"] for o in repo.open_orders() if str(o["side"]) == "SELL"] == []
    assert "600001" not in {str(o["code"]) for o in repo.open_orders()}
    # 当天也不许把它买回来：卖在除权前、买在除权后，一来一回凭空多一批股数。
    assert "600001" not in {str(plan.code) for plan in third.planned if plan.side == risk.BUY}

    # 关键一条：除权日净值不许被这个缺口砸下去。合成数据里其余六只价格是常量，
    # 所以 DAY(3) 的总资产应当与 DAY(2) 基本相等；按次日开盘成交就会少约 1/6 × 10%。
    fourth = engine.run_session(_portal(refs=exrights), repo, DAY(3), SETTINGS)
    assert abs(fourth.equity["total_value"] / third.equity["total_value"] - 1) < 0.01

    # 对照组：没有除权事件时，同一天不会平白多一张卖单。
    assert engine._exrights_next(_portal(), dict(PRICES), DAY(2), list(PRICES)) == set()


# ====================================================================== 9.3a 分红反推
# 实验口径：小除权事件（`k = 除权参考价 ÷ 前收 ≥ 0.95`）不再强制卖出，改成除权日
# 按股数计现金红利；大事件仍按 9.3 卖。判据写在规格 9.3a。
DIVIDEND_SETTINGS = replace(
    SETTINGS, trading=replace(SETTINGS.trading, corporate_action="dividend"))


def test_cash_dividend_is_exact_and_refuses_the_big_ones():
    """分得清才给数：`k ≥ 0.95` 时每股分红 = 前收 − 除权参考价，否则返回 None。

    数是从交易所的参考价里减出来的，所以是精确值，不是估计——`10.00 → 9.60`
    就是每股派 0.40，不是"大约 4%"。
    """
    assert rules.cash_dividend(9.60, 10.00) == pytest.approx(0.40, abs=1e-9)
    assert rules.cash_dividend(9.95, 10.00) == pytest.approx(0.05, abs=1e-9)
    # 大事件（10 送 10、10 送 5…）分不清现金与股份，一个都不许猜。
    assert rules.cash_dividend(5.00, 10.00) is None
    assert rules.cash_dividend(9.49, 10.00) is None          # k = 0.949，差一点也要拒
    # 没有事件（参考价就是前收）、或者参考价"高于"前收（配股溢价）都不算分红。
    assert rules.cash_dividend(10.00, 10.00) is None
    assert rules.cash_dividend(11.00, 10.00) is None
    # 边界本身：k 恰好 0.95 算小事件（判据写的是 ≥）。
    assert rules.cash_dividend(9.50, 10.00) == pytest.approx(0.50, abs=1e-9)


def test_a_small_exrights_pays_cash_and_keeps_the_shares(repo):
    """9.3a：小事件不再卖，改在除权日把现金打进账上，股数一股不动。

    拿掉这条规则要付两次钱：一次往返 0.30%，外加把持有窗口从中间切断。实测十六年
    69 张强制卖出里 82.6% 是这种"每股派几毛钱"的小事件（`logs/_exrights_k.py`）。
    """
    for index in range(4):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(_portal(), repo, DAY(0), SETTINGS)
    engine.run_session(_portal(), repo, DAY(1), SETTINGS)      # T+1 开盘成交
    held = account_module.AccountState.from_repo(repo)
    qty = held.holdings["600001"].qty

    # 10.00 → 9.60：k = 0.96，每股派 0.40 元。
    refs = {"600001": {H + 3: 9.60}}
    closes = {"600001": {H + 3: 9.60}}
    third = engine.run_session(_portal(closes=closes, refs=refs), repo, DAY(2),
                               DIVIDEND_SETTINGS)
    # 前一天收盘不再挂那张除权卖单——这是与 9.3 现行口径唯一的分叉点。
    assert [plan.code for plan in third.planned if plan.side == risk.SELL] == []
    assert third.dividends == []

    fourth = engine.run_session(_portal(closes=closes, refs=refs), repo, DAY(3),
                                DIVIDEND_SETTINGS)
    after = account_module.AccountState.from_repo(repo)
    assert after.holdings["600001"].qty == qty                   # 股数不变
    assert [item["code"] for item in fourth.dividends] == ["600001"]
    assert fourth.dividends[0]["amount"] == pytest.approx(qty * 0.40, abs=0.01)
    # 落库：9.3a 判据第 1、2 条（接线与对账）都靠这一条事件，不靠净值反推。
    events = repo.risk_events(engine.DIVIDEND)
    assert len(events) == 1
    assert "0.4000 元/股" in events[0]["reason"]
    assert f"{qty} 股" in events[0]["reason"]
    # 除权日净值不许被这个缺口砸下去：市值降多少，现金就多多少。
    assert (fourth.equity["total_value"] / third.equity["total_value"]
            == pytest.approx(1.0, abs=0.005))


def test_a_large_exrights_still_forces_the_sale(repo):
    """负对照：`k < 0.95`（10 送 10 这种）分不清现金与股份，仍按 9.3 强制卖出。

    如果这里也开始"分红"，说明分类器把送转当成了现金——那会把股数记错，
    而且错得看不出来（9.3a 的风险段写的就是这一条）。
    """
    for index in range(4):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(_portal(), repo, DAY(0), SETTINGS)
    engine.run_session(_portal(), repo, DAY(1), SETTINGS)
    exrights = {"600001": {H + 3: 5.00}}                        # k = 0.5
    third = engine.run_session(_portal(refs=exrights), repo, DAY(2), DIVIDEND_SETTINGS)
    sells = [plan for plan in third.planned if plan.side == risk.SELL]
    assert [plan.code for plan in sells] == ["600001"]
    assert sells[0].reason == engine.EXIT_REASONS["exrights"]
    assert third.dividends == []
    assert repo.risk_events(engine.DIVIDEND) == []


def test_corporate_action_rejects_a_typo():
    """拼错不许静默退回 sell——那会让 9.3a 悄悄变成"第三次重跑基线"。"""
    from core.settings import SettingsError, _corporate_action

    assert _corporate_action("DIVIDEND") == "dividend"
    assert _corporate_action(" sell ") == "sell"
    with pytest.raises(SettingsError):
        _corporate_action("divident")



# ====================================================================== 第四阶段：未来函数
def _boost_future(frame: pd.DataFrame, cutoff: int, factor: float = 3.0, *,
                  raw: bool = False) -> pd.DataFrame:
    """把第 `cutoff` 个交易日**之后**的可交易价格全部乘 `factor`（"未来暴涨"）。

    `close_raw` / `prev_close_raw` 默认不动：它们是交易所给的复权/除权参考价，
    `_exrights_next()` 会显式向后要一根 bar 判断明天是否除权（9.3 的知情未来读）。
    这里要证明的是"没有**别的**地方读了未来"，所以把那条已知的、有界的读
    排除在注入之外——不然测的是"除权公告算不算未来数据"，那是另一件事。

    `raw=True` 时连 `close_raw` 一起放大，并把 `prev_close_raw` 重算成上一行的
    `close_raw`：这才是"一次真实的价格变化"该有的样子。不重算的话，昨收与收盘
    对不上，会被 9.3 当成除权事件、被 9.2 当成口径错误（2026 段行情就是这么错
    的），测出来的差异与被测的那件事无关。
    """
    out = frame.copy()
    later = out["date"] > DAYS[cutoff]
    columns = ("open", "high", "low", "close", "volume", "amount")
    if raw:
        columns = columns + ("close_raw",)
    for column in columns:
        out.loc[later, column] = out.loc[later, column] * factor
    if raw:
        out["prev_close_raw"] = (out.groupby("code")["close_raw"].shift(1)
                                 .fillna(out["prev_close_raw"]))
    return out


def _digest(result) -> tuple:
    """一次交易日的可比较摘要：下了什么单、成交了什么、收盘净值多少。"""
    return (
        [(p.code, p.side, p.qty, round(float(p.price), 4), p.reason) for p in result.planned],
        [(e["code"], e["side"], e["qty"], round(float(e["price"]), 4)) for e in result.executed],
        [(c["code"], c["side"]) for c in result.cancelled],
        sorted((k, round(float(v), 2)) for k, v in result.equity.items()),
    )


def test_injecting_future_prices_changes_nothing(repo):
    """18.20：注入未来 5 个交易日的行情后，同一段回测结果必须完全不变。

    "未来暴涨"是最容易让回测凭空变好看的那种泄漏：成交价用到了 T+1 的开盘、
    估值用到了 T+1 的收盘、名次用了 T+1 才有的量价。这三种错在净值上都是
    **收益变高**，所以只看收益永远看不出来——只能拿"改未来、看过去"去撞。
    """
    from data.cache import FrameStore

    def run(portal):
        database = Database.memory()
        repository = Repository(database)
        repository.ensure_account(SETTINGS.account.initial_cash, DAY(0).date())
        seen = []
        for index in range(4):
            _save_ranks(repository, DAY(index).date())
            seen.append(_digest(engine.run_session(portal, repository, DAY(index), SETTINGS)))
        database.close()
        return seen

    plain = _portal()
    # 动作日是 DAY(0..3)，把 DAY(1) 之后的行情全部放大三倍：DAY(1) 自己的成交价
    # 不变，DAY(2)、DAY(3) 本来会看到的一切都变了。
    injected = _boost_future(_prices(), H + 1)
    # 两条断言都要：先确认"真的注进去了"，否则下面那条会变成"空跑一遍也相等"。
    assert not injected.equals(_prices())
    boosted = DataPortal(
        FrameStore({"prices": injected, "universe": _universe()}),
        benchmark_code="000905",
    )
    assert run(plain) == run(boosted)

    # 反向对照：把**次日**的价格连同原始价一起抬高 5%，摘要必须变。这一条证明上面
    # 的"相等"不是因为这套比对看不见价格——看不见价格的比对永远相等。不连原始价
    # 一起动的话，抬高的只是一个"复权后"的数，9.4 的折回会把它除回去，于是价格
    # 变化被口径抵消掉，测出来还是相等。
    # 幅度取 5% 而不是三倍：三倍是"一天涨 200%"，本身就该被 9.2 的口径判据拦下来
    # （涨停价之外的价格不存在），拿它做对照测的就不是"看得见价格"了。
    next_day = DataPortal(
        FrameStore({"prices": _boost_future(_prices(), H, factor=1.05, raw=True),
                    "universe": _universe()}),
        benchmark_code="000905",
    )
    assert run(next_day) != run(plain)


def test_the_only_future_read_in_a_session_is_the_exrights_lookahead(repo):
    """把"读了未来"这件事从"讲道理"变成"数得出来"。

    包一层 portal 记录每一次 `bars()` 的 `(start, end, as_of, fields)`，跑一个
    交易日，然后要求：**除了 `_exrights_next()` 那一处，所有取数的 `as_of` 都
    不晚于当天**。将来谁再往引擎里加一处"顺手多取两天"，这条会直接红。
    """
    day = DAY(1)
    # 除权检查是拿"持仓"去问"明天会不会除权"的，空账户那天它根本不会被调用
    # （`sorted(account.holdings)` 是空的）。所以先让 DAY(0) 把单挂上，DAY(1)
    # 开盘成交之后再测这一天的取数。
    _save_ranks(repo, DAY(0).date())
    engine.run_session(_portal(), repo, DAY(0), SETTINGS)
    _save_ranks(repo, day.date())

    calls: list[dict] = []

    class Recording:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def bars(self, *args, **kwargs):
            calls.append({
                "as_of": pd.Timestamp(kwargs["as_of"]).normalize(),
                "start": kwargs.get("start"),
                "fields": tuple(kwargs.get("fields") or ()),
            })
            return self._inner.bars(*args, **kwargs)

    session = engine.run_session(Recording(_portal()), repo, day, SETTINGS)
    assert session.filled == SETTINGS.strategy.n_hold, "这一天要先成交，后面才有持仓可问"

    assert calls, "一天下来至少要取一次行情，否则这条测试是空的"
    future = [c for c in calls if c["as_of"] > day]
    assert len(future) == 1, f"向未来取数应当只有除权那一处，实际 {len(future)} 处"
    assert future[0]["fields"] == ("prev_close_raw",)
    assert future[0]["start"] is not None and pd.Timestamp(future[0]["start"]) > day


# ====================================================================== 第四阶段：账实不符
def test_a_deferred_sell_cannot_fund_a_buy_the_next_morning(repo):
    """7.7.4 的卖单失效撞上 10.3 的先卖后买：不能用**没到账**的钱成交。

    2026-11-11 的 16 年回放炸在 2012-03-28：前一天收盘计划卖 4 只、买 6 只，
    买单的可用现金里含了 600145 的预计回款 8,898.46；第二天 600145 跌停封死、
    卖单顺延，那笔钱根本没到账，第 6 张单照样按 400 股成交，过账时现金只剩
    6,113.10，`apply_buy` 抛 AccountError 把整段回放打断。

    这条测试要的是"缩量而不是炸"：先卖后买的顺序不能变，卖不掉的回款当天
    也不能再当成钱用。所以除了"不抛错"，还要钉住一条恒等式——
    **花掉的 = 开始时的现金 − 结束时的现金**。等式成立，就说明没有一分钱是凭空来的。
    """
    portal = _portal()
    for index in range(3):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(portal, repo, DAY(0), SETTINGS)
    filled = engine.run_session(portal, repo, DAY(1), SETTINGS)
    assert filled.filled == SETTINGS.strategy.n_hold

    # DAY(2)：600001 跌出缓冲区要卖，600007 冲到第 1 名要买。买 600007 的钱里
    # 有一大半是"600001 明天开盘卖掉才到账"的回款——这正是 7.6.1 允许的换手。
    ranked = {"600007": 1, "600002": 2, "600003": 3, "600004": 4,
              "600005": 5, "600006": 6, "600008": 7, "600001": 200}
    _save_ranks(repo, DAY(2).date(), ranked)
    second = engine.run_session(portal, repo, DAY(2), SETTINGS)
    assert [p.code for p in second.planned if p.side == risk.SELL] == ["600001"]
    assert [p.code for p in second.planned if p.side == risk.BUY] == ["600007"]
    order_qty = next(p.qty for p in second.planned if p.code == "600007")

    # DAY(3)：600001 一字跌停（昨收 10.00，开盘 9.00），卖单顺延；600007 照常开盘。
    crash = _portal(opens={"600001": {H + 3: 9.00}}, closes={"600001": {H + 3: 9.00}})
    cash_before = repo.account()["cash"]
    third = engine.run_session(crash, repo, DAY(3), SETTINGS)

    assert [item["code"] for item in third.deferred] == ["600001"]
    assert "600001" in {row["code"] for row in repo.positions(repo.account()["id"])}
    # 600007 只能按"真实现金买得起"的手数成交，余量撤掉；一张也不成交也算通过。
    bought = [e for e in third.executed if e["code"] == "600007"]
    assert not bought or bought[0]["qty"] < order_qty, "卖单没成交，买单不可能全额成交"

    spent = sum(float(e["amount"]) + float(e["fee"]) for e in third.executed)
    assert repo.account()["cash"] == pytest.approx(cash_before - spent, abs=0.05)
    assert repo.account()["cash"] >= 0

    # 对照组：同一天 600001 没跌停（卖单照常成交），600007 就能全额买进来。
    # 没有这一条，上面的"缩量"可能只是"现金本来就不够"。
    plain = _portal()
    database = Database.memory()
    other = Repository(database)
    other.ensure_account(SETTINGS.account.initial_cash, DAY(0).date())
    for index in range(3):
        _save_ranks(other, DAY(index).date(), ranked if index == 2 else None)
    engine.run_session(plain, other, DAY(0), SETTINGS)
    engine.run_session(plain, other, DAY(1), SETTINGS)
    engine.run_session(plain, other, DAY(2), SETTINGS)
    control = engine.run_session(plain, other, DAY(3), SETTINGS)
    assert not [item for item in control.deferred if item["code"] == "600001"]
    assert [e["qty"] for e in control.executed if e["code"] == "600007"] == [order_qty]
    database.close()


# ====================================================================== 7.7.4 第 4 条
def test_two_limit_downs_before_a_sell_ban_rebuying_for_20_trading_days(repo):
    """连续两日跌停才卖掉 → 20 个交易日内禁止再买入，且**当天**就生效。

    这条规则此前没进代码：`trading.limit_ban_days` 读进 `Settings` 之后没有任何
    一处使用，是一把"配了但没人读"的键（2026-11-14 的配置审计第五处）。缺它的
    后果不是"少一条风控"，而是**与 research 的 `LIMIT_BAN_DAYS` 口径分叉**——
    同一个跌停卖出的标的，账户会立刻买回来，`simulate()` 不会。

    时间线（600001，主板 10%）：
      DAY(2) 跌到第 200 名 → 收盘挂卖单，当天收 9.00（跌停）
      DAY(3) 一字跌停 8.10 → 卖单失效顺延
      DAY(4) 开盘 8.20 卖掉；此时"成交前一交易日"的连续跌停数为 2 → 禁买令
      DAY(4) 收盘它回到第 1 名，仍然不许买
    """
    num = SETTINGS.trading.limit_ban_days
    assert num == 20, "7.7.4 第 4 条的固定数是 20 个交易日"

    portal = _portal()
    crash = _portal(opens={"600001": {H + 3: 8.10, H + 4: 8.20}},
                    closes={"600001": {H + 2: 9.00, H + 3: 8.10}})
    for index in range(3):
        _save_ranks(repo, DAY(index).date())
    engine.run_session(portal, repo, DAY(0), SETTINGS)
    engine.run_session(portal, repo, DAY(1), SETTINGS)

    # DAY(2)：跌出缓冲区，收盘挂卖单。
    ranked = {"600002": 1, "600003": 2, "600004": 3, "600005": 4,
              "600006": 5, "600007": 6, "600008": 7, "600001": 200}
    _save_ranks(repo, DAY(2).date(), ranked)
    engine.run_session(crash, repo, DAY(2), SETTINGS)

    # DAY(3)：一字跌停，卖不掉。
    _save_ranks(repo, DAY(3).date(), ranked)
    third = engine.run_session(crash, repo, DAY(3), SETTINGS)
    assert [item["code"] for item in third.deferred] == ["600001"]
    assert repo.active_trade_bans(repo.account()["id"], DAY(3).date()) == {}

    # DAY(4)：卖掉，禁买令当天落库；同一天它已经是第 1 名，也不许买。
    back_to_top = {"600001": 1, "600002": 2, "600003": 3, "600004": 4,
                   "600005": 5, "600006": 6, "600007": 7, "600008": 8}
    _save_ranks(repo, DAY(4).date(), back_to_top)
    fourth = engine.run_session(crash, repo, DAY(4), SETTINGS)
    assert [e["side"] for e in fourth.executed if e["code"] == "600001"] == ["SELL"]
    assert any("禁止再买入" in note for note in fourth.notes)

    bans = repo.active_trade_bans(repo.account()["id"], DAY(4).date())
    assert set(bans) == {"600001"}
    assert [r["code"] for r in repo.order_attempts() if r["rejected_by"] == engine.TRADE_BAN] \
        == ["600001"]
    assert [e["event_type"] for e in repo.risk_events(engine.TRADE_BAN)] == [engine.TRADE_BAN]

    # 解禁判据在仓库层：窗口是**含**末日的那一天，所以改到前一个交易日就该失效。
    assert bans["600001"] > str(DAY(4).date())
    repo.record_trade_ban(repo.account()["id"], "600001", DAY(4).date(), DAY(3).date(), "改短")
    assert repo.active_trade_bans(repo.account()["id"], DAY(4).date()) == {}


def test_ban_window_counts_trading_days_not_calendar_days():
    """20 个交易日不等于 20 个自然日：长假前后能差出两周。"""
    # 中间挖掉 10 个工作日（当作春节休市），第 20 个交易日就落到第 30 个自然日上。
    all_days = list(pd.bdate_range("2019-12-16", periods=40))
    calendar = all_days[:5] + all_days[15:]
    day = calendar[0]
    until = engine._ban_until(calendar, pd.Timestamp(day), 20)
    assert until == calendar[20].date()
    assert (until - day.date()).days > 25


# ====================================================================== 16.4 随机对照
def test_shuffled_ranks_shuffles_the_row_order_too(repo):
    """随机对照组必须连**返回顺序**一起洗。

    `_plan_buys` 是"按 `daily_universe` 的返回顺序依次买满空位"，而仓库层的 SQL 是
    `ORDER BY rank`。只替换 `rank` 的值、保留原来的行序，买入就变成"随机抽到的
    候选里、真实名次最靠前的几只"——对照组因此被抬高约 5pp/年
    （旧 7 个种子均值 +179%，真洗牌约 +1%，见 `logs/_shuffle_check.py`）。
    这条测试钉的是**顺序**，不是"名次集合被打乱"（后者一直是过的）。
    """
    from tools.run_backtest import ShuffledRanks

    codes = [f"{i:06d}" for i in range(1, 201)]
    real = {code: i for i, code in enumerate(codes, start=1)}
    _save_ranks(repo, DAY(0).date(), real)
    shuffled = ShuffledRanks(repo.db, 7)
    rows = shuffled.daily_universe(DAY(0).date())

    # 名次本身是一个排列，没有丢也没有重。
    assert sorted(int(r["rank"]) for r in rows) == list(range(1, 201))
    # 返回顺序 = 洗过之后的名次顺序。旧实现这里会失败：行序仍是真实名次。
    assert [int(r["rank"]) for r in rows] == sorted(int(r["rank"]) for r in rows)
    # 洗过之后前 40 名不再是真实前 40 名。均匀洗牌下 200 只里期望重合 8 只，
    # 旧实现是 40 只。
    head = {r["code"] for r in rows[:40]}
    assert sum(1 for code in head if real[code] <= 40) <= 20


# ================================================================== 7.6.1a 补位
def _refill_settings(days: int = 20):
    """7.6.1a 的开关打开，调仓周期拉长到 `days` 天：`DAYS` 一共 20 天，取 20 就
    只剩 index 0 是调仓日，其余都是非调仓日——那才是补位真正作用的范围。"""
    return replace(SETTINGS, strategy=replace(SETTINGS.strategy,
                                              rebalance_days=days, refill_after_exit=True))


def _forced_exit(repo, day, code: str = "600001", reason: str | None = None) -> None:
    repo.insert_order(f"O{abs(hash((str(day), code, reason))) % 10 ** 8}", 1, code,
                      risk.SELL, 100, 10.0, day,
                      reason=engine.EXIT_REASONS[reason] if reason else None)


def test_refill_needs_a_forced_exit_yesterday(repo):
    """补位的第一条：昨天必须真的掉了人。这条从 `orders` 读，不靠内存状态。"""
    calendar = list(DAYS)
    today = calendar[15]
    assert engine._refill_hole(repo, calendar, today, _refill_settings()) == ""
    _forced_exit(repo, calendar[14], reason="event")
    why = engine._refill_hole(repo, calendar, today, _refill_settings())
    assert why and engine.EXIT_REASONS["event"] in why


def test_refill_ignores_deliberate_de_risking(repo):
    """环境降档是**主动**降仓（7.8），补回去等于把降档撤销，所以它不算补位理由。"""
    calendar = list(DAYS)
    _forced_exit(repo, calendar[14], reason="tier")
    assert engine._refill_hole(repo, calendar, calendar[15], _refill_settings()) == ""


def test_refill_does_not_chain_off_a_rebalance_day(repo):
    """调仓日掉的洞当天已经用"先卖后买"补过，次日再补就是调仓之后又调一次仓。"""
    calendar = list(DAYS)
    _forced_exit(repo, calendar[5], reason="event")      # index 5 % 5 == 0
    assert engine._refill_hole(repo, calendar, calendar[6], _refill_settings(5)) == ""


def test_refill_happens_once_per_cycle(repo):
    """一个调仓周期只补一次：第二天再掉一个洞也不补，否则退化成每天调仓。"""
    calendar = list(DAYS)
    today = calendar[15]
    _forced_exit(repo, calendar[14], reason="event")
    assert engine._refill_hole(repo, calendar, today, _refill_settings()) != ""
    repo.insert_order("OB1", 1, "600002", risk.BUY, 700, 11.0, today,
                      reason=f"{engine.REFILL_TAG} 排名 2")
    assert engine._refill_hole(repo, calendar, today, _refill_settings()) == ""


def test_refill_is_off_unless_the_flag_is_set():
    """默认关。7.6.1a 是一次性实验，不许在正式库上悄悄生效。"""
    assert BASE.strategy.refill_after_exit is False
    cfg = Path(__file__).resolve().parents[1] / "data_store" / "bt_band.yaml"
    if not cfg.is_file():
        pytest.skip("实验配置不在（data_store 未随源码分发）")
    assert load_settings(cfg).strategy.refill_after_exit is False


def test_refill_buys_at_most_one_slot(repo):
    """`max_slots=1` 只压上限：三个空位也只买一个，且理由带上补位标记。"""
    account = account_module.AccountState.from_repo(repo, 50_000.0)
    for code, price in (("600001", 10.0), ("600002", 11.0), ("600003", 12.0)):
        account.holdings[code] = account_module.Holding(code, 500, 500, price,
                                                        last_price=price)
    ctx = _ctx(available_cash=account.available_cash, holdings=account.holdings)
    result = engine.SessionResult(day=date(2020, 1, 6))
    rows = [{"code": code, "rank": rank} for code, rank in RANKED.items()]
    engine._plan_buys(repo, account, ctx, rows, dict(PRICES), pd.Timestamp("2020-01-06"),
                      SETTINGS, result, dry_run=True, tag=engine.REFILL_TAG, max_slots=1,
                      names={code: f"样本{code[-1]}" for code in PRICES})
    assert len(result.planned) == 1
    assert result.planned[0].reason.startswith(engine.REFILL_TAG)


# ====================================================================== 20.7.1 第 9 条
def test_a_quiet_open_records_no_cash_short(repo):
    """没有跳空就没有这条事件——先证明它不会天天响，否则埋点等于噪声。"""
    portal = _portal()
    _save_ranks(repo, DAY(0).date())
    _save_ranks(repo, DAY(1).date())
    engine.run_session(portal, repo, DAY(0), SETTINGS)
    second = engine.run_session(portal, repo, DAY(1), SETTINGS)
    assert second.filled == SETTINGS.strategy.n_hold
    assert repo.risk_events(engine.CASH_SHORT) == []


def test_cash_short_records_the_gap_that_ate_the_order(repo):
    """冻结按 T 日收盘算、成交按 T+1 开盘付：高开 9% 就把冻结吃穿。

    这条埋点是 10.3b 结算时欠下的（20.7.1 第 9 条）：当时只能证明"多出来的撤单
    全是钱不够"，证明不了"钱不够是因为跳空"，因为冻结额/可用额/跳空比一个都没落库。

    这里直接压在撮合那一层（不放整段 `run_session`）：合成行情里价格是常数，
    仓位算出来总有富余，跳空根本撞不到现金上——那正是真实账本"池占用 0.884"的
    日子不撤单的原因。要验的是**接线**：钱不够的那一刻，四个数有没有落库。
    """
    account = _state(cash=8_000.0)
    account.frozen_cash = 8_005.08                      # 800 股 × 10.00 + 5.08 费用
    repo.insert_order("OB1", account.account_id, "600001", risk.BUY, 800, 10.0,
                      pd.Timestamp(DAY(0)))
    repo.update_order_status("OB1", "PENDING", DAY(0).date())   # 10.2 的状态机
    order = repo.open_orders()[0]
    bar = {"open": 10.9, "high": 10.95, "low": 10.8, "close": 10.9,
           "prev_close_raw": 10.0, "volume": 1_000_000.0}
    result = engine.SessionResult(day=DAY(1).date())
    engine._execute_open_orders(
        repo, account, [order], {"600001": bar}, _prices(), DAYS, SETTINGS,
        DAY(1), result, dry_run=False,
    )

    events = repo.risk_events(engine.CASH_SHORT)
    assert len(events) == 1, [e["reason"] for e in events]
    assert events[0]["action"] == "缩量成交"            # 700/800，不是整笔撤
    assert "冻结 8,005.08" in events[0]["reason"]
    assert "跳空 +9.00%" in events[0]["reason"]
    assert '"gap": 0.09' in (events[0]["payload"] or "")


def test_cash_short_payload_carries_the_four_numbers():
    """四个数缺一个都等于没记：冻结、可用、委托价、跳空。"""
    short = engine._cash_short(
        {"id": "O1", "code": "600001", "qty": 800, "price": 10.0}, 800,
        broker.MatchResult(False, reason="资金不足：可用 100.00 买不起 1 手"),
        {"open": 10.9}, own_cash=100.0, frozen=8_005.0,
    )
    assert short is not None
    assert short["frozen"] == 8_005.0 and short["available"] == 100.0
    assert short["order_price"] == 10.0 and short["open"] == 10.9
    assert short["gap"] == pytest.approx(0.09)
    # 开盘涨停那一类不许混进来：它不是钱的问题，顺延规则完全不同（9.2）。
    assert engine._cash_short(
        {"id": "O2", "code": "600002", "qty": 800, "price": 11.0}, 800,
        broker.MatchResult(False, reason="开盘涨停（12.10 ≥ 12.10，10% 带）"),
        {"open": 12.1}, own_cash=50_000.0, frozen=8_805.0,
    ) is None


