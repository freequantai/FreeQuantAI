# Copyright https://aquantai.hongsu.top/

"""不变量回归测试：把"算错了也不会报错"的那几处钉住。

这些测试不是覆盖率工具，它们是针对本次开发中真实踩到的坑写的。每一条都对应
一个曾经产生过（或几乎产生过）错误数字的具体机制：

    as-of 对齐      用 statDate 而不是 ann_date 会偷看未来，且结果看起来很正常
    等权基准        切片的右端点写错会少算一天，低估基准 → 放水验收门 4
    成本口径        按金额而不是比例累加，净值涨 8 倍后年化成本虚高 8 倍
    斜率方向        排名 1 是最好还是最差搞反，IC 符号整体反转
    择时 shift      不 shift 就是用当天收盘决定当天买卖
    单位换算        成交额阈值 5,000 万元与 5,000 元

运行：
    python research/test_invariants.py

只用标准库 unittest，不需要 pytest，也不联网、不读 cache/——
这样换一台机器、断网也能确认"代码还是对的"。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import config
import data
import evaluate
import factors
import report
import run_phase0
from data import asof_column, build_eligible


def _dates(n: int, start: str = "2020-01-01") -> pd.DatetimeIndex:
    return pd.bdate_range(start, periods=n)


# ====================================================================== 财务时点对齐
class TestAsOf(unittest.TestCase):
    """7.4.3：交易日 T 只能用 ann_date <= T 的最新一条，禁止偷看未来。"""

    def test_no_lookahead(self):
        dates = pd.DatetimeIndex(["2020-01-02", "2020-01-03", "2020-01-06"])
        codes = pd.Index(["000001"])
        fund = pd.DataFrame({
            "code": ["000001", "000001"],
            "ann_date": pd.to_datetime(["2020-01-02", "2020-01-06"]),
            "roe_ttm": [1.0, 2.0],
        })
        out = asof_column(fund, dates, codes, "roe_ttm")["000001"]

        # 01-03 只能用 01-02 公告的 1.0；2.0 在 01-06 才可见
        self.assertEqual(out.iloc[0], 1.0)
        self.assertEqual(out.iloc[1], 1.0)
        self.assertEqual(out.iloc[2], 2.0)

    def test_missing_before_first_announcement(self):
        """首次公告之前必须是 NaN，不能被 0 或均值填充（7.4.3 禁止均值填充）。"""
        dates = pd.DatetimeIndex(["2020-01-02", "2020-01-10"])
        codes = pd.Index(["000001"])
        fund = pd.DataFrame({
            "code": ["000001"],
            "ann_date": pd.to_datetime(["2020-01-05"]),
            "roe_ttm": [3.0],
        })
        out = asof_column(fund, dates, codes, "roe_ttm")["000001"]
        self.assertTrue(np.isnan(out.iloc[0]))
        self.assertEqual(out.iloc[1], 3.0)

    def test_unknown_code_is_all_nan(self):
        dates = _dates(5)
        codes = pd.Index(["000001", "000002"])
        fund = pd.DataFrame({
            "code": ["000002"],
            "ann_date": pd.to_datetime(["2020-01-01"]),
            "roe_ttm": [1.0],
        })
        out = asof_column(fund, dates, codes, "roe_ttm")
        self.assertTrue(out["000001"].isna().all())
        self.assertFalse(out["000002"].isna().any())


# ====================================================================== 因子定义
class TestFactorDefinitions(unittest.TestCase):
    def test_mom_window_and_skip(self):
        """MOM = P(t-skip) / P(t-skip-window) - 1，方向必须是"涨得多得分高"。"""
        px = pd.DataFrame({"A": np.arange(1.0, 11.0)}, index=_dates(10))
        mom = factors.factor_mom(px, window=3, skip=1)
        # t=4（第 5 行）：P(3)/P(0)-1 = 4/1-1 = 3
        self.assertAlmostEqual(mom["A"].iloc[4], 3.0)
        # 首 skip+window 行必须为空，不能填 0
        self.assertTrue(mom["A"].iloc[:4].isna().all())

    def test_vol_sign(self):
        """VOL 是负向因子：波动大的得分低。"""
        rng = np.random.default_rng(0)
        calm = 10.0 * np.cumprod(1.0 + rng.normal(0, 0.005, 120))
        wild = 10.0 * np.cumprod(1.0 + rng.normal(0, 0.050, 120))
        px = pd.DataFrame({"CALM": calm, "WILD": wild}, index=_dates(120))
        vol = factors.factor_vol(px)
        self.assertGreater(vol["CALM"].iloc[-1], vol["WILD"].iloc[-1])

    def test_val_direction(self):
        """VAL：同样的 EPS/BPS，价格越低（越便宜）得分越高。"""
        idx = _dates(2)
        px = pd.DataFrame({"CHEAP": [10.0, 10.0], "RICH": [100.0, 100.0]}, index=idx)
        eps = pd.DataFrame({"CHEAP": [1.0, 1.0], "RICH": [1.0, 1.0]}, index=idx)
        bps = pd.DataFrame({"CHEAP": [5.0, 5.0], "RICH": [5.0, 5.0]}, index=idx)
        val, ep = factors.factor_val(eps, bps, px)
        self.assertGreater(ep["CHEAP"].iloc[0], ep["RICH"].iloc[0])
        self.assertGreater(val["CHEAP"].iloc[0], val["RICH"].iloc[0])

    def test_sign_flip_applies_only_to_documented_factors(self):
        """第 1 轮的方向决定必须能被钉住：MOM 标 -1（动量其实是反转）、LIQ 同理。

        这一条被悄悄改回去的代价极大：合成 RankIC 会从 +0.09 掉回约 0，而报告照常
        输出、验收门照常给"不通过"，没人能看出是哪里变的。所以除了验证取反口径，
        还要把"哪些因子被标了 -1"钉在测试里，改它必须同时改这里。
        """
        idx = _dates(1)
        rank = {
            "MOM": pd.DataFrame({"X": [0.9], "Y": [0.1]}, index=idx),
            "VOL": pd.DataFrame({"X": [0.9], "Y": [0.1]}, index=idx),
        }
        out = factors.apply_sign(rank)
        # MOM 标了 -1：原来最好的 X 变成最差
        self.assertAlmostEqual(out["MOM"]["X"].iloc[0], 0.1)
        self.assertAlmostEqual(out["MOM"]["Y"].iloc[0], 0.9)
        # 未标注的因子原样透传
        self.assertAlmostEqual(out["VOL"]["X"].iloc[0], 0.9)

        self.assertEqual(sorted(config.FACTOR_SIGN), ["LIQ", "MOM"])
        self.assertTrue(set(config.FACTOR_SIGN) <= set(config.FACTOR_WEIGHTS))
        self.assertTrue(all(v in (-1, 1) for v in config.FACTOR_SIGN.values()))

    def test_composite_members_are_the_ones_that_pass_gate2(self):
        """第 1、2 轮删因子的结果必须被钉住：合成里只剩 MOM 与 LIQ。

        删 QLT / VOL / VAL 的共同依据是 16.6 第一步（IC 与 IC_IR 不达标先删），
        实测见 `_round2_probe.py`。把它们悄悄加回权重表，同样不会被任何断言发现，
        但门 2 会因此重新变红——而报告只会说"不通过"，不说为什么。
        """
        self.assertEqual(sorted(config.FACTOR_WEIGHTS), ["LIQ", "MOM"])
        # 三个被移出的因子，函数必须还在（复核时要能直接调用）
        self.assertTrue(callable(factors.factor_qlt))
        self.assertTrue(callable(factors.factor_vol))
        self.assertTrue(callable(factors.factor_val))

    def test_mom_skip_is_one_not_zero(self):
        """skip 必须 ≥1：回测在调仓日按当日收盘撮合，skip=0 会用到执行日那根 bar。"""
        self.assertGreaterEqual(config.MOM_SKIP, 1)
        self.assertLessEqual(config.MOM_SKIP, 3)


# ====================================================================== IC
class TestRowCorr(unittest.TestCase):
    def test_spearman_robust_to_monotone_rescale(self):
        """IC 与 RankIC 的差别来源：单调但非线性的变换。Pearson 被拉伸，Spearman 不受影响。"""
        idx = _dates(1)
        cols = list("ABCDE")
        a = pd.DataFrame([[1.0, 2.0, 3.0, 4.0, 5.0]], index=idx, columns=cols)
        b = pd.DataFrame([[1.0, 4.0, 9.0, 16.0, 25.0]], index=idx, columns=cols)

        sp = evaluate.row_corr(a, b, min_obs=3, chunk=10, method="spearman")
        pe = evaluate.row_corr(a, b, min_obs=3, chunk=10, method="pearson")
        self.assertAlmostEqual(sp.iloc[0], 1.0)
        self.assertLess(pe.iloc[0], 0.99)

    def test_min_obs_gate(self):
        """截面不足 min_obs 时不出数——宁可缺，也不能用小截面凑一个 IC。"""
        idx = _dates(1)
        cols = list("ABCDE")
        a = pd.DataFrame([[1.0, 2.0, np.nan, np.nan, np.nan]], index=idx, columns=cols)
        b = pd.DataFrame([[1.0, 2.0, 3.0, 4.0, 5.0]], index=idx, columns=cols)
        out = evaluate.row_corr(a, b, min_obs=3, chunk=10, method="spearman")
        self.assertTrue(np.isnan(out.iloc[0]))


# ====================================================================== 分位数组合
class TestQuantiles(unittest.TestCase):
    def test_non_overlapping(self):
        """16.4：分位数组合必须非重叠，否则同一段收益被重复计入、年化虚高。"""
        n_days, n_codes, holding = 300, 60, 15
        idx = _dates(n_days)
        cols = [f"{600000 + i:06d}" for i in range(n_codes)]
        rng = np.random.default_rng(1)
        score = pd.DataFrame(rng.normal(size=(n_days, n_codes)), index=idx, columns=cols)
        fwd = pd.DataFrame(rng.normal(0, 0.05, (n_days, n_codes)), index=idx, columns=cols)
        eligible = pd.DataFrame(True, index=idx, columns=cols)

        detail, _ = evaluate.quantile_portfolios(score, fwd, eligible, holding=holding)
        self.assertEqual(len(detail), (n_days - holding) // holding)
        # 相邻两期起点必须相距 holding 个交易日
        gaps = np.diff(detail.index.to_numpy())
        self.assertTrue(all(g == np.timedelta64(holding, "D") or g > np.timedelta64(0, "D")
                            for g in gaps))
        self.assertGreaterEqual(min(gaps), np.timedelta64(holding - 3, "D"))


# ====================================================================== 等权基准
class TestEqualWeightBenchmark(unittest.TestCase):
    def test_matches_compounded_uniform_growth(self):
        """两只股票每日都涨 1%，等权基准净值必须精确等于 1.01^(n-1)。

        这条测试专门盯切片右端点：写成 ret[start+1:end] 会每个周期丢一天。
        """
        n_days, growth = 10, 1.01
        idx = _dates(n_days)
        px = pd.DataFrame(
            {"600000": [10.0 * growth ** t for t in range(n_days)],
             "600001": [20.0 * growth ** t for t in range(n_days)]},
            index=idx,
        )
        eligible = pd.DataFrame(True, index=idx, columns=px.columns)
        res = evaluate.equal_weight_benchmark(px, eligible, rebalance=5)
        # 建仓日在第 0 天，收益落在第 1…n-1 天，共 n-1 个交易日
        self.assertAlmostEqual(float(res["equity"].iloc[-1]), growth ** (n_days - 1), places=10)

    def test_suspended_stock_does_not_break_mean(self):
        """某只票停牌（价格为 NaN）时，当日只对可交易的那几只求均值。"""
        idx = _dates(4)
        px = pd.DataFrame({"600000": [10.0, 11.0, 12.1, 13.31],
                           "600001": [10.0, np.nan, np.nan, 10.0]}, index=idx)
        eligible = pd.DataFrame(True, index=idx, columns=px.columns)
        res = evaluate.equal_weight_benchmark(px, eligible, rebalance=3)
        # 第 1 天只有 600000 有收益 10%
        self.assertAlmostEqual(float(res["equity"].iloc[1]), 1.10, places=10)


# ====================================================================== 策略回测
def _rotating_setup(n_codes: int = 8, n_days: int = 300):
    """构造一个必然产生换手的场景：排名每隔 10 天整体轮转一位。"""
    idx = _dates(n_days)
    cols = [f"{600000 + i:06d}" for i in range(n_codes)]
    rng = np.random.default_rng(2)
    ret = rng.normal(0.0005, 0.01, (n_days, n_codes))
    px = pd.DataFrame(10.0 * np.cumprod(1.0 + ret, axis=0), index=idx, columns=cols)
    rank = pd.DataFrame(
        np.array([[(k + t // 10) % n_codes + 1 for k in range(n_codes)] for t in range(n_days)],
                 dtype="float64"),
        index=idx, columns=cols,
    )
    return rank, px


def _crash_setup(drop: float, warm: int = 60, fall: int = 40, tail: int = 40,
                 n_codes: int = 8, rebound: float = 0.0):
    """先缓涨、再跌掉 drop、最后横盘（或按 rebound 反弹）——8.5 需要"曾经的高点"。

    没有前面的上涨就没有峰值，回撤恒为 0，任何档位都不会触发；这条场景把
    "峰值 → 下跌 → 横盘/反弹"三段写死，所以档位落点只由 drop 决定，可以被断言。
    所有票走同一条价格路径、排名恒定：换手降到零之后，仓位变化只来自熔断
    本身，不含缓冲区与强制换仓的干扰。

    rebound 是尾段从谷底回到峰值的比例（0 = 横盘、1 = 完全收复）。它专门用来
    区分"吸收态"：横盘时自有净值永远解不开降档，反弹时影子净值解得开。
    """
    n_days = warm + fall + tail
    idx = _dates(n_days)
    cols = [f"{600000 + i:06d}" for i in range(n_codes)]
    path = [10.0 * 1.004 ** t for t in range(warm)]
    top = path[-1]
    path += [top * (1.0 - drop) ** (k / max(fall - 1, 1)) for k in range(fall)]
    low = path[-1]
    back = low + (top - low) * rebound
    path += [low + (back - low) * (k + 1) / max(tail, 1) for k in range(tail)]
    px = pd.DataFrame({c: path for c in cols}, index=idx)
    rank = pd.DataFrame(1.0, index=idx, columns=cols)
    return rank, px


class TestSimulate(unittest.TestCase):
    def test_cost_monotone(self):
        """成本越高，净收益不能更高。这是回测的定义级不变量。"""
        rank, px = _rotating_setup()
        kwargs = dict(n_hold=2, buy_rank=2, sell_rank=3, sub_rank=4, rebalance=5)
        cheap = evaluate.simulate(rank, px, cost=0.0000, **kwargs)
        dear = evaluate.simulate(rank, px, cost=0.0100, **kwargs)

        self.assertGreater(cheap["trades"], 0, "场景没产生换手，比较没有意义")
        self.assertLessEqual(dear["annual"], cheap["annual"] + 1e-12)
        self.assertLess(dear["annual"], cheap["annual"])
        # 成本按比例累加：0 成本时年化成本必须恰好为 0
        self.assertEqual(cheap["annual_cost"], 0.0)
        self.assertGreater(dear["annual_cost"], 0.0)

    def test_annual_cost_is_a_ratio_not_a_sum(self):
        """成本口径：净值涨了 8 倍也不能让年化成本跟着涨 8 倍（按比例累加）。

        构造单边上涨、只建仓一次的行情，年化成本应约等于 单次成本 ÷ 年数。
        """
        n_days = 250
        idx = _dates(n_days)
        px = pd.DataFrame({"600000": [10.0 * 1.01 ** t for t in range(n_days)]}, index=idx)
        rank = pd.DataFrame({"600000": [1.0] * n_days}, index=idx)
        res = evaluate.simulate(rank, px, n_hold=1, cost=0.01,
                                buy_rank=1, sell_rank=5, sub_rank=1)
        self.assertEqual(res["trades"], 1)
        # 一年、一次建仓、单次 1% → 年化成本约 1%，不是 1% × 净值涨幅
        self.assertAlmostEqual(res["annual_cost"], 0.01, places=6)

    def test_exposure_reduces_positions(self):
        """7.8：降档靠"少买一只"实现，所以档位低时成交笔数应更少。"""
        rank, px = _rotating_setup()
        kwargs = dict(n_hold=4, buy_rank=2, sell_rank=4, sub_rank=6, rebalance=5)
        full = evaluate.simulate(rank, px, exposure=None, **kwargs)
        half = evaluate.simulate(
            rank, px, exposure=pd.Series(0.25, index=px.index), **kwargs
        )
        self.assertLess(half["trades"], full["trades"])

    def test_exposure_reduces_utilization_not_diversification(self):
        """7.8：25% 档是"1 只 × 1/6"，不是"2 只 × 1/3"。

        两个坑一起钉住：(1) 单笔金额写成 total / active 时，持仓数确实变少，
        但暴露仍是 100%——那是集中，不是防御；(2) 只数用 round 而不是向下取整，
        6 × 0.25 = 1.5 会被抬成 2 只（33%），与 7.8"比标称更低，方向上是安全的"
        正好相反。
        """
        rank, px = _rotating_setup()
        kwargs = dict(n_hold=6, buy_rank=2, sell_rank=4, sub_rank=6, rebalance=5)
        full = evaluate.simulate(rank, px, exposure=None, **kwargs)
        half = evaluate.simulate(
            rank, px, exposure=pd.Series(0.5, index=px.index), **kwargs)
        quarter = evaluate.simulate(
            rank, px, exposure=pd.Series(0.25, index=px.index), **kwargs)
        self.assertGreater(full["exposure_mean"], 0.90)
        self.assertAlmostEqual(half["exposure_mean"], 0.50, delta=0.08)
        self.assertAlmostEqual(quarter["exposure_mean"], 1.0 / 6.0, delta=0.06)

    def test_never_holds_the_same_stock_twice(self):
        """同一只票不能被买进两个仓位。

        这条曾经触发过 ValueError: -1 is not in list —— 原因是持仓集合存的是
        列位置，而比较时用的是代码字符串，两者永远不相等。
        """
        n_days, n_codes = 120, 5
        idx = _dates(n_days)
        cols = [f"{600000 + i:06d}" for i in range(n_codes)]
        px = pd.DataFrame(10.0, index=idx, columns=cols)
        # 所有票排名都是 1：若不判重，同一只票会被重复填进多个仓位
        rank = pd.DataFrame(1.0, index=idx, columns=cols)
        res = evaluate.simulate(rank, px, n_hold=4, rebalance=5)
        self.assertGreater(res["trades"], 0)
        self.assertTrue(np.isfinite(res["annual"]))

    def test_defaults_track_config(self):
        """默认参数必须来自 config，不能有第二份藏在函数体里的常数。"""
        rank, px = _rotating_setup()
        explicit = evaluate.simulate(rank, px, buy_rank=config.BUY_RANK,
                                     sell_rank=config.SELL_RANK, sub_rank=config.SUB_RANK)
        implicit = evaluate.simulate(rank, px)
        self.assertEqual(explicit["trades"], implicit["trades"])

    def test_limit_down_blocks_the_sell(self):
        """7.7.4：卖出信号当日跌停则卖单失效，仓位保留到能成交的那天。

        场景：第 5 天排名跌出缓冲区（该卖），但第 5/6/7 天连续跌停。正确行为是
        第 8 天才卖出——失效事件 1 次、被动多持有 3 个交易日。若代码在跌停日照样
        成交，就是把 7.7.4 明令禁止的"假设跌停仍能成交"写回了回测。
        """
        n_days = 12
        idx = _dates(n_days)
        px = pd.DataFrame({"600000": [10.0] * n_days}, index=idx)
        rank = pd.DataFrame({"600000": [1.0] * 5 + [99.0] * (n_days - 5)}, index=idx)
        ld = pd.DataFrame(False, index=idx, columns=px.columns)
        ld.iloc[5:8, 0] = True
        kwargs = dict(n_hold=1, buy_rank=1, sell_rank=2, sub_rank=3,
                      rebalance=1, cost=0.0)
        free = evaluate.simulate(rank, px, **kwargs)
        blocked = evaluate.simulate(rank, px, limit_down=ld, **kwargs)

        self.assertEqual(free["limit_blocked"], 0, "不给跌停表时不该有失效事件")
        self.assertEqual(blocked["limit_blocked"], 1)
        self.assertEqual(blocked["limit_extra_days"], 3)
        # 卖不掉＝钱被锁在票里：参照组第 5 天就出清，失效组要到第 8 天，
        # 所以失效组的仓位占用必须更高（顺延是"占用更多"，不是"占用更少"）。
        self.assertGreater(blocked["exposure_mean"], free["exposure_mean"])

    def test_limit_delay_sign_is_negative_when_price_keeps_falling(self):
        """顺延期损益的符号：跌停之后继续跌，delta 必须为负。

        eq0 = 建仓时总资产 = 1.0，单笔 1.0 在 10 元建仓。信号日 9 元（v0=0.9），
        成交日 8 元（v1=0.8）→ delta = (0.8-0.9)/1.0 = -0.1。符号写反会让报告
        把"顺延亏钱"读成"顺延赚钱"，方向恰好相反。
        """
        idx = _dates(12)
        px = pd.DataFrame({"600000": [10.0] * 5 + [9.0] * 3 + [8.0] * 4}, index=idx)
        rank = pd.DataFrame({"600000": [1.0] * 5 + [99.0] * 7}, index=idx)
        ld = pd.DataFrame(False, index=idx, columns=px.columns)
        ld.iloc[5:8, 0] = True
        res = evaluate.simulate(rank, px, n_hold=1, buy_rank=1, sell_rank=2,
                                sub_rank=3, rebalance=1, cost=0.0, limit_down=ld)
        self.assertAlmostEqual(res["limit_pnl_delta"], -0.1, places=9)

    def test_limit_ban_blocks_rebuy_after_two_limits(self):
        """7.7.4 第 4 条：连续 2 日跌停后才成交的标的，20 个交易日内禁止再买入。

        场景：唯一一只票在第 5/6 天跌停、第 7 天卖出，之后排名立刻回到第 1 名。
        没有禁买令时它会马上被买回；有禁买令时至少 20 个交易日内不许碰。
        """
        n_days = 60
        idx = _dates(n_days)
        px = pd.DataFrame({"600000": [10.0] * n_days}, index=idx)
        rank = pd.DataFrame({"600000": [1.0] * 5 + [99.0] * 5 + [1.0] * (n_days - 10)},
                            index=idx)
        ld = pd.DataFrame(False, index=idx, columns=px.columns)
        ld.iloc[5:7, 0] = True
        kwargs = dict(n_hold=1, buy_rank=1, sell_rank=2, sub_rank=3,
                      rebalance=1, cost=0.0)
        free = evaluate.simulate(rank, px, **kwargs)
        banned = evaluate.simulate(rank, px, limit_down=ld, **kwargs)
        self.assertEqual(free["limit_bans"], 0)
        self.assertEqual(banned["limit_bans"], 1)
        # 卖出日从第 5 天推到第 7 天，再被禁买到第 27 天：买回晚 17 天，
        # 所以禁买令生效时仓位占用必然低于参照组。笔数两边都是 2 笔（只计买入），
        # 单看笔数区分不出来——这正是"必须单独计量"的原因。
        self.assertEqual(free["trades"], 2)
        self.assertEqual(banned["trades"], 2)
        self.assertGreater(free["exposure_mean"], banned["exposure_mean"])

    def test_limit_up_skips_the_candidate(self):
        """7.7.2：候选当日涨停买不进，顺延到下一位候选。

        第 0 天排名第一的票涨停 → 这一笔买不到，买的是排名第二的票。若代码不判
        涨停，它会"按收盘价"买进一只当天已经封在涨停板的票——这是回测里最常见的
        一种自欺：涨停价当天根本没有卖盘。600000 的排名在第 5 天掉出去，两笔都能
        正常平仓，所以比的是"买的是谁"，不是"有没有买"。
        """
        idx = _dates(12)
        px = pd.DataFrame({"600000": [10.0] * 12, "600001": [10.0] * 12}, index=idx)
        rank = pd.DataFrame({"600000": [1.0] * 5 + [9.0] * 7,
                             "600001": [2.0] * 5 + [9.0] * 7}, index=idx)
        lu = pd.DataFrame(False, index=idx, columns=px.columns)
        lu.iloc[0, 0] = True   # 第 0 天只有 600000 涨停
        kwargs = dict(n_hold=1, buy_rank=1, sell_rank=3, sub_rank=3,
                      rebalance=5, cost=0.0, record_trades=True)
        free = evaluate.simulate(rank, px, **kwargs)
        blocked = evaluate.simulate(rank, px, limit_up=lu, **kwargs)

        self.assertEqual(free["limit_up_skipped"], 0)
        self.assertGreaterEqual(blocked["limit_up_skipped"], 1)
        self.assertEqual(len(free["trade_log"]), 1)
        self.assertEqual(len(blocked["trade_log"]), 1)
        self.assertEqual(free["trade_log"][0]["code"], "600000")
        self.assertEqual(blocked["trade_log"][0]["code"], "600001")

    def test_all_false_limit_tables_change_nothing(self):
        """空标记表必须逐位等于"不传标记"。

        这条看起来平庸，钉的却是最容易出事的地方：`limit_down` / `limit_up` 一旦
        传进来，回测就会走另一条分支（每日重试、顺延候选）。如果分支里有任何一处
        把"标记为 False"也当成事件处理，基准数字会在没人注意的时候漂移。

        **顺带纠正一个想当然的直觉：打开摩擦不保证回测变差。** 被挡下的那笔买不到，
        钱会去买下一位候选，而那位候选可能涨得更好——所以单次运行的差额里混着路径
        分叉，不能当成摩擦的因果效应（7.7.4 的 -0.18pp 就是这个性质）。能保证的
        只有"被挡的那只不会被买进"，那一条由上一个测试钉住。
        """
        rank, px = _rotating_setup()
        zero_d = pd.DataFrame(False, index=px.index, columns=px.columns)
        kwargs = dict(n_hold=4, buy_rank=2, sell_rank=4, sub_rank=6, rebalance=5)
        base = evaluate.simulate(rank, px, **kwargs)
        both = evaluate.simulate(rank, px, limit_down=zero_d, limit_up=zero_d, **kwargs)
        self.assertEqual(base["trades"], both["trades"])
        self.assertEqual(base["equity"].iloc[-1], both["equity"].iloc[-1])
        self.assertEqual(both["limit_blocked"], 0)
        self.assertEqual(both["limit_up_skipped"], 0)

    def test_drawdown_under_first_tier_changes_nothing(self):
        """8.5：回撤没到 15% 时，打开 dd_control 必须逐位等于不打开。

        这条钉的是"熔断只在到达阈值时才动手"。如果档位判断写成了"没到第一档
        就当第一档"（一个很自然的 elif 落空写法），10% 的回撤也会被砍到 3 只，
        而 8.5.1 花了整节论证的正是"不要把正常波动当熔断信号"。
        """
        rank, px = _crash_setup(drop=0.10)
        kwargs = dict(n_hold=6, buy_rank=3, sell_rank=6, sub_rank=8,
                      rebalance=20, cost=0.0)
        base = evaluate.simulate(rank, px, **kwargs)
        ctrl = evaluate.simulate(rank, px, dd_control=True, **kwargs)

        self.assertGreater(base["max_dd"], -0.15, "场景本身的回撤就得浅于首档")
        self.assertEqual(ctrl["dd_entries"], [0, 0, 0, 0])
        self.assertEqual(ctrl["trades"], base["trades"])
        self.assertEqual(ctrl["equity"].iloc[-1], base["equity"].iloc[-1])
        # 关掉时两个计数恒为零：基准数字在改动前后逐位可比，靠的就是这一条。
        self.assertEqual(base["dd_entries"], [0, 0, 0, 0])
        self.assertEqual(base["dd_worst"], 0.0)

    def test_drawdown_tier_cuts_positions_and_stops_buying(self):
        """8.5：跌掉 40% 时档位必须走到"停止新开仓"，且实测回撤必须因此变浅。

        最后那一条是这块机制存在的理由：熔断如果只降仓、不改善回撤，它就是纯
        成本。这里基准跌 -40.00%，熔断组 -25.87%——差距全部来自"砍到 1 只 +
        不再买回"，而不是来自选股。
        """
        rank, px = _crash_setup(drop=0.40)
        kwargs = dict(n_hold=6, buy_rank=3, sell_rank=6, sub_rank=8,
                      rebalance=20, cost=0.0)
        base = evaluate.simulate(rank, px, **kwargs)
        ctrl = evaluate.simulate(rank, px, dd_control=True, **kwargs)

        self.assertAlmostEqual(base["max_dd"], -0.40, delta=0.01)
        self.assertGreaterEqual(ctrl["dd_worst"], 0.25, "40% 的下跌没走到 25% 档")
        self.assertGreaterEqual(ctrl["dd_rebal"][2], 1)
        self.assertGreaterEqual(ctrl["dd_entries"][2], 1)
        # 降档只减仓、不再买回：利用率必然低于参照组。
        self.assertLess(ctrl["exposure_mean"], base["exposure_mean"])
        self.assertLess(ctrl["exposure_mean"], 0.70)
        # 熔断存在的意义：实测回撤必须比不熔断更浅（max_dd 为负，越大越好）。
        self.assertGreater(ctrl["max_dd"], base["max_dd"])

    def test_deeper_drawdown_never_holds_more(self):
        """档位单调：回撤更深的一侧，利用率不能更高。

        8.5 的表里 25% 与 30% 两行没写只数，按"每行各自设一个数"去实现时，
        最深那两档很容易落回满仓——那时回撤越深、仓位越大，方向恰好反了。
        """
        kwargs = dict(n_hold=6, buy_rank=3, sell_rank=6, sub_rank=8,
                      rebalance=20, cost=0.0, dd_control=True)
        mild = evaluate.simulate(*_crash_setup(drop=0.18), **kwargs)
        deep = evaluate.simulate(*_crash_setup(drop=0.40), **kwargs)

        self.assertGreater(mild["dd_rebal"][0], 0, "18% 没进首档，场景无效")
        self.assertGreater(deep["dd_rebal"][2], 0, "40% 没进 25% 档，场景无效")
        self.assertGreater(mild["exposure_mean"], deep["exposure_mean"])

    def test_shadow_equity_judge_escapes_the_absorbing_state(self):
        """8.5：用自有净值判回撤时熔断是吸收态，换影子净值才解得开。

        自有净值那一支降到 1 只、禁止新开仓之后，九成资金变成现金，净值涨不回
        峰值——回撤判据永远停在阈值上，于是永不恢复。这不是 bug，是 8.5.2
        "恢复必须人工确认、不许程序自动完成"的真正原因：用被降档后的净值去守
        被降档后的净值，一次触发就是终局。

        影子净值（同一策略不设熔断的那条曲线）是可机械执行的下界近似。行情完全
        收复时，它走得回峰值，降档才解得开。
        """
        rank, px = _crash_setup(drop=0.40, rebound=1.0)
        kwargs = dict(n_hold=6, buy_rank=3, sell_rank=6, sub_rank=8,
                      rebalance=20, cost=0.0)
        base = evaluate.simulate(rank, px, **kwargs)
        own = evaluate.simulate(rank, px, dd_control=True, **kwargs)
        shadow = evaluate.simulate(rank, px, dd_control=True,
                                   dd_equity=base["equity"], **kwargs)
        # 判据换成"永远没有回撤"的直线：熔断一次都不该触发，等于没装。
        flat = evaluate.simulate(rank, px, dd_control=True,
                                 dd_equity=pd.Series(1.0, index=px.index), **kwargs)

        self.assertEqual(flat["dd_entries"], [0, 0, 0, 0])
        self.assertEqual(flat["equity"].iloc[-1], base["equity"].iloc[-1])
        # 两支都在 40% 的下跌里进档，但只有影子那一支在收复后重新买入。
        self.assertGreaterEqual(own["dd_rebal"][0], 1)
        self.assertGreaterEqual(shadow["dd_rebal"][0], 1)
        self.assertGreater(shadow["exposure_mean"], own["exposure_mean"])


# ====================================================================== 成本敏感性
class TestBreakeven(unittest.TestCase):
    def test_linear_interpolation(self):
        """盈亏平衡成本用相邻点插值。10% → 2% → -6%，零点在 0.20% 与 0.30% 之间。"""
        curve = pd.DataFrame({
            "cost": [0.001, 0.002, 0.003],
            "annual": [0.10, 0.02, -0.06],
        })
        self.assertAlmostEqual(evaluate.breakeven_cost(curve), 0.00225, places=9)

    def test_all_profitable_returns_inf(self):
        """整条网格都盈利时返回 inf，报告写成"> 0.60%"而不是 0.60%。"""
        curve = pd.DataFrame({"cost": [0.001, 0.002], "annual": [0.30, 0.05]})
        self.assertEqual(evaluate.breakeven_cost(curve), float("inf"))


# ====================================================================== 分段
class TestSegments(unittest.TestCase):
    """16.1 要求 11 个区间全报。少报一行，读者只会以为数据缺失。"""

    def test_short_segments_still_get_a_row(self):
        idx = pd.bdate_range("2010-01-01", "2025-12-31")
        cols = list("ABCD")
        px = pd.DataFrame(100.0, index=idx, columns=cols)
        rank = pd.DataFrame(
            np.tile([1.0, 2.0, 3.0, 4.0], (len(idx), 1)), index=idx, columns=cols)

        res = evaluate.segment_results(rank, px)

        self.assertEqual(len(res), len(config.SEGMENTS))
        self.assertEqual(len(res), 11)
        short = res[res["年化"].isna()]
        # 熔断（2016.01）与微盘股踩踏（2024.01）各一个月，不足 30 个交易日
        self.assertEqual(len(short), 2)
        self.assertIn("2016-01-01", " ".join(short["区间"]))
        self.assertTrue((short["交易日"] < 30).all())
        self.assertGreater(int(short["交易日"].sum()), 0)
        self.assertTrue((short["备注"] != "").all())
        # 可评估的 9 段必须有数字
        self.assertTrue(res.loc[res["年化"].notna(), "备注"].eq("").all())

    def test_narrow_pool_voids_the_segment(self):
        """16.1：宽度骤降是数据缺失，不是因子失效——必须在报告里标出来，
        否则"2015 年因子失效"与"2015 年数据没抓全"会长得一模一样。"""
        idx = pd.bdate_range("2019-01-01", "2020-12-31")   # 落在"成长风格牛市"段内
        cols = [f"S{i}" for i in range(20)]
        px = pd.DataFrame(100.0, index=idx, columns=cols)
        rank = pd.DataFrame(
            np.tile(np.arange(1.0, 21.0), (len(idx), 1)), index=idx, columns=cols)
        eligible = pd.DataFrame(True, index=idx, columns=cols)

        res = evaluate.segment_results(rank, px, eligible=eligible)
        hit = res[res["区间"].str.startswith("2019-01-01")].iloc[0]

        self.assertEqual(int(hit["日均可交易"]), 20)
        self.assertFalse(bool(hit["宽度达标"]))
        self.assertEqual(hit["备注"], "")                   # 说明写在表下，不逐行重复
        # 样本之外的区间没有宽度可言，必须是"未知"而不是"不足"
        self.assertTrue(pd.isna(res.iloc[0]["宽度达标"]))

    def test_annual_from_close_matches_total(self):
        """250 个交易日涨 10% 就是年化 10%。这条钉住年化的分母，不然分段表里的
        基准年化会整体偏大或偏小，而"超额"一列全靠它。"""
        s = pd.Series(np.linspace(100.0, 110.0, 251))
        self.assertAlmostEqual(evaluate.annual_from_close(s, n_days=250), 0.10, places=6)

    def test_excess_equals_strategy_minus_benchmark(self):
        idx = pd.bdate_range("2019-01-01", "2020-12-31")
        cols = list("ABCD")
        px = pd.DataFrame(100.0, index=idx, columns=cols)   # 策略持仓不动，年化 0
        rank = pd.DataFrame(
            np.tile([1.0, 2.0, 3.0, 4.0], (len(idx), 1)), index=idx, columns=cols)
        bench = pd.Series(np.linspace(100.0, 80.0, len(idx)), index=idx)

        res = evaluate.segment_results(rank, px, benchmark=bench)
        hit = res[res["区间"].str.startswith("2019-01-01")].iloc[0]

        self.assertAlmostEqual(hit["超额"], hit["年化"] - hit["基准年化"], places=12)
        self.assertLess(hit["基准年化"], 0)                 # 基准从 100 跌到 80
        self.assertGreater(hit["超额"], 0)                  # 策略持平，基准下跌 → 超额为正


# ====================================================================== 择时
class TestTiming(unittest.TestCase):
    def test_no_lookahead_on_ma_cross(self):
        """跌破均线当天仍按前一日信号执行（满仓），次日才降档。

        不 shift 就是用当天收盘价决定当天买卖，这在实盘上做不到。
        """
        n_days = 200
        idx = _dates(n_days)
        up = 1.0 + 0.01 * np.arange(100)
        down = up[-1] * 0.998 ** np.arange(1, 101)
        bench = pd.Series(np.concatenate([up, down]), index=idx)

        exp = evaluate.timing_exposure(bench, ma_len=20)
        ma = bench.rolling(20, min_periods=10).mean()
        below = (bench < ma).to_numpy()
        first = int(np.argmax(below[20:])) + 20  # 首次跌破均线的那一天

        self.assertTrue(below[first])
        self.assertEqual(float(exp.iloc[first]), config.TIMING_TIERS[0],
                         "跌破当日不应降档——信号必须滞后一天")
        self.assertEqual(float(exp.iloc[first + 1]), config.TIMING_TIERS[1])

    def test_extreme_drop_tier(self):
        """跌破均线且 20 日跌幅超过 12% 时进极端档。"""
        n_days = 120
        idx = _dates(n_days)
        bench = pd.Series(np.concatenate([
            1.0 + 0.01 * np.arange(80),
            (1.0 + 0.01 * 79) * 0.95 ** np.arange(1, 41),
        ]), index=idx)
        exp = evaluate.timing_exposure(bench, ma_len=20)
        self.assertEqual(float(exp.iloc[-1]), config.TIMING_TIERS[2])


# ====================================================================== 排名与中性化
class TestRanks(unittest.TestCase):
    def test_rank_matrix_one_is_best(self):
        idx = _dates(1)
        score = pd.DataFrame({"A": [0.9], "B": [0.1], "C": [0.5]}, index=idx)
        eligible = pd.DataFrame(True, index=idx, columns=score.columns)
        rank = evaluate.rank_matrix(score, eligible)
        self.assertEqual(rank.loc[idx[0], "A"], 1.0)
        self.assertEqual(rank.loc[idx[0], "C"], 2.0)
        self.assertEqual(rank.loc[idx[0], "B"], 3.0)

    def test_rank_matrix_excludes_ineligible(self):
        idx = _dates(1)
        score = pd.DataFrame({"A": [0.9], "B": [0.1]}, index=idx)
        eligible = pd.DataFrame({"A": [False], "B": [True]}, index=idx)
        rank = evaluate.rank_matrix(score, eligible)
        self.assertTrue(np.isnan(rank.loc[idx[0], "A"]))
        self.assertEqual(rank.loc[idx[0], "B"], 1.0)

    def test_neutralize_single_industry_is_identity(self):
        """只有一个行业时，减去行业均值不改变组内顺序，结果应与普通排名一致。"""
        idx = _dates(1)
        cols = list("ABCDEF")
        rank = pd.DataFrame([[0.1, 0.3, 0.5, 0.7, 0.9, 0.2]], index=idx, columns=cols)
        industry = pd.Series("制造业", index=cols)

        plain = factors.cross_section_rank(rank)
        neutral = factors.neutralize(rank, industry)
        for c in cols:
            self.assertAlmostEqual(float(neutral.loc[idx[0], c]),
                                   float(plain.loc[idx[0], c]), places=12)

    def test_shuffle_preserves_row_distribution(self):
        """因子打乱对照必须保持每日截面分布不变，只打乱对应关系。"""
        idx = _dates(5)
        cols = [f"{600000 + i:06d}" for i in range(20)]
        rng = np.random.default_rng(3)
        score = pd.DataFrame(rng.normal(size=(5, 20)), index=idx, columns=cols)
        score.iloc[0, :3] = np.nan
        out = evaluate.shuffle_scores(score, seed=7)
        for i in range(5):
            a = np.sort(score.iloc[i].dropna().to_numpy())
            b = np.sort(out.iloc[i].dropna().to_numpy())
            np.testing.assert_allclose(a, b)


# ====================================================================== 股票池
class TestEligibility(unittest.TestCase):
    def test_star_board_is_excluded(self):
        """7.2：股票池只含沪深主板 + 创业板，科创板 688 不进结果。"""
        n_days = 300
        idx = _dates(n_days)
        codes = pd.Index(["600000", "300001", "688001"])
        close = pd.DataFrame(10.0, index=idx, columns=codes)
        amount = pd.DataFrame(1e9, index=idx, columns=codes)  # 元
        universe = pd.DataFrame({
            "code": list(codes),
            "list_date": pd.Timestamp("2019-01-01"),
            "delist_date": pd.NaT,
        })
        eligible = build_eligible(idx, codes, close, close, close.shift(1), amount, universe)
        self.assertNotIn("688001", eligible.columns)
        self.assertIn("600000", eligible.columns)
        self.assertIn("300001", eligible.columns)

    def test_amount_threshold_is_in_wan_yuan(self):
        """成交额阈值 5,000 万元的单位是"万元"，不是"元"。

        单位搞错 10,000 倍时，几乎全市场都会被剔除，而报告只会显示"股票池为空"，
        不会显示"单位错了"。
        """
        n_days = 300
        idx = _dates(n_days)
        codes = pd.Index(["600000", "600002"])
        close = pd.DataFrame(10.0, index=idx, columns=codes)
        # 前者 6,000 万元（达标），后者 4,000 万元（不达标）
        amount = pd.DataFrame({"600000": 6e7, "600002": 4e7}, index=idx)
        universe = pd.DataFrame({
            "code": list(codes),
            "list_date": pd.Timestamp("2019-01-01"),
            "delist_date": pd.NaT,
        })
        eligible = build_eligible(idx, codes, close, close, close.shift(1), amount, universe)
        self.assertTrue(eligible["600000"].iloc[-1])
        self.assertFalse(eligible["600002"].iloc[-1])


# ====================================================================== 报告口径
class TestReporting(unittest.TestCase):
    """16.2 / 16.8 / 16.9 的指标口径。

    这几项的特点都是"算错了也照常出数字"：集中度写反了仍是 57%，
    逐年收益跨年偷了一天仍是 12%。所以必须用能反推出真值的小样本钉住。
    """

    def _log(self) -> list[dict]:
        return [
            {"code": "A", "entry": 0, "exit": 5, "days": 5, "ret": 0.20,
             "contrib": 0.10, "why": "跌出缓冲区"},
            {"code": "B", "entry": 0, "exit": 9, "days": 9, "ret": -0.10,
             "contrib": -0.05, "why": "超时未回买入区"},
            {"code": "C", "entry": 2, "exit": 7, "days": 5, "ret": 0.04,
             "contrib": 0.02, "why": "跌出缓冲区"},
            {"code": "D", "entry": 3, "exit": 30, "days": 27, "ret": -0.02,
             "contrib": -0.01, "why": "择时降档"},
        ]

    def test_trade_stats_basics(self):
        t = evaluate.trade_stats(self._log(), total_return=0.06, years=1.0)
        self.assertEqual(t["笔数"], 4)
        self.assertAlmostEqual(t["胜率"], 0.5, places=12)
        self.assertAlmostEqual(t["盈亏比"], 0.20 / 0.10, places=12)
        self.assertAlmostEqual(t["平均持仓天数"], (5 + 9 + 5 + 27) / 4, places=12)
        # 单笔收益排序后是 -10%、-2%、+4%、+20%，中位数取中间两个的均值
        self.assertAlmostEqual(t["中位单笔收益"], (-0.02 + 0.04) / 2, places=12)

    def test_trade_stats_concentration_uses_top_five_percent(self):
        """4 笔时 5% 向上取整是 1 笔：占比 = 最好那一笔 ÷ 正贡献之和。"""
        t = evaluate.trade_stats(self._log(), total_return=0.06, years=1.0)
        self.assertAlmostEqual(t["前5%贡献占比"], 0.10 / (0.10 + 0.02), places=12)
        self.assertAlmostEqual(t["最好一笔贡献"], 0.10, places=12)
        self.assertAlmostEqual(t["最差一笔贡献"], -0.05, places=12)

    def test_trade_stats_drop_best_five_is_arithmetic(self):
        """剔除最好 5 笔 = 总收益 − 前五笔贡献之和，再年化。口径写死在这里。"""
        log = [dict(code=str(i), entry=0, exit=1, days=1, ret=0.1,
                    contrib=0.01 * (i + 1), why="跌出缓冲区") for i in range(8)]
        t = evaluate.trade_stats(log, total_return=0.50, years=2.0)
        adj = 0.50 - sum(0.01 * (i + 1) for i in range(3, 8))
        self.assertAlmostEqual(t["剔除最好5笔后年化"], (1 + adj) ** 0.5 - 1, places=12)

    def test_trade_stats_counts_exit_reasons(self):
        t = evaluate.trade_stats(self._log(), total_return=0.06, years=1.0)
        self.assertEqual(t["离场原因"], {"跌出缓冲区": 2, "超时未回买入区": 1, "择时降档": 1})

    def test_yearly_results_does_not_steal_across_years(self):
        """逐年收益取年内首末净值。跨年那一天不计入任何一年，
        所以三段连乘严格小于全样本——宁可少算，不可把年末到年初的涨幅算两次。"""
        idx = pd.DatetimeIndex(["2020-01-02", "2020-12-31",
                                "2021-01-04", "2021-12-31",
                                "2022-01-04", "2022-12-30"])
        eq = pd.Series([1.0, 1.2, 1.5, 1.5, 1.5, 3.0], index=idx)
        y = evaluate.yearly_results(eq)
        self.assertEqual(list(y["年份"]), [2020, 2021, 2022])
        self.assertAlmostEqual(float(y.iloc[0]["策略收益"]), 0.20, places=12)
        self.assertAlmostEqual(float(y.iloc[1]["策略收益"]), 0.00, places=12)
        self.assertAlmostEqual(float(y.iloc[2]["策略收益"]), 1.00, places=12)
        self.assertLess(float(np.prod(1 + y["策略收益"])), 3.0)

    def test_yearly_results_attributes_trades_by_exit_day(self):
        idx = pd.DatetimeIndex(["2020-03-02", "2020-06-01", "2021-01-04", "2021-09-01"])
        eq = pd.Series([1.0, 1.1, 1.2, 1.3], index=idx)
        log = [{"code": "A", "entry": 0, "exit": 1, "days": 1, "ret": 0.1,
                "contrib": 0.01, "why": "跌出缓冲区"},
               {"code": "B", "entry": 1, "exit": 3, "days": 2, "ret": 0.1,
                "contrib": 0.01, "why": "跌出缓冲区"}]
        y = evaluate.yearly_results(eq, log=log)
        self.assertEqual(int(y.iloc[0]["笔数"]), 1)
        self.assertEqual(int(y.iloc[1]["笔数"]), 1)

    def test_excess_stats_beta_of_benchmark_with_itself_is_one(self):
        """策略净值 == 基准净值：贝塔 1、阿尔法 0、超额 0、超额回撤 0。

        这一条钉的是"不能把等权基准偷偷顶到中证1000 那一行"——
        真拿同一个序列来算，这两个数字必须是这两个数字。
        """
        idx = pd.bdate_range("2020-01-01", periods=300)
        rng = np.random.default_rng(5)
        bench = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, 300)), index=idx)
        x = evaluate.excess_stats(bench, bench)
        self.assertAlmostEqual(x["贝塔"], 1.0, places=9)
        self.assertAlmostEqual(x["阿尔法"], 0.0, places=9)
        self.assertAlmostEqual(x["超额年化"], 0.0, places=9)
        self.assertAlmostEqual(x["超额最大回撤"], 0.0, places=9)

    def test_excess_stats_without_benchmark_keeps_absolute_only(self):
        idx = pd.bdate_range("2020-01-01", periods=300)
        eq = pd.Series(np.linspace(1.0, 2.0, 300), index=idx)
        x = evaluate.excess_stats(eq, None)
        self.assertTrue(np.isfinite(x["累计收益"]))
        self.assertTrue(np.isnan(x["信息比率"]))   # 没有基准就必须是 NaN，不能填 0

    def test_industry_tilt_shares_sum_to_one(self):
        idx = _dates(2)
        cols = ["600000", "600001", "300001", "300002"]
        eligible = pd.DataFrame(True, index=idx, columns=cols)
        industry = pd.Series(["银行", "银行", "制造业", "制造业"], index=cols)
        log = [{"code": "600000", "entry": 0, "exit": 1, "days": 1, "ret": 0.1,
                "contrib": 0.01, "why": "跌出缓冲区"},
               {"code": "300001", "entry": 0, "exit": 1, "days": 1, "ret": 0.1,
                "contrib": 0.01, "why": "跌出缓冲区"}]
        t = evaluate.industry_tilt(log, eligible, industry)
        self.assertAlmostEqual(float(t["买入占比"].sum()), 1.0, places=12)
        self.assertAlmostEqual(float(t["偏离"].sum()), 0.0, places=12)
        bank = t[t["行业"] == "银行"].iloc[0]
        self.assertAlmostEqual(float(bank["池内占比"]), 0.5, places=12)
        self.assertAlmostEqual(float(bank["偏离"]), 0.0, places=12)


class TestFailureSection(unittest.TestCase):
    """16.9 第 9 项是必填项：基准不可用时也不能整节消失。

    这条曾经真的消失过：分段表里"超额"整列空白（基准年度覆盖不足），
    而那一节在拿不到超额时直接 return ""——报告里于是少了"策略在哪些区间失效"，
    读者只会以为没有失效区间。必填项退化成可选，比数字难看危险得多。
    """

    @staticmethod
    def _seg(with_excess: bool) -> pd.DataFrame:
        """两段：A 跑赢，B 年化为负。有基准时 B 同时跑输；无基准时整列不存在。"""
        d = {
            "区间": ["A", "B"], "市场状态": ["牛市", "熊市"],
            "年化": [0.30, -0.12],
            "基准年化": [0.10, 0.05] if with_excess else [np.nan, np.nan],
            "最大回撤": [-0.05, -0.40], "笔数": [30, 8],
        }
        if with_excess:
            d["超额"] = [0.20, -0.17]
        return pd.DataFrame(d)

    def test_present_without_benchmark_and_uses_absolute_loss(self):
        b = {"segments": self._seg(False), "meta": {"基准说明": "中证1000 年度覆盖不足"}}
        txt = report.failure_section(b)
        self.assertIn("策略失效的证据", txt)
        self.assertIn("绝对口径", txt)
        self.assertIn("B", txt)              # 年化为负的区间要被列出来
        self.assertNotIn("超额", txt.split("绝对口径")[0])  # 不能假装有超额

    def test_present_with_benchmark_and_counts_beta_hedgeable(self):
        txt = report.failure_section({"segments": self._seg(True), "meta": {}})
        self.assertIn("跑输基准", txt)

    def test_present_even_when_nothing_is_evaluable(self):
        seg = pd.DataFrame({"区间": ["A"], "市场状态": ["?"], "年化": [np.nan]}
                           ).assign(超额=np.nan, 基准年化=np.nan, 最大回撤=np.nan, 笔数=0)
        txt = report.failure_section({"segments": seg, "meta": {}})
        self.assertIn("策略失效的证据", txt)   # 标题必须在
        self.assertTrue(txt.strip())


class TestCacheIO(unittest.TestCase):
    """缓存写入必须原子：写到一半失败，不能把上一份好缓存变成半截文件。

    这一条是被真实场景逼出来的：全量取数要跑一夜，--assemble 写 prices.parquet
    要几十秒。这期间断电、关窗口或 Ctrl-C 留下的截断文件照样"存在"，而
    read_table 优先读 parquet，于是之后每一次回测都栽在一个坏文件上，报错
    还指向 parquet 解析——看起来像数据源或代码的问题，实际是写入方式的问题。
    """

    def test_failed_write_keeps_previous_file(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "prices.parquet"
            target.write_bytes(b"GOOD")

            def boom(tmp):
                tmp.write_bytes(b"HALF")      # 先写坏一半
                raise OSError("磁盘满")

            with self.assertRaises(OSError):
                data.atomic_write(target, boom)
            # 旧缓存完好；半成品被清掉，不留 .tmp 让后续 glob 踩到
            self.assertEqual(target.read_bytes(), b"GOOD")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["prices.parquet"])

    def test_write_table_roundtrip_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(config, "CACHE_DIR", Path(td)):
                df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
                p = data.write_table("probe", df)
                self.assertEqual(p.name, "probe.parquet")
                self.assertEqual(len(data.read_table("probe")), 2)
                # 目录里只该有成品文件，不该残留临时文件
                self.assertEqual([x.name for x in Path(td).iterdir()], ["probe.parquet"])


class TestHighCaliber(unittest.TestCase):
    """缓存里 open/high 未复权、close/low 后复权：high 必须先折一遍再参与计算。

    第 5 轮做行情侧因子时踩到的：87.6% 的行 high < low，振幅与日内位置算出来
    全是垃圾，而且不报错——POS20 的覆盖率一度只有 6%，没有一行警告。
    这道闸门不许退化成"我记得取数侧已经修过"：它靠比值判据自动失效，但不许被删掉。
    """

    def _frame(self):
        idx = pd.bdate_range("2024-01-02", periods=4)
        cols = ["600000"]
        close_raw = pd.DataFrame([[10.0], [10.2], [9.8], [10.5]], index=idx, columns=cols)
        close = close_raw * 2.6            # 后复权，调整因子 2.6
        low = close * 0.98
        high = close_raw * 1.02            # 未复权口径：比 low 小一个量级
        return high, low, close, close_raw

    def test_raw_caliber_is_rescaled(self):
        high, low, close, close_raw = self._frame()
        # 先确认样本确实坏着，否则这条测试会在"数据本来就对"的情况下空转通过
        self.assertLess(float((high / low).median().iloc[0]), 1.0)
        fixed, med = data.fix_high_caliber(high, low, close, close_raw)
        self.assertLess(med, 1.0)
        # 折完必须恢复"高 ≥ 低"的次序，而不是随便乘一个数
        self.assertGreaterEqual(float((fixed / low).median().iloc[0]), 1.0)
        pd.testing.assert_frame_equal(fixed, high * 2.6, check_exact=False, rtol=1e-12)

    def test_consistent_caliber_is_untouched(self):
        high, low, close, close_raw = self._frame()
        high = high * 2.6                  # 取数侧已修好：本来就是后复权
        fixed, med = data.fix_high_caliber(high, low, close, close_raw)
        self.assertGreaterEqual(med, 1.0)
        pd.testing.assert_frame_equal(fixed, high)

    def test_missing_high_passes_through(self):
        high, low, close, close_raw = self._frame()
        fixed, med = data.fix_high_caliber(None, low, close, close_raw)
        self.assertIsNone(fixed)
        self.assertTrue(np.isnan(med))


class TestBenchmarkWindow(unittest.TestCase):
    """门 3 的补充判定：基准整年缺失时，只在"有数据的连续年份块"上比一次。

    规则不显眼但方向性很强：被剔除的年份恰好是策略亏损的年份（对策略有利），
    所以"在这个窗口上输"是硬结论，"赢"不能算通过。反过来写就等于在一个对自己
    有利的口径上判通过——正是 16.5 明确禁止的自欺。
    """

    def _gate3(self, window: dict | None):
        fmetrics = pd.DataFrame({"因子": ["MOM"], "IC 达标": [True], "RankIC 达标": [True]})
        sim = {"annual": 0.05, "trades": 600, "annual_trades": 40.0, "annual_cost": 0.03}
        out = run_phase0.judge(
            synthetic=False, quant_ann=pd.Series([0.1, 0.2, 0.1]),
            mono=0.9, ls=0.15, fmetrics=fmetrics, sim=sim,
            bench_ann=None, ew_ann=0.06, shuffle_p95=0.0,
            breakeven=0.006, stab=pd.DataFrame(),
            mean_eligible=2000.0, bench_window=window)
        return next(g for g in out["gates"] if g["编号"] == 3)

    def test_window_skips_the_source_hole(self):
        dates = pd.bdate_range("2010-01-04", "2025-12-31")
        # 2011 只留一根 bar，复刻旧通道源端的空洞（6.1.1 第 3 条）
        keep = dates[(dates.year != 2011) | (dates == pd.Timestamp("2011-08-31"))]
        idx = pd.DataFrame({"date": keep, "code": "000852",
                            "close": np.linspace(1.0, 2.0, len(keep))})
        ds = type("DS", (), {"dates": dates})()
        equity = pd.Series(np.linspace(1.0, 1.5, len(dates)), index=dates)
        with mock.patch.object(run_phase0.data, "read_table", return_value=idx):
            out = run_phase0.benchmark_window(ds, equity)
        self.assertIsNotNone(out)
        self.assertTrue(out["窗口"].startswith("2012-01-01"), out["窗口"])
        self.assertIn(2011, out["剔除年份"])
        self.assertIn(2010, out["剔除年份"])

    def test_loss_on_favourable_window_is_conclusive(self):
        g = self._gate3({"窗口": "2012-01-01 ~ 2025-12-31", "年数": 14,
                        "剔除年份": [2010, 2011], "策略年化": 0.06, "基准年化": 0.09})
        self.assertIs(g["结论"], False, g["实测"])
        self.assertIn("对策略有利", g["实测"])

    def test_win_on_favourable_window_stays_undecidable(self):
        g = self._gate3({"窗口": "2012-01-01 ~ 2025-12-31", "年数": 14,
                        "剔除年份": [2010, 2011], "策略年化": 0.12, "基准年化": 0.09})
        self.assertIsNone(g["结论"], g["实测"])

    def test_no_window_stays_plain_undecidable(self):
        g = self._gate3(None)
        self.assertIsNone(g["结论"])
        self.assertIn("缺基准数据", g["实测"])


class TestDualBenchmark(unittest.TestCase):
    """门 3 的判定基准是中证500，中证1000 只作参考并排印。

    钉住三件事：判定只由判定基准决定（参考基准赢了/输了都不改结论）、
    参考基准必须出现在同一格里、判定基准自己缺年时仍能退回旧口径。
    """

    @staticmethod
    def _judge(bench_ann, ref=None):
        fmetrics = pd.DataFrame({"因子": ["MOM"], "IC 达标": [True], "RankIC 达标": [True]})
        sim = {"annual": 0.14, "trades": 700, "annual_trades": 45.0, "annual_cost": 0.022}
        return run_phase0.judge(
            synthetic=False, quant_ann=pd.Series([0.1, 0.2, 0.1]),
            mono=0.95, ls=0.20, fmetrics=fmetrics, sim=sim,
            bench_ann=bench_ann, ew_ann=0.06, shuffle_p95=0.0,
            breakeven=0.006, stab=pd.DataFrame(),
            mean_eligible=2000.0, bench_window=None, bench_ref=ref)

    def test_decides_against_primary_only(self):
        ref = {"代码": "000852", "窗口": "2012-01-01 ~ 2025-12-31", "年数": 14,
               "剔除年份": [2010, 2011], "策略年化": 0.03, "基准年化": 0.09}
        g = next(x for x in self._judge(0.032, ref)["gates"] if x["编号"] == 3)
        # 参考基准上跑输（3% < 9%），但判定基准上跑赢——结论必须是"通过"
        self.assertIs(g["结论"], True, g["实测"])
        self.assertIn("中证500", g["验收门"])
        self.assertIn("不参与本条判定", g["实测"])
        self.assertIn("剔除 2010、2011", g["实测"])

    def test_reference_loss_does_not_turn_gate_red(self):
        ref = {"代码": "000852", "窗口": "2012-01-01 ~ 2025-12-31", "年数": 14,
               "剔除年份": [2010, 2011], "策略年化": 0.01, "基准年化": 0.20}
        g = next(x for x in self._judge(0.032, ref)["gates"] if x["编号"] == 3)
        self.assertIs(g["结论"], True, g["实测"])

    def test_reference_without_dropped_years_has_no_empty_clause(self):
        ref = {"代码": "000852", "窗口": "2010-01-01 ~ 2025-12-31", "年数": 16,
               "剔除年份": [], "策略年化": 0.14, "基准年化": 0.03}
        g = next(x for x in self._judge(0.032, ref)["gates"] if x["编号"] == 3)
        self.assertNotIn("剔除 ）", g["实测"])
        self.assertNotIn("剔除 ，", g["实测"])

    def test_primary_hole_is_not_silently_tolerated(self):
        """判定基准自己缺年时不许硬算：返回 None 并写明是覆盖不足。"""
        dates = pd.bdate_range("2010-01-04", "2025-12-31")
        keep = dates[(dates.year != 2011) | (dates == pd.Timestamp("2011-08-31"))]
        idx = pd.DataFrame({"date": keep, "code": "000905",
                            "close": np.linspace(1.0, 2.0, len(keep))})
        ds = type("DS", (), {"dates": dates})()
        with mock.patch.object(run_phase0.data, "read_table", return_value=idx):
            series, note = run_phase0.load_benchmark(ds)
        self.assertIsNone(series)
        self.assertIn("覆盖不足", note)
        self.assertIn("无法判定", note)

    def test_primary_wins_uses_full_sample_series(self):
        """两只基准同时入库时，load_benchmark 只取判定基准那一只，且逐日对齐。"""
        dates = pd.bdate_range("2010-01-04", "2025-12-31")
        idx = pd.concat([
            pd.DataFrame({"date": dates, "code": "000905",
                          "close": np.linspace(1.0, 2.0, len(dates))}),
            # 参考那只故意缺 2011 整年，用来确认它不会污染判定序列
            pd.DataFrame({"date": dates[dates.year != 2011], "code": "000852",
                          "close": np.linspace(3.0, 4.0, int((dates.year != 2011).sum()))}),
        ], ignore_index=True)
        ds = type("DS", (), {"dates": dates})()
        with mock.patch.object(run_phase0.data, "read_table", return_value=idx):
            series, note = run_phase0.load_benchmark(ds)
        self.assertIsNotNone(series)
        self.assertEqual(len(series), len(dates))            # 逐日对齐，不留空
        self.assertFalse(series.isna().any())
        self.assertIn("中证500", note)
        self.assertAlmostEqual(float(series.iloc[0]), 1.0, places=9)   # 取的是 000905 的值


class TestVerdictCoercion(unittest.TestCase):
    """九条门全绿时，汇总结论必须是"通过"，不能落到"待补数据"。

    门 3/4/8 的比较两边来自 np.float64，结果是 np.bool_；汇总结论用的是
    `v is True` / `v is False`（为了把 None 单独认出来），而 np.True_ is True
    是 False。第 4 轮第一次跑就撞上了：表格九行全写"通过"，结论却写"待补数据"。
    这里故意喂 np.float64，钉住"判定在进入汇总之前已经转成 bool"。
    """

    def test_all_green_gives_pass_not_pending(self):
        fmetrics = pd.DataFrame({"因子": ["MOM"], "IC 达标": [True], "RankIC 达标": [True]})
        stab = pd.DataFrame([{"参数": "P1 动量回看窗口", "最大相邻差": 0.10,
                              "发生位置": "20→40", "结论": "稳定"}])
        sim = {"annual": np.float64(0.14), "trades": 700,
               "annual_trades": np.float64(45.0), "annual_cost": np.float64(0.022)}
        out = run_phase0.judge(
            synthetic=False, quant_ann=pd.Series([0.1, 0.2, 0.1]),
            mono=0.9, ls=0.15, fmetrics=fmetrics, sim=sim,
            bench_ann=np.float64(0.03), ew_ann=np.float64(0.06),
            shuffle_p95=np.float64(0.09), breakeven=np.float64(0.006),
            stab=stab, mean_eligible=2000.0, bench_window=None)
        self.assertEqual(out["verdict"], "通过")
        for g in out["gates"]:
            self.assertIs(type(g["结论"]), bool, (g["编号"], type(g["结论"]).__name__))

    def test_one_red_still_reads_as_failed(self):
        """转 bool 不能把红门洗白：门 4 失败时必须仍是"不通过"。"""
        fmetrics = pd.DataFrame({"因子": ["MOM"], "IC 达标": [True], "RankIC 达标": [True]})
        sim = {"annual": np.float64(0.02), "trades": 700,
               "annual_trades": np.float64(45.0), "annual_cost": np.float64(0.022)}
        out = run_phase0.judge(
            synthetic=False, quant_ann=pd.Series([0.1, 0.2, 0.1]),
            mono=0.9, ls=0.15, fmetrics=fmetrics, sim=sim,
            bench_ann=np.float64(0.03), ew_ann=np.float64(0.06),
            shuffle_p95=np.float64(0.09), breakeven=np.float64(0.006),
            stab=pd.DataFrame(), mean_eligible=2000.0, bench_window=None)
        self.assertEqual(out["verdict"], "不通过")


class TestGate9Scope(unittest.TestCase):
    """第 9 条门只判参数邻域（P1～P3），设计变体（P4～P6）不参与。

    这条口径是第 3 轮改的，所以必须由测试钉住：P4 差异再大也不该把门 9 判红，
    P1 差异超线必须判红；同时原口径（P1～P6 一起取最差）的结果要留着，
    报告里两个判定并排——**改口径可以，把红灯吞掉不行**。
    """

    @staticmethod
    def _judge(diffs: dict[str, float]) -> dict:
        stab = pd.DataFrame([
            {"参数": p, "最大相邻差": d, "发生位置": "20→40", "结论": "稳定"}
            for p, d in diffs.items()
        ])
        fmetrics = pd.DataFrame({"因子": ["MOM"], "IC 达标": [True], "RankIC 达标": [True]})
        sim = {"annual": 0.12, "trades": 900, "annual_trades": 60.0, "annual_cost": 0.04}
        return run_phase0.judge(
            synthetic=False, quant_ann=pd.Series([0.1, 0.2, 0.1]),
            mono=0.95, ls=0.20, fmetrics=fmetrics, sim=sim,
            bench_ann=None, ew_ann=0.06, shuffle_p95=0.0,
            breakeven=0.006, stab=stab, mean_eligible=2000.0, bench_window=None)

    def test_variant_swing_does_not_fail_the_gate(self):
        out = self._judge({"P1 动量回看窗口": 0.11, "P2 缓冲区倍数": 0.08,
                           "P3 调仓周期": 0.24, "P4 持仓数量": 0.54,
                           "P5 行业内中性化": 0.49, "P6 择时均线长度": 0.17})
        g9 = next(g for g in out["gates"] if g["编号"] == 9)
        self.assertIs(g9["结论"], True, g9["实测"])
        self.assertIn("设计变体最差 P4 持仓数量 54%", g9["实测"])
        # 原口径必须留痕：同一次扫描按 P1~P6 取最差就是不通过
        self.assertIs(out["门9原口径"]["结论"], False)
        self.assertIn("P4", out["门9原口径"]["参数"])

    def test_neighbour_swing_fails_the_gate(self):
        out = self._judge({"P1 动量回看窗口": 0.35, "P2 缓冲区倍数": 0.08,
                           "P3 调仓周期": 0.24, "P4 持仓数量": 0.19})
        g9 = next(g for g in out["gates"] if g["编号"] == 9)
        self.assertIs(g9["结论"], False)
        self.assertIn("P1", g9["实测"])

    def test_no_sweep_stays_undecidable(self):
        out = self._judge({})
        g9 = next(g for g in out["gates"] if g["编号"] == 9)
        self.assertIsNone(g9["结论"])
        self.assertIsNone(out["门9原口径"])


class TestPortfolioAssumptions(unittest.TestCase):
    """5 万本金 ÷ N 只 = 单票金额；强制换仓期必须大于调仓周期。

    这两条都是"改了 N 就得跟着改"的连带项，最容易在下一次调整里被漏掉：
    漏了单票金额，回测就按买不起的价格建仓；漏了强制换仓期，缓冲区变成死代码。
    """

    def test_single_position_amount_follows_name_count(self):
        self.assertAlmostEqual(config.POSITION_AMOUNT_TARGET, 50_000 / config.N_HOLD, delta=1.0)
        self.assertLessEqual(config.POSITION_AMOUNT_MIN, config.POSITION_AMOUNT_TARGET)
        self.assertLessEqual(config.POSITION_AMOUNT_TARGET, config.POSITION_AMOUNT_MAX)

    def test_time_stop_longer_than_rebalance(self):
        self.assertGreater(config.TIME_STOP_DAYS, config.REBALANCE_DAYS)

    def test_blind_zone_tracks_the_new_amount(self):
        # 8,333 元预算 + 100 股整手：80 元买 1 手（8,000）可以；50 元只够 1 手 5,000，
        # 低于 5,333 下限；90 元连 1 手（9,000 > 8,333）都买不起。盲区跟着金额走。
        px = np.array([80.0, 50.0, 40.0, 90.0])
        self.assertEqual(data._lite_blind_zone(px).tolist(), [True, False, True, False])

    def test_blind_zone_default_amounts_are_config(self):
        """不传金额 ≡ 显式传 config 的三档。

        20.3.5 的规模升级探针靠这个出口换本金，所以默认路径必须一格不动：
        否则"5 万 vs 10 万"的对照里混着一次口径改动，看到的效果就说不清是谁的。
        """
        px = np.array([5.0, 40.0, 80.0, 85.0, 89.0, 90.0, 120.0])
        explicit = data._lite_blind_zone(
            px,
            amount_target=config.POSITION_AMOUNT_TARGET,
            amount_min=config.POSITION_AMOUNT_MIN,
            amount_max=config.POSITION_AMOUNT_MAX,
        )
        self.assertEqual(data._lite_blind_zone(px).tolist(), explicit.tolist())

    def test_blind_zone_ceiling_moves_with_capital(self):
        """本金翻倍把高价股放回池子——这就是 20.3.5 的全部机制。

        120 元在 8,333 元/笔下买不起：一手 12,000 > 9,000 上限，半手不存在。
        换成 12,500 元/笔（10 万 ÷ 8 只）就正好一手 12,000，落在 8,000～13,500 里。
        """
        px = np.array([120.0])
        self.assertFalse(data._lite_blind_zone(px)[0])
        self.assertTrue(
            data._lite_blind_zone(
                px, amount_target=12_500, amount_min=8_000, amount_max=13_500
            )[0]
        )


class TestLimitDownFlags(unittest.TestCase):
    """7.7.4 的跌停判定：比例跟板块走，容差只吸收 0.01 元的限价取整。

    这里与 build_eligible 的"60 日跌停次数"是两个口径：筛选用 0.005 容差把
    "逼近跌停"也算进去；撮合用 0.0015，只认真正贴住跌停价的那一天。混用会让
    回测把 -9.5% 的普通下跌当成卖不出去，凭空多出一堆失效事件。
    """

    def test_board_ratio_and_rounding_tolerance(self):
        # 日期必须在创业板注册制改革（2020-08-24）之后：改革前 300 的带是 (10%, 5%)，
        # 拿 2020-01-01 去验 20% 会把正确实现判成错。
        idx = pd.bdate_range("2021-01-04", periods=1)
        # 600000 前收 10.03：跌停价 9.027 → 取整 9.03，对应 -9.97%，必须算跌停
        # 300001 前收 10.00：创业板 20%，跌停价 8.00，对应 -20.00%
        prev = pd.DataFrame({"600000": [10.03], "300001": [10.00]}, index=idx)
        close = pd.DataFrame({"600000": [9.03], "300001": [8.00]}, index=idx)
        flags = data.limit_down_flags(close, prev)
        self.assertTrue(bool(flags.iloc[0, 0]))
        self.assertTrue(bool(flags.iloc[0, 1]))

    def test_ordinary_drop_is_not_a_limit_down(self):
        """-8.3% 的主板下跌不是跌停，不能被标成卖单失效。"""
        idx = _dates(1)
        prev = pd.DataFrame({"600000": [10.00]}, index=idx)
        close = pd.DataFrame({"600000": [9.17]}, index=idx)
        self.assertFalse(bool(data.limit_down_flags(close, prev).iloc[0, 0]))

    def test_suspended_day_is_not_a_limit_down(self):
        """停牌（缺价）不是"卖不出去"，两种摩擦必须分开计。"""
        idx = _dates(1)
        prev = pd.DataFrame({"600000": [10.00]}, index=idx)
        close = pd.DataFrame({"600000": [np.nan]}, index=idx)
        self.assertFalse(bool(data.limit_down_flags(close, prev).iloc[0, 0]))


class TestSizeExposure(unittest.TestCase):
    """市值暴露（16.8）：正负号、阈值判定、覆盖不足时不许装成有结论。

    这一项曾经被写成"数据缺口，市值算不出来"，直到发现接口本来就返回 totalShare、
    是解析函数把它丢了。数字一旦能算，就必须钉住它的口径，否则最容易被误读成
    "市值因子的收益贡献"。
    """

    @staticmethod
    def _mcap(small: bool) -> pd.DataFrame:
        """两只股票：A 恒定小市值，B 恒定大市值；截面只有 2 只时 z 分数 = ±1。"""
        dates = pd.bdate_range("2021-01-01", periods=4)
        a = 5e8 if small else 5e10
        b = 5e10
        return pd.DataFrame({"000001": a, "000002": b}, index=dates)

    def test_always_buying_the_small_one_is_minus_one_sigma(self):
        mcap = self._mcap(True)
        log = [{"code": "000001", "entry": 0}, {"code": "000001", "entry": 2}]
        out = evaluate.size_exposure(log, mcap, min_cross=2)
        self.assertAlmostEqual(out["暴露(σ)"], -1.0, places=6)
        self.assertTrue(out["超限"], "1σ 超过 0.5σ 阈值，必须判超限")

    def test_always_buying_the_big_one_is_plus_one_sigma(self):
        mcap = self._mcap(True)
        log = [{"code": "000002", "entry": 1}]
        out = evaluate.size_exposure(log, mcap, min_cross=2)
        self.assertAlmostEqual(out["暴露(σ)"], 1.0, places=6)

    def test_balanced_picks_have_no_exposure(self):
        mcap = self._mcap(True)
        log = [{"code": "000001", "entry": 0}, {"code": "000002", "entry": 1}]
        out = evaluate.size_exposure(log, mcap, min_cross=2)
        self.assertAlmostEqual(out["暴露(σ)"], 0.0, places=6)
        self.assertFalse(out["超限"])

    def test_thin_cross_section_is_skipped(self):
        """截面太窄时 z 分数没有意义，宁可不出数字，也不能出一个 3 只股票的结论。"""
        mcap = self._mcap(True)
        log = [{"code": "000001", "entry": 0}]
        self.assertEqual(evaluate.size_exposure(log, mcap, min_cross=50), {})

    def test_missing_share_count_is_not_zero_market_cap(self):
        """股本缺（NaN）时该笔不进样本；若当成 0，市值取对数会得到 -inf。"""
        mcap = self._mcap(True).copy()
        mcap.iloc[0, 0] = np.nan
        log = [{"code": "000001", "entry": 0}]
        self.assertEqual(evaluate.size_exposure(log, mcap, min_cross=2), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
