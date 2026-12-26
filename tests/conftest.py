# Copyright https://aquantai.hongsu.top/

"""测试共用的合成数据。

刻意不用真实缓存：真实缓存有 308 MB、要读 3~5 秒，而这几条测试要验证的是
**规则**（as-of 边界、退市判定、重述对齐、状态机），不是策略收益。规则用六天、
四只股票就能钉死；拿真实数据去测，失败时反而分不清是规则错了还是数据变了。

合成数据的三个刻意安排：
1. `600002` 在 2020-01-07 退市、`300750` 在 2020-01-08 才上市——用来钉住
   "退市日是排他的""上市日不晚于当日"这两条边界。
2. `600000` 的 2019 年报在 2020-03-31 首发（ROE 0.10）、2020-06-30 更正
   （ROE 0.08）——用来钉住"as-of 时点只能看到已公告的那一版"。
3. `300750` 是创业板，行业快照里给它单独一个一级行业——后面 8.3.2 的
   "同行业最多 1 只创业板"要能查得到。
"""

from __future__ import annotations

import pandas as pd
import pytest

from data.cache import FrameStore

# 六个交易日（含跨周末），够区分"当日""前一日""未上市"三种情况
DAYS = pd.to_datetime([
    "2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08", "2020-01-09",
])


def _prices() -> pd.DataFrame:
    rows = []
    prices = {
        "600000": [10.0, 10.2, 10.4, 10.1, 10.3, 10.6],
        "600001": [20.0, 19.8, 19.5, 19.6, 19.9, 20.2],
        "600002": [5.0, 4.9, 4.7, 4.5, 4.5, 4.5],   # 2020-01-07 退市
        "300750": [30.0, 30.0, 30.0, 30.0, 31.0, 31.5],  # 2020-01-08 才上市
    }
    for code, series in prices.items():
        for day, close in zip(DAYS, series):
            rows.append({
                "date": day,
                "code": code,
                "open": close,          # 简化：开盘 = 收盘
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "close_raw": close,
                "prev_close_raw": close,
                "volume": 1_000_000.0,
                "amount": 10_000.0,     # 万元
            })
    # 300750 上市前的行必须不存在——合成数据不能自己造假
    df = pd.DataFrame(rows)
    listed = df["code"] != "300750"
    before_list = df["date"] < pd.Timestamp("2020-01-08")
    return df[~((~listed) & before_list)].reset_index(drop=True)


def _universe() -> pd.DataFrame:
    return pd.DataFrame([
        {"code": "600000", "name": "浦发银行", "list_date": pd.Timestamp("1999-11-10"),
         "delist_date": pd.NaT, "board": "主板"},
        {"code": "600001", "name": "邯郸钢铁", "list_date": pd.Timestamp("1998-01-22"),
         "delist_date": pd.NaT, "board": "主板"},
        {"code": "600002", "name": "退市样本", "list_date": pd.Timestamp("2000-06-01"),
         "delist_date": pd.Timestamp("2020-01-07"), "board": "主板"},
        {"code": "300750", "name": "宁德时代", "list_date": pd.Timestamp("2020-01-08"),
         "delist_date": pd.NaT, "board": "创业板"},
    ])


def _fundamentals() -> pd.DataFrame:
    base = {
        "code": "600000",
        "stat_date": pd.Timestamp("2019-12-31"),
        "debt_ratio": 0.92,
        "eps_ttm": 1.50,
        "bps": 15.0,
    }
    return pd.DataFrame([
        {**base, "ann_date": pd.Timestamp("2020-03-31"), "roe_ttm": 0.100},   # 首发
        {**base, "ann_date": pd.Timestamp("2020-06-30"), "roe_ttm": 0.080},   # 更正/重述
        {**base, "code": "600001", "ann_date": pd.Timestamp("2020-04-28"), "roe_ttm": 0.060},
    ])


def _cashflow() -> pd.DataFrame:
    return pd.DataFrame([
        {"code": "600000", "stat_date": pd.Timestamp("2019-12-31"),
         "ann_date": pd.Timestamp("2020-03-31"), "cfo_or": 0.21, "cfo_np": 1.05},
    ])


def _index() -> pd.DataFrame:
    rows = []
    for day, close in zip(DAYS, [4000.0, 4010.0, 4020.0, 3990.0, 3995.0, 4005.0]):
        rows.append({"date": day, "code": "000905", "close": close})
    return pd.DataFrame(rows)


def _industry() -> pd.DataFrame:
    return pd.DataFrame([
        {"code": "600000", "industry_1": "银行"},
        {"code": "600001", "industry_1": "钢铁"},
        {"code": "600002", "industry_1": "钢铁"},
        {"code": "300750", "industry_1": "电力设备"},
    ])


@pytest.fixture()
def frames() -> dict[str, pd.DataFrame]:
    return {
        "prices": _prices(),
        "universe": _universe(),
        "fundamentals": _fundamentals(),
        "cashflow": _cashflow(),
        "index": _index(),
        "industry": _industry(),
    }


@pytest.fixture()
def store(frames) -> FrameStore:
    return FrameStore(frames)


@pytest.fixture()
def calendar() -> list:
    return [d.date() for d in DAYS]
