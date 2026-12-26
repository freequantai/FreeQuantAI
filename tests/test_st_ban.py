# Copyright https://aquantai.hongsu.top/

"""7.2.7：风险警示股（ST / *ST）一律不买。

这条规则有两件事必须同时钉住，少一件就会变成"配了但没生效"：

1. **判定看前缀**。交易所只把标记加在简称前头，`TCL科技` 这种带字母的正常票
   不能因为"名字里有 ST 两个字母"被误杀。
2. **开关只对今天生效**。简称表是每日同步的当前快照，历史回放必须显式关掉，
   否则等于拿今天的名单去筛十年前的池子，把旧账悄悄改掉。

合成数据沿用 `test_trading` 的那八只票与八个交易日：要验的是规则，不是收益。
"""

from __future__ import annotations

from datetime import date
import inspect

import pytest

import test_trading as base
from core.data_portal import DataPortal
from core.rebalance_plan import build as build_plan
from data.cache import FrameStore
from database.db import Database
from database.repository import Repository
from strategy.universe import is_st_name
from trading import engine, risk


@pytest.mark.parametrize("name, expected", [
    ("ST浩丰", True),
    ("*ST美尚", True),
    ("SST前锋", True),          # 历史写法，去掉星号后是 SST
    ("S*ST龙昌", True),
    ("st 测试", True),          # 小写 + 空格，归一后仍是前缀
    ("＊ST星源", True),         # 全角星号
    ("TCL科技", False),         # 名称中间的字母不是警示
    ("浦发银行", False),
    ("中ST", False),            # 不是前缀
    ("", False),
    (None, False),
    (float("nan"), False),
])
def test_is_st_name_only_looks_at_the_prefix(name, expected):
    assert is_st_name(name) is expected


def _portal_with(names: dict[str, str] | None = None, drop: str | None = None) -> DataPortal:
    """同一份合成行情，只改简称表：改名或把某只票整个从简称表里拿掉。"""
    universe = base._universe().copy()
    for code, label in (names or {}).items():
        universe.loc[universe["code"] == code, "name"] = label
    if drop is not None:
        universe = universe[universe["code"] != drop]
    return DataPortal(FrameStore({"prices": base._prices(), "universe": universe}),
                      benchmark_code="000905")


@pytest.fixture()
def repo():
    repository = Repository(Database.memory())
    repository.ensure_account(base.SETTINGS.account.initial_cash, date(2020, 1, 2))
    return repository


def test_st_candidate_is_skipped_and_the_next_one_bought(repo):
    """排名第 1 的票一旦是 ST，就该顺延到第 2 名，且拒绝能在 order_attempts 里数到。"""
    portal = _portal_with({"600001": "ST样本一"})      # 600001 是 RANKED 的第 1 名
    base._save_ranks(repo, base.DAY(0).date())
    result = engine.run_session(portal, repo, base.DAY(0), base.SETTINGS)

    bought = [plan.code for plan in result.planned if plan.side == risk.BUY]
    assert "600001" not in bought
    assert bought[0] == "600002", "空位必须顺延给下一位，而不是白白空着"
    assert len(bought) == base.SETTINGS.strategy.n_hold
    assert any("ST 禁买" in note for note in result.notes)
    assert [r["code"] for r in repo.order_attempts()
            if r["rejected_by"] == engine.ST_BAN] == ["600001"]


def test_st_rejection_is_not_part_of_the_ten_check_chain(repo):
    """7.2.7 不进 8.3.4 的十条链：拒绝原因记成新标签，十条链的分布不变。"""
    portal = _portal_with({"600001": "ST样本一"})
    base._save_ranks(repo, base.DAY(0).date())
    engine.run_session(portal, repo, base.DAY(0), base.SETTINGS)

    tags = {r["rejected_by"] for r in repo.order_attempts()}
    assert engine.ST_BAN in tags
    assert engine.ST_BAN not in risk.CHECK_ORDER, "它只能与禁买令同层，不能插进链条"


def test_forbid_st_off_restores_the_backtest_path(repo):
    """历史回放要能复现旧账：关掉开关，ST 的票照旧按名次买进去。"""
    portal = _portal_with({"600001": "ST样本一"})
    base._save_ranks(repo, base.DAY(0).date())
    result = engine.run_session(portal, repo, base.DAY(0), base.SETTINGS, forbid_st=False)

    bought = [plan.code for plan in result.planned if plan.side == risk.BUY]
    assert bought[0] == "600001"
    assert not any("ST 禁买" in note for note in result.notes)


def test_missing_name_blocks_the_buy(repo):
    """简称表里查不到的票不能买："查不到"不等于"不是 ST"。"""
    portal = _portal_with(drop="600001")
    base._save_ranks(repo, base.DAY(0).date())
    result = engine.run_session(portal, repo, base.DAY(0), base.SETTINGS)

    bought = [plan.code for plan in result.planned if plan.side == risk.BUY]
    assert "600001" not in bought
    assert bought[0] == "600002"
    attempts = [r for r in repo.order_attempts() if r["code"] == "600001"]
    assert [r["rejected_by"] for r in attempts] == ["数据有效性"]
    assert "简称表里没有" in attempts[0]["note"]


def test_the_switch_defaults_to_on():
    """默认必须是开：新加的调用方忘了传参时，规则仍然生效。"""
    parameter = inspect.signature(engine.run_session).parameters["forbid_st"]
    assert parameter.default is True


def test_plan_drops_st_candidates_like_the_engine(repo):
    """调仓计划与引擎同口径，否则页面会预告一只永远不会成交的票。"""
    plan = build_plan(
        day=base.DAY(0).date(), calendar=[d.date() for d in base.DAYS], every=1,
        holdings=[], ranks=dict(base.RANKED), rank_day=str(base.DAY(0).date()),
        pending={}, cash=50_000.0, total_value=50_000.0, settings=base.SETTINGS,
        names={**{code: f"样本{code[-1]}" for code in base.PRICES}, "600001": "ST样本一"},
        closes=dict(base.PRICES))

    codes = [row["code"] for row in plan["candidates"]]
    assert "600001" not in codes
    assert "600002" in codes
    assert len(codes) == base.SETTINGS.strategy.n_hold, "剔除之后仍要把空位填满"
    assert any("7.2.7" in note for note in plan["notes"])


def test_plan_says_so_when_it_cannot_check(repo):
    """没有简称表时要说清楚"本页没校验"，不能让空白读成"没有 ST"。"""
    plan = build_plan(
        day=base.DAY(0).date(), calendar=[d.date() for d in base.DAYS], every=1,
        holdings=[], ranks=dict(base.RANKED), rank_day=str(base.DAY(0).date()),
        pending={}, cash=50_000.0, total_value=50_000.0, settings=base.SETTINGS,
        names=None, closes=dict(base.PRICES))

    assert any("无法校验 ST 禁买" in note for note in plan["notes"])
