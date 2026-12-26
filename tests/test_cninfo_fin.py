# Copyright https://aquantai.hongsu.top/

"""巨潮财务源的硬约束：TTM 口径、单位、缺数与失败的分类、公告日与分页截断。

每个用例都对着一条"错了也不会报错"的失败写的：
  * 万元当元 → bps 大 10,000 倍，PB 因子整体失真；
  * 累计净利当 TTM → ROE 按季度阶梯式偏低（Q1 只有全年的 1/4）；
  * 退市股算"通道失败" → 真故障埋在一堆常年失败的代码里；
  * 公告日取到报送时刻 → PIT 提前一天；
  * `pageNum` 被夹住 → 翻页看着翻完，深市一半读不到。
"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from data.sources import cninfo_fin as cf

# 一套手算得出的干净数：资产 1e10 元、负债 6e9、权益 4e9、股本 1e9 股。
#   debt_ratio = 0.6，bps = 4.0，TTM = 90,000 - 80,000 + 100,000 = 110,000 万元
#   eps_ttm = 1.1e9 / 1e9 = 1.1，roe_ttm = 1.1 / 4.0 = 0.275
ASSETS = 1_000_000.0        # 万元
LIAB = 600_000.0
EQUITY = 400_000.0
TOTAL_SHARE_WAN = 100_000.0
FLOAT_WAN = 80_000.0


def block(**kinds: dict[str, dict[int, float]]) -> dict:
    """`{报告类型: {科目: {年: 值}}}` → 接口那种 `[{index, "2025": 值}]` 的行。

    **四个报告类型总是全在**：接口回的记录里缺一整块不是"这只票没有年报"，是通道
    抖动（`_ask_records` 会重试）。夹具造出一份缺键的记录，测出来的就是假的。
    """
    out = {kind: [] for kind in cf.KIND_MONTHDAY}
    out.update({kind: [{"index": label,
                        **{str(year): value for year, value in years.items()}}
                       for label, years in rows.items()]
                for kind, rows in kinds.items()})
    return out


INCOME = block(year={"归属母公司净利润": {2025: 100_000.0}},
               three={"归属母公司净利润": {2025: 80_000.0, 2026: 90_000.0}})
BALANCE = block(three={"总资产": {2026: ASSETS},
                       "总负债": {2026: LIAB},
                       "所有者权益": {2026: EQUITY}})
# 现金流表只有三个活动净额，这里只要经营那一条；比率的分母来自利润表。
CASH = block(three={cf.L_CFO: {2026: 120_000.0}})
SHARES = [{"VARYDATE": "2026-06-30", "F003N": TOTAL_SHARE_WAN, "F022N": FLOAT_WAN}]


def records(records_: list[dict]) -> bytes:
    return json.dumps({"code": 200, "data": {"records": records_}}).encode()


class Fake:
    """按 URL 里出现的接口名分发。`bad` 里的代码按 `error` 指定的异常抛出。"""

    def __init__(self, income=None, balance=None, shares=None, cash=None, error=None,
                 bad_codes=(), posts=None):
        self.income = records([income if income is not None else INCOME])
        self.balance = records([balance if balance is not None else BALANCE])
        self.cash = records([cash if cash is not None else CASH])
        self.shares = records(shares if shares is not None else SHARES)
        self.error = error
        self.bad_codes = set(bad_codes)
        self.posts = posts
        self.calls: list[str] = []

    def get(self, url: str) -> bytes:
        self.calls.append(url)
        code = url.split("scode=")[-1].split("&")[0]
        if code in self.bad_codes and self.error is not None:
            raise self.error
        if cf.INCOME_EP in url:
            return self.income
        if cf.BALANCE_EP in url:
            return self.balance
        if cf.CASH_EP in url:
            return self.cash
        if cf.SHARES_EP in url:
            return self.shares
        raise AssertionError(f"没预期的接口：{url}")

    def post(self, url: str, form: dict) -> bytes:
        assert url == cf.ANN_URL
        return self.posts(form) if self.posts else ann_page(form)


def ann_page(form: dict, *, title: str = "某某2026年第三季度报告",
             code: str = "000001", day: str = "2026-10-24", totalpages: int = 1) -> bytes:
    return json.dumps({
        "totalpages": totalpages,
        "announcements": [{"secCode": code, "announcementTitle": title,
                           "announcementTime": 1793289600000,
                           "adjunctUrl": f"finalpage/{day}/1225620609.PDF"}],
    }).encode()


def run(quarters=((2026, 3),), fake=None, posts=None, **kwargs):
    """跑一只股票的增量。`pause=0` / 无预算 / 钉死"今天"：单测不该等网络，也不该靠时钟。"""
    fake = fake or Fake(posts=posts)
    kwargs.setdefault("pause", 0.0)
    kwargs.setdefault("budget", None)
    kwargs.setdefault("today", date(2026, 11, 28))
    return cf.fetch_quarters(["000001"], quarters, transport=fake.get,
                             post=fake.post, **kwargs)


# ---------------------------------------------------------------- 口径
def test_ttm_is_current_minus_prior_same_plus_prior_year_end():
    out = run()
    row = out.frame.iloc[0]
    assert row["eps_ttm"] == pytest.approx(1.1, rel=1e-9)


def test_annual_period_is_already_ttm():
    """年报期的累计值就是 TTM，不该再减一次上年同期。"""
    income = block(year={"归属母公司净利润": {2024: 70_000.0, 2025: 100_000.0}},
                   three={"归属母公司净利润": {2025: 80_000.0}})
    balance = block(year={"总资产": {2025: ASSETS}, "总负债": {2025: LIAB},
                          "所有者权益": {2025: EQUITY}})
    shares = [{"VARYDATE": "2025-06-30", "F003N": TOTAL_SHARE_WAN, "F022N": FLOAT_WAN}]
    fake = Fake(income=income, balance=balance, shares=shares,
                posts=lambda form: ann_page(form, title="某某2025年年度报告",
                                            day="2026-03-21"))
    out = run(quarters=((2025, 4),), fake=fake)
    assert out.frame.iloc[0]["eps_ttm"] == pytest.approx(1.0, rel=1e-9)


def test_missing_prior_period_falls_back_to_annualised_and_is_counted():
    """接口只回 5 年：最早那一年算不出 TTM。退回年化，但必须能被数出来。"""
    income = block(three={"归属母公司净利润": {2026: 90_000.0}})
    out = run(fake=Fake(income=income))
    row = out.frame.iloc[0]
    assert row["eps_ttm"] == pytest.approx(1.2, rel=1e-9)      # 90000*4/3 万元
    assert out.degenerate == ["000001@2026-09-30"]


def test_caliber_invariants_hold():
    """三项恒等式：eps_ttm = bps × roe_ttm、debt_ratio = 负债/资产、bps = 权益/股本。"""
    row = run().frame.iloc[0]
    assert row["debt_ratio"] == pytest.approx(0.6)
    assert row["bps"] == pytest.approx(4.0)
    assert row["eps_ttm"] == pytest.approx(row["bps"] * row["roe_ttm"], rel=1e-12)
    assert row["total_share"] == pytest.approx(1e9)
    assert row["float_share"] == pytest.approx(8e8)


def test_bps_uses_the_average_of_begin_and_end_equity():
    """bps 的分母是**平均**权益，不是期末权益。

    旧缓存只能反推：`bps = netProfit/roeAvg/shares`，而 `roeAvg`（净资产收益率-平均）
    的分母就是期初期末平均权益。换成期末权益，全市场 bps 系统性高 2%~3%（实测中位
    +2.08%、p95 +22.2%），PB 因子整体漂移。
    """
    balance = block(year={"总资产": {2025: ASSETS}, "总负债": {2025: LIAB},
                          "所有者权益": {2025: 200_000.0}},
                    three={"总资产": {2026: ASSETS}, "总负债": {2026: LIAB},
                           "所有者权益": {2026: 400_000.0}})
    out = run(fake=Fake(balance=balance))
    assert out.frame.iloc[0]["bps"] == pytest.approx(3.0)      # (2e9 + 4e9)/2 / 1e9
    assert out.fallback == []


def test_bps_falls_back_to_period_end_when_the_prior_year_end_is_missing():
    """接口只回 5 个年度：极端情况下期初权益取不到，退回期末，但必须能被数出来。"""
    out = run()                                                # 夹具里没有 2025-12-31
    assert out.frame.iloc[0]["bps"] == pytest.approx(4.0)
    assert out.fallback == ["000001@2026-09-30:bps用期末权益"]


def test_units_are_ten_thousand():
    """接口给万元/万股。漏乘 10,000，bps 会是 0.0004 而不是 4。"""
    raw = cf._periods({"three": [{"index": "总资产", "2026": 1_000_000.0}]})
    assert raw[date(2026, 9, 30)]["总资产"] == pytest.approx(1e10)


def test_missing_subject_is_nan_not_zero():
    balance = block(three={"总资产": {2026: ASSETS}})       # 没有负债、没有权益
    row = run(fake=Fake(balance=balance)).frame.iloc[0]
    assert pd.isna(row["debt_ratio"]) and pd.isna(row["bps"])


def test_no_income_means_nan_eps_rather_than_zero():
    row = run(fake=Fake(income=block())).frame.iloc[0]
    assert pd.isna(row["eps_ttm"])


# ---------------------------------------------------------------- 现金流比率
CASH_INCOME = block(three={"营业总收入": {2026: 300_000.0},
                           "利润总额": {2026: 110_000.0},
                           "所得税": {2026: 10_000.0}})


def test_cashflow_ratios_follow_the_contract_caliber():
    """`cfo_or` 分母是营业总收入，`cfo_np` 分母是 利润总额 − 所得税（含少数股东）。

    摘要里没有"净利润"也没有"少数股东损益"，这个差额是唯一能对上旧快照的算法：
    实测 353 期里 348 期与旧值完全一致，差异的那几期是旧值自己错。
    """
    row = run(fake=Fake(income=CASH_INCOME)).cash.iloc[0]
    assert row["code"] == "000001"
    assert row["cfo_or"] == pytest.approx(1.2e9 / 3.0e9, rel=1e-12)     # 120,000 ÷ 300,000 万元
    assert row["cfo_np"] == pytest.approx(1.2e9 / (1.1e9 - 1.0e8), rel=1e-12)


def test_negative_net_profit_still_yields_a_ratio():
    """亏损公司净利润为负：比率照样有意义（旧快照里 000002 就是 -28.4），不许给 NaN。

    `_ratio` 拒绝非正分母（那是给负债率/bps 定的），现金流比率必须用允许负分母的除法。
    """
    income = block(three={"营业总收入": {2026: 300_000.0},
                          "利润总额": {2026: -20_000.0}, "所得税": {2026: 0.0}})
    row = run(fake=Fake(income=income)).cash.iloc[0]
    assert row["cfo_np"] == pytest.approx(-6.0, rel=1e-12)


def test_cashflow_period_without_data_is_skipped_not_written_as_a_blank_row():
    """现金流表没这一期：不写空行。空行会让"缺失"看起来像"这一期就是空值"。"""
    out = run(fake=Fake(cash=block()))
    assert out.cash.empty and not out.frame.empty


def test_a_missing_report_kind_is_retried_not_taken_as_no_disclosure():
    """实测（2026-12-04）：同一个代码连打三次，第一次回的记录里 `year` 整块不见了。

    当成"这只票没有年报"会安静地少一年，而且计数上算 `missing`（无披露）而不是失败
    ——一份报表就这样从数据里消失，账面上一切正常。所以缺键按通道抖动重试。
    """
    good = records([INCOME])
    shaky = records([{k: v for k, v in INCOME.items() if k != "year"}])
    base = Fake()
    calls = {"n": 0}

    def get(url: str) -> bytes:
        if cf.INCOME_EP in url:
            calls["n"] += 1
            return shaky if calls["n"] == 1 else good
        return base.get(url)

    out = cf.fetch_quarters(["000001"], [(2026, 3)], pause=0.0, budget=None,
                            transport=get, post=base.post, today=date(2026, 11, 28))
    assert calls["n"] == 2
    assert not out.frame.empty and out.missing == []


# ---------------------------------------------------------------- 分类
def test_unknown_code_is_a_market_fact_not_a_failure():
    fake = Fake(error=cf.UnknownCode("错误的股票代码"), bad_codes={"600001"})
    out = cf.fetch_quarters(["600001"], [(2026, 3)], pause=0.0, budget=None,
                            transport=fake.get, post=fake.post)
    assert out.unknown == ["600001"]
    assert out.failed == [] and out.missing == []


def test_channel_error_is_counted_as_failed():
    fake = Fake(error=cf.SourceError("HTTP 502"), bad_codes={"000001"})
    out = cf.fetch_quarters(["000001"], [(2026, 3)], pause=0.0, budget=None,
                            transport=fake.get, post=fake.post)
    assert out.failed and out.unknown == []


def test_http_500_with_bad_code_body_maps_to_unknown():
    body = ('{"details":[{"param":"financialDataRequest.scode",'
            '"message":"错误的股票代码"}]}').encode()
    with pytest.raises(cf.UnknownCode):
        cf._raise_for("http://x/getIncomeStatement?scode=600001", 500, body)
    with pytest.raises(cf.SourceError) as bad:
        cf._raise_for("http://x/getIncomeStatement", 502, b"<html>bad gateway</html>")
    assert not isinstance(bad.value, cf.UnknownCode)


def test_empty_statements_are_missing_not_silently_dropped():
    fake = Fake(income=block(), balance=block())
    out = cf.fetch_quarters(["000001"], [(2026, 3)], pause=0.0, budget=None,
                            transport=fake.get, post=fake.post)
    assert out.missing == ["000001"] and out.frame.empty


def test_budget_exceeded_raises_instead_of_returning_partial():
    fake = Fake()
    with pytest.raises(cf.BudgetExceeded):
        cf.fetch_quarters(["000001", "600000"], [(2026, 3)], pause=0.0, budget=-1.0,
                          transport=fake.get, post=fake.post)


# ---------------------------------------------------------------- 股本
def test_shares_pick_the_latest_record_on_or_before_the_period():
    shares = [{"VARYDATE": "2026-12-31", "F003N": 999.0, "F022N": 999.0},
              {"VARYDATE": "2026-06-30", "F003N": TOTAL_SHARE_WAN, "F022N": FLOAT_WAN},
              {"VARYDATE": "2025-12-31", "F003N": 50_000.0, "F022N": 40_000.0}]
    row = run(fake=Fake(shares=shares)).frame.iloc[0]
    assert row["total_share"] == pytest.approx(1e9)


def test_shares_fall_back_to_the_earliest_when_all_are_later():
    """新股：股本记录都晚于首个报告期时，宁可给略晚的股本，也不要 bps 变 NaN。"""
    shares = [{"VARYDATE": "2026-12-31", "F003N": TOTAL_SHARE_WAN, "F022N": FLOAT_WAN}]
    out = run(fake=Fake(shares=shares))
    assert out.frame.iloc[0]["bps"] == pytest.approx(4.0)
    assert "000001@2026-09-30:股本取更晚的一条" in out.fallback


# ---------------------------------------------------------------- 公告日
@pytest.mark.parametrize("title,expected", [
    ("平安银行2026年第三季度报告", date(2026, 9, 30)),
    ("某某2026年三季度报告（更正后）", date(2026, 9, 30)),
    ("某某2026年半年度报告", date(2026, 6, 30)),          # 别被"年度报告"抢走
    ("某某2025年年度报告", date(2025, 12, 31)),
    ("某某2026年第一季度报告", date(2026, 3, 31)),
    ("某某2026年中期报告", date(2026, 6, 30)),
    ("某某2026年半年度报告摘要", None),
    ("某某2025年年度报告（英文版）", None),
    ("某某关于召开股东大会的通知", None),
])
def test_title_parsing(title, expected):
    assert cf._ann_title_period(title) == expected


def test_publish_path_date_beats_the_timestamp():
    """000001 实测：时间戳 10-23，PDF 路径 10-24，旧缓存 pubDate 也是 10-24。"""
    item = {"announcementTime": 1793289600000, "adjunctUrl": "finalpage/2026-10-24/1.PDF"}
    assert cf._ann_date_of(item) == date(2026, 10, 24)


def test_latest_correction_wins_for_the_same_period():
    def post(_url, form):
        if form["pageNum"] > 1:
            return json.dumps({"totalpages": 1, "announcements": []}).encode()
        items = [{"secCode": "000001", "announcementTitle": "某某2026年第三季度报告",
                  "adjunctUrl": "finalpage/2026-10-24/1.PDF"},
                 {"secCode": "000001", "announcementTitle": "某某2026年第三季度报告（更正后）",
                  "adjunctUrl": "finalpage/2026-11-02/2.PDF"}]
        return json.dumps({"totalpages": 1, "announcements": items}).encode()

    found, _pages = cf.ann_dates([date(2026, 9, 30)], post=post, pause=0.0, budget=None,
                                 today=date(2026, 11, 28))
    assert found[("000001", date(2026, 9, 30))] == date(2026, 11, 2)


def test_undated_rows_are_dropped_and_counted():
    def post(_url, form):
        return json.dumps({"totalpages": 1, "announcements": []}).encode()

    out = cf.fetch_quarters(["000001"], [(2026, 3)], pause=0.0, budget=None,
                            transport=Fake().get, post=post)
    assert out.frame.empty and out.undated == ["000001"]


# ---------------------------------------------------------------- 分页
def test_pages_over_the_cap_split_the_window_instead_of_repeating_page_one():
    """`pageNum ≥ 101` 回第 1 页（实测）。宽窗口必须被拆成窄窗口再爬。"""
    windows: list[tuple[str, str]] = []

    def post(_url, form):
        start, stop = form["seDate"].split("~")
        windows.append((start, stop))
        span = (date.fromisoformat(stop) - date.fromisoformat(start)).days
        if span > 5:
            return ann_page(form, totalpages=cf.PAGE_CAP + 50)
        return ann_page(form)

    found, pages = cf.ann_dates([date(2026, 9, 30)], post=post, pause=0.0, budget=None,
                                today=date(2026, 11, 28))
    assert len(windows) > 1
    assert ("000001", date(2026, 9, 30)) in found
    assert pages >= 2


def test_a_single_day_over_the_cap_fails_loudly():
    def post(_url, form):
        return ann_page(form, totalpages=cf.PAGE_CAP + 1)

    with pytest.raises(cf.SourceError, match="超过单次可翻上限"):
        cf.ann_dates([date(2026, 9, 30)], post=post, pause=0.0, budget=None,
                     today=date(2026, 10, 31))


def test_a_repeated_page_is_refused_not_accepted_as_progress():
    def post(_url, form):
        if form["pageNum"] > 5:
            return json.dumps({"totalpages": 1, "announcements": []}).encode()
        return ann_page(form, totalpages=3)      # 每页内容都一样

    with pytest.raises(cf.SourceError, match="内容相同"):
        cf.ann_dates([date(2026, 9, 30)], post=post, pause=0.0, budget=None,
                     today=date(2026, 11, 28))


def test_window_is_report_period_to_legal_deadline():
    assert cf._ann_window(date(2026, 9, 30), date(2026, 12, 31)) == (
        date(2026, 10, 1), date(2026, 11, 7))
    assert cf._ann_window(date(2026, 12, 31), date(2027, 6, 1)) == (
        date(2027, 1, 1), date(2027, 5, 7))
    assert cf._ann_window(date(2026, 12, 31), date(2026, 11, 28)) is None


# ---------------------------------------------------------------- 对账
def test_compare_reports_medians_and_keeps_counts_separate_from_samples():
    cache = pd.DataFrame({"code": ["000001", "000002"], "stat_date": [date(2026, 9, 30)] * 2,
                          "roe_ttm": [0.1, 0.2], "bps": [4.0, 5.0]})
    fresh = pd.DataFrame({"code": ["000001", "000002"], "stat_date": [date(2026, 9, 30)] * 2,
                          "roe_ttm": [0.1, 0.3], "bps": [4.0, 5.0]})
    result = cf.compare_frame(cache, fresh, fields=("roe_ttm", "bps"), tolerance=0.01)
    assert result["matched"] == 2
    assert result["mismatch_counts"]["roe_ttm"] == 1
    assert result["mismatch_counts"]["bps"] == 0
    assert result["stats"]["roe_ttm"]["median_rel"] == pytest.approx(0.25)
    assert result["only_in_cache"] == 0 and result["only_in_new"] == 0


def test_compare_does_not_claim_zero_for_a_column_it_could_not_find():
    cache = pd.DataFrame({"code": ["000001"], "stat_date": [date(2026, 9, 30)], "bps": [4.0]})
    fresh = pd.DataFrame({"code": ["000001"], "stat_date": [date(2026, 9, 30)], "bps": [4.0]})
    result = cf.compare_frame(cache, fresh, fields=("bps", "debt_ratio"))
    assert "debt_ratio" not in result["mismatch_counts"]


def test_evidence_records_the_caliber():
    out = run()
    evidence = out.evidence()
    assert evidence["verdict"] == "ok"
    assert "TTM" in evidence["caliber"]["eps_ttm"]
    assert evidence["result"]["rows"] == 1
