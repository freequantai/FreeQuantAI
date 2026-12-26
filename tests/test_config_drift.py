# Copyright https://aquantai.hongsu.top/

"""`tools/check_config_drift.py` 的两个方向。

核对工具本身也会烂：PAIRS 里写错一个取值路径、研究侧改了个常量名，它就会安静地
"一致"下去。所以这里既钉"现在没漂移"，也钉"漂移真的能被抓到"。

第二条是这份测试的重点。一个只会返回 0 的工具与一个正确的工具，在输出上完全一样。
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT / "tools"))

import check_config_drift as drift_tool          # noqa: E402

from core.settings import load_settings          # noqa: E402


@pytest.fixture(scope="module")
def research():
    path = PROJECT / "research" / "config.py"
    if not path.exists():
        pytest.skip("缺 research/config.py")
    return drift_tool._load_research(path)


def test_the_shipped_config_does_not_drift_from_research(research):
    settings = load_settings()
    drift, covered = drift_tool.compare(settings, research)
    assert drift == [], f"config.yaml 与研究侧参数分开了：{drift}"
    # 覆盖数不该在改动中悄悄减少。少于 20 对说明 PAIRS 被削了，那这份核对就没意义了。
    assert len(covered) >= 20


def test_a_moved_number_is_caught_and_named(research):
    settings = load_settings()
    bumped = replace(settings, strategy=replace(settings.strategy, mom_window=99))
    drift, _ = drift_tool.compare(bumped, research)

    assert len(drift) == 1
    label, path, mine, theirs = drift[0]
    assert path == "strategy.mom_window"
    assert mine == "99" and theirs == str(research.MOM_WINDOW)


def test_a_missing_research_constant_is_a_blind_spot_not_a_crash(research):
    """研究侧删掉一个常量时，核对要少判一项而不是抛异常。

    这是刻意的：研究侧会不断增删试算常量，核对工具不能因为对方少了一个数就整体失效。
    但覆盖数会变，`test_the_shipped_config_does_not_drift_from_research` 盯着它。
    """
    shaved = type("Shaved", (), {
        k: v for k, v in vars(research).items()
        if not k.startswith("__") and k != "VOL_WINDOW"
    })
    settings = load_settings()
    drift, covered = drift_tool.compare(settings, shaved)
    assert drift == []
    assert "strategy.vol_window" not in covered
