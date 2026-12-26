# Copyright https://aquantai.hongsu.top/

"""巨潮资讯网的定期报告财务：季频财务增量的**唯一来源**。

**为什么是巨潮而不是交易所。** 沪深交易所发布定期报告的原文（PDF），但不发布结构化
三表；巨潮资讯网是证监会指定的信息披露平台，公司页背后的 `data20` 接口按报告期给出
三表摘要、主指标与股本结构。所以"自己抓、自己加工、自己落盘"在这里的落点是：原文仍然
来自官方披露平台，**口径由我们自己算**（TTM 净利、负债率、BPS 的推导都在本模块里，
不用它现成的比率），不把某一家的加工结果当成事实。

**五个接口，一只股票四次往返。** 实测（2026-11-28 首测三表，2026-12-04 补现金流）：

    /financialData/getBalanceSheets      总资产/总负债/所有者权益/实收资本…（14 行）
    /financialData/getIncomeStatement    营业总收入/利润总额/所得税/归属母公司净利润…（6 行）
    /financialData/getCashFlowStatement  经营/投资/筹资活动产生的现金流量净额（3 行）
    /stockholderCapital/getStockStructure 总股本 F003N、流通 F022N（万股）
    参数只有两个：scode=6 位代码，sign=任意非空串（服务端只校验非空）

一次请求回 5 个年度 × 4 个报告类型（年报/中报/三季/一季）= 最多 20 个报告期，
这是它相对于"逐季一次往返"的实惠：全市场补一季度约 1.4 万次往返，4 并发约 1 小时。

**现金流表只给三个活动净额，没有科目明细。** 服务库里的 `cfo_or` / `cfo_np` 是
"经营现金流净额 ÷ 营业总收入"与"÷ 净利润"（净利润 = 利润总额 - 所得税，含少数股东）。
摘要里没有"净利润"也没有"少数股东损益"这两行，这个差额是唯一能对上旧快照的算法：
实测 353 期里 348 期与旧快照完全一致（差 <1e-6），差异的那几期是旧值自己错。
`营业总收入` 与旧快照用的 `营业收入` 差着利息收入与手续费收入，非金融公司普遍
<0.2%，金融类差得远（东财旧值 28.6 就是分母太窄）——缝写进了数据契约。

**科目名是固定摘要，不随行业变。** 银行（000001）、保险（601318）、券商（300059）、
地产（000002）、制造（300750）、消费（600519）实测同一套 14/6/3 行：`总资产`、
`总负债`、`所有者权益`、`营业总收入`、`归属母公司净利润`。这条很要紧——按"这家
公司大概会这么写"去猜科目，猜错的写法不报错，只会安静地少一个数。

**单位是万元/万股。** 000001 的 2025 年营业总收入 13,144,200 = 1,314.42 亿元；
浦发 17,396,400 = 1,739.64 亿元。差 10,000 倍不会报错，只会让 bps 变成 2.85 万元。

**公告日只能从公告接口来。** 三表接口不带披露日期，而 PIT 少了它就等于用未来数据。
`/new/hisAnnouncement/query` 按"定期报告"分类、按日期窗分页（服务端每页固定 30 行，
pageSize 给 50/100 也一样回 30），标题里带年份与报告类型。同一报告期若有更正，
取**最晚**那个公告日：宁可让信号晚到，也不让它在更正之前就"已知"。

**分页有个静默的坑：`pageNum ≥ 101` 回第 1 页。** 2026-11-28 实测：一个三周窗口报
`totalpages=186`，但第 101 页与第 1 页的 `adjunctUrl` 指纹完全相同，而且不报错。
按页数循环的结果是"翻完了 186 页、拿到 5,602 条、深市那一半一条都没有"——账目上
一切正常。所以 `ann_dates` 把超限的日期窗对半拆，并逐页比指纹，重复即抛。

**口径是按旧缓存反推出来的，不是凭空定的。** 换源不能顺手改分母，否则 PB/ROE 因子
整体位移、历史回测不可比。2026-11-28 实测 39 只 × 4 个报告期与 `fundamentals.parquet`
逐只对账：`eps_ttm` 中位差 2e-7、`debt_ratio` 5e-8、两个股本 0 —— 都只是浮点噪声，
这三项就是**等价**。`bps` 用**期末**权益时中位差 +2.08%（p95 +22.2%），换成
**期初期末简单平均**权益后中位差 +0.13%（|偏差| 中位 0.95%，000001 的 2026Q1 是
28.2199 对缓存 28.2195）。所以 `bps = (上年末权益 + 本期期末权益) / 2 / 总股本`。

**bps 只能到"近似"，这是这份数据的天花板。** 旧缓存的 bps 是 `netProfit/roeAvg/shares`，
而 `roeAvg` 是年报里**披露的加权平均 ROE**（按月份加权）。三表摘要没有月度权益路径，
从季度末点数推出来的一切都只能是近似——简单平均等价于假设权益线性增长，恰好是
加权平均的线性近似。剩下两处不可消除：① 加权 vs 简单平均；② 我们是**全部**所有者
权益，`roeAvg` 是**归母**（摘要里没有少数股东权益这一行）。小数股权益在年中有大额
分红/增发/并表的公司偏得最远：实测 p95 34%、最大 40%（002044 美年健康一类）。

**只回 5 个年度，这是硬顶。** 2026-11-28 逐条试过 `year`/`reportYear`/`type`/`seDate`/
`pageSize` 及其组合，年份键恒为 `year: 2021~2025`、`three/middle/one: 2022~2026`。
所以本模块能复算的最早报告期是 2021 年底，**更早的复算不出来**（要那段只能解析定期
报告 PDF）。存量重建因此只覆盖了 2022Q4 ~ 2026Q3 的 6.5 万行，缝留在 2022Q4。

**股本接口只回最近 5 条变动记录。** 补更早的报告期时，可能只能取到比报告期**更晚**的
那条（实测 300750 的 2025 年报因此差 1.4%；603296 的 2023Q1 差 15.8 倍）；这类行记进
`fallback`，不假装精确。新披露的报告期不受影响——那正是增量每天要做的事。存量重建时
这个限制更硬：分母只能用缓存里那份在期的股本，不能拿这里取到的去覆盖（见
`logs/_fin_rebuild.py`）。

用法：

    .\\.venv\\Scripts\\python.exe -m data.sources.cninfo_fin --code 000001 --quarters 2026Q3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Sequence

import pandas as pd

BASE = "http://www.cninfo.com.cn/data20"
ANN_URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Referer": "http://www.cninfo.com.cn/new/disclosure/stock",
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "XMLHttpRequest",
}
TIMEOUT = 20.0
RETRIES = 2
# 实测：4 并发 + 每请求 0.2s 间隔，24 次往返 4.5s，零 429/403。再高没试——
# 这不是行情接口，"快一点"换不来什么，被封一天换来的是季度补数直接停摆。
WORKERS = 4
PAUSE_SECONDS = 0.2
# 批量取数时每完成这么多只打一行进度。全市场回补约 1 小时，日志里没有进度行，
# "卡住"和"跑得慢"就分不出来。
PROGRESS_EVERY = 500
# 整批墙钟预算。4 并发下全市场（约 4,900 只 × 3）≈ 1 小时；给到 2 小时是因为
# 季报披露高峰当天源端会明显变慢，而"跑到一半静默挂着"比"明确超时"糟得多。
BUDGET = 7200.0
SIGN = "1"          # 服务端只校验非空；写明文而不是随机串，便于在日志里认出来
WAN = 10_000.0      # 金额是万元、股本是万股
ANN_PAGESIZE = 30   # 服务端固定 30 行，pageSize 给 50/100 也一样

BALANCE_EP = "/financialData/getBalanceSheets"
INCOME_EP = "/financialData/getIncomeStatement"
CASH_EP = "/financialData/getCashFlowStatement"
SHARES_EP = "/stockholderCapital/getStockStructure"

# 报告类型 → 报告期的月日。键是接口里那个数组名。
KIND_MONTHDAY: dict[str, tuple[int, int]] = {
    "year": (12, 31),      # 年报
    "middle": (6, 30),     # 中报
    "three": (9, 30),      # 三季报
    "one": (3, 31),        # 一季报
}
# 科目名。固定摘要，跨行业同名（实测见模块 docstring）。
L_TOTAL_ASSETS = "总资产"
L_TOTAL_LIAB = "总负债"
L_EQUITY = "所有者权益"
L_REVENUE = "营业总收入"
L_PARENT_NP = "归属母公司净利润"
L_PRETAX = "利润总额"
L_TAX = "所得税"
L_CFO = "经营活动产生的现金流量净额"

CATS = ("category_ndbg_szsh;category_bndbg_szsh;"
        "category_yjdbg_szsh;category_sjdbg_szsh;")
# 标题 → 报告期。**顺序有关**：`半年度报告` 里含 `年度报告`，先匹配长的。
TITLE_KINDS: tuple[tuple[str, tuple[int, int]], ...] = (
    ("半年度报告", (6, 30)),
    ("中期报告", (6, 30)),
    ("第三季度报告", (9, 30)),
    ("三季度报告", (9, 30)),
    ("第一季度报告", (3, 31)),
    ("一季度报告", (3, 31)),
    ("年度报告", (12, 31)),
)
TITLE_YEAR = re.compile(r"(\d{4})\s*年")
# 摘要是同日发布的节选、英文版往往晚几天到几周；都不算"这份报表的披露日"。
TITLE_SKIP = ("摘要", "英文", "English", "english")
# 法定披露截止日 = (月, 日, 跨年偏移)。用来算公告爬取的窗口。
DEADLINE = {(12, 31): (4, 30, 1), (6, 30): (8, 31, 0),
            (9, 30): (10, 31, 0), (3, 31): (4, 30, 0)}
DEADLINE_GRACE = 7      # 迟报的留给它一周
# 实测上限：`pageNum` 给到 101 就静默回第 1 页，而 `totalpages` 照报真实页数。
# 于是"按 totalpages 循环"会在第 101 页开始把首页重复 86 次，一条错误都不报。
PAGE_CAP = 100
NULLS = {"", "--", "-", "null", "None", "nan"}

GetTransport = Callable[[str], bytes]
PostTransport = Callable[[str, dict], bytes]
FUNDAMENTAL_COLUMNS = ("code", "ann_date", "stat_date", "roe_ttm", "debt_ratio",
                       "eps_ttm", "bps", "total_share", "float_share")
# 现金流是独立数据集：域是现金流表自己的报告期，值是两个比率与它自己的公告日。
CASHFLOW_COLUMNS = ("code", "ann_date", "stat_date", "cfo_or", "cfo_np")


class SourceError(RuntimeError):
    """取数失败：通道问题。与"这只股票没有披露"必须分开记数。"""


class UnknownCode(SourceError):
    """代码在源端不存在（退市、错码）。这是市场事实，不是通道故障。"""


class BudgetExceeded(SourceError):
    """墙钟预算用完：不许把"跑不完"当成"就这么多数据"。"""


def _raise_for(url: str, status: int, body: bytes) -> None:
    """非 200 的响应要么是"代码不存在"，要么是通道/参数问题，两者必须分开。

    2026-11-28 实测：`scode=600001`（已退市）返回 500，响应体是
    `{"details":[{"param":"financialDataRequest.scode","message":"错误的股票代码"}]}`。
    把 500 一律算"失败"，退市股会长期挂在失败清单里，把真正的通道故障埋掉。
    """
    text = body[:400].decode("utf-8", "replace")
    if "错误的股票代码" in text:
        raise UnknownCode(f"{url.split('?')[0]} 拒绝该代码：{text[:160]}")
    raise SourceError(f"HTTP {status}：{text[:200]}")


def _default_get(url: str) -> bytes:
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        _raise_for(url, exc.code, exc.read())
        raise SourceError("HTTP 错误已被 _raise_for 处理") from exc   # pragma: no cover


def _default_post(url: str, form: dict) -> bytes:
    data = urllib.parse.urlencode(form).encode()
    headers = dict(HEADERS, **{"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})
    try:
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        _raise_for(url, exc.code, exc.read())
        raise SourceError("HTTP 错误已被 _raise_for 处理") from exc   # pragma: no cover


def _num(value) -> float:
    """接口给数字或 null。返回 NaN 而不是 0：0 元和"没这个数"是两件事。"""
    text = "" if value is None else str(value).strip().replace(",", "")
    if text in NULLS:
        return float("nan")
    try:
        return float(text)
    except ValueError:
        return float("nan")


QUARTER_KIND = {1: "one", 2: "middle", 3: "three", 4: "year"}


def stat_of(year: int, quarter: int) -> date:
    """(年, 季) → 报告期。季末日期是法定口径，不是"最后一条数据那天"。"""
    month, day = KIND_MONTHDAY[QUARTER_KIND[quarter]]
    return date(year, month, day)


def _periods(record: dict) -> dict[date, dict[str, float]]:
    """把一个接口的 `{year: [...], middle: [...], ...}` 摊成人能用的
    `{报告期: {科目: 元}}`。值为 NaN 的格子直接丢掉：留着会让"有这一行"变成假的。"""
    out: dict[date, dict[str, float]] = {}
    for kind, (month, day) in KIND_MONTHDAY.items():
        for row in record.get(kind) or []:
            label = str(row.get("index") or "").strip()
            if not label:
                continue
            for key, raw in row.items():
                if key == "index":
                    continue
                try:
                    year = int(key)
                except (TypeError, ValueError):
                    continue
                amount = _num(raw)
                if amount != amount:          # NaN
                    continue
                out.setdefault(date(year, month, day), {})[label] = amount * WAN
    return out


@dataclass
class Shares:
    """股本结构的一条：该变动日的总股本/流通股本（股）。"""

    vary: date
    total: float
    floated: float


def _shares(records: Sequence[dict]) -> list[Shares]:
    """`F003N` 是总股本、`F022N` 是已流通（实测两者对 000001 恰好等于缓存里的
    total_share / float_share；002594 则是 A+H 91.17 亿对 A 股流通 34.87 亿）。
    单位为万股，所以要乘 10,000。"""
    out: list[Shares] = []
    for rec in records:
        try:
            vary = date.fromisoformat(str(rec.get("VARYDATE"))[:10])
        except ValueError:
            continue
        total = _num(rec.get("F003N")) * WAN
        floated = _num(rec.get("F022N")) * WAN
        if total != total or total <= 0:
            continue
        out.append(Shares(vary, total, floated if floated == floated else float("nan")))
    return sorted(out, key=lambda s: s.vary)


def _shares_at(rows: Sequence[Shares], stat: date) -> Shares | None:
    """取不晚于报告期的最近一条；全都晚于报告期时退到最早一条。

    退化的那一支是给新股用的（上市首期可能只有上市后的股本记录）：宁可给一个
    略晚的股本，也不要让 bps 变 NaN —— 但退化的次数必须能在证据里看见。
    """
    if not rows:
        return None
    eligible = [s for s in rows if s.vary <= stat]
    return eligible[-1] if eligible else rows[0]


def _ttm(net: dict[date, float], stat: date) -> float:
    """TTM 归母净利 = 本期累计 - 上年同期累计 + 上年年报。

    年报期本身就是全年，直接返回。缺上年同期（接口只回 5 年，最早那一年没有）
    时返回 NaN，由调用方决定要不要退化成年化——**不要静默用累计值冒充 TTM**：
    季报的累计值只有全年的 1/4、1/2、3/4，冒充会让 ROE 阶梯式偏低。
    """
    if stat.month == 12:
        return net.get(stat, float("nan"))
    prev_end = date(stat.year - 1, 12, 31)
    prev_same = date(stat.year - 1, stat.month, stat.day)
    parts = [net.get(stat), net.get(prev_same), net.get(prev_end)]
    if any(p is None or p != p for p in parts):
        return float("nan")
    return parts[0] - parts[1] + parts[2]


def _ratio(top: float, bottom: float) -> float:
    """有分母才算比率。分母缺失/为零给 NaN，不给 0 —— 0 会被下游当成"负债率为零"。"""
    if top != top or bottom != bottom or bottom <= 0:
        return float("nan")
    return top / bottom


def _bps(series: dict[date, dict[str, float]], stat: date,
         shares: Shares | None) -> tuple[float, bool]:
    """每股净资产 = **平均**所有者权益 / 总股本。返回 `(bps, 是否真的用上了平均)`。

    为什么不是期末权益：旧缓存只能这么算——旧通道只给 `roeAvg`（披露的**加权**平均
    ROE），旧实现反推 `bps = netProfit/roeAvg/shares`，拿到的是"平均权益/股"，
    21.9 万行缓存全是这个口径。换源不能顺手改分母：期末权益全市场系统性高 2%~3%
    （实测中位数 +2.08%，p95 +22.2%），PB 因子会整体漂移，历史回测就对不上了。
    期初取上年末权益（三表摘要里就有），用简单平均——它是加权平均的线性近似；
    缺上年末时退回期末，并让调用方记数。
    """
    if shares is None or not shares.total > 0:
        return float("nan"), False
    end = series.get(stat, {}).get(L_EQUITY, float("nan"))
    begin = series.get(date(stat.year - 1, 12, 31), {}).get(L_EQUITY, float("nan"))
    if begin == begin:
        return _ratio(begin + end, 2.0 * shares.total), True
    return _ratio(end, shares.total), False


def _row(code: str, stat: date, series: dict[date, dict[str, float]],
         shares: Shares | None, *, fallback: list | None = None) -> dict:
    """一个报告期的静态部分。全部从三表摘要推，不取源端现成的比率。"""
    bal = series.get(stat) or {}
    assets = bal.get(L_TOTAL_ASSETS, float("nan"))
    liab = bal.get(L_TOTAL_LIAB, float("nan"))
    equity = bal.get(L_EQUITY, float("nan"))
    bps, averaged = _bps(series, stat, shares)
    if fallback is not None and shares is not None:
        if not averaged:
            fallback.append(f"{code}@{stat}:bps用期末权益")
        if shares.vary > stat:
            # 股本结构接口只回最近 5 条变动记录：报告期更早时只能取更晚的那条。
            fallback.append(f"{code}@{stat}:股本取更晚的一条")
    total_share = float("nan") if shares is None else shares.total
    floated = float("nan") if shares is None else shares.floated
    return {"code": code, "stat_date": stat,
            "debt_ratio": _ratio(liab, assets),
            "bps": bps,
            "total_share": total_share, "float_share": floated,
            "assets": assets, "liab": liab, "equity": equity}


def _income_net(inc: dict[date, dict[str, float]]) -> dict[date, float]:
    return {d: v[L_PARENT_NP] for d, v in inc.items() if L_PARENT_NP in v}


def _safe_ratio(top: float, bottom: float) -> float:
    """现金流比率专用的除法：**允许负分母**，只拒绝零与缺失。

    `_ratio` 拒绝 `bottom <= 0`，那是为负债率/bps 定的（负债率不可能为负，负数是脏数据）；
    净利润为负是真的（亏损公司），比率照样有意义（旧快照里 000002 就有 -28.4）。
    分母绝对值小于 1 元时给 NaN：那点净利润算出来的比率是除零噪声。
    """
    if top != top or bottom != bottom or abs(bottom) < 1.0:
        return float("nan")
    return top / bottom


def cashflow_for(code: str, wanted: Iterable[date], cash: dict,
                 inc: dict) -> list[dict]:
    """把现金流表与利润表摊成两个比率。**分母各按各的口径，缝写进契约**：

    - `cfo_or = 经营现金流净额 / 营业总收入`。旧快照（早期数据源）用的是"营业收入"，
      而巨潮摘要只有"营业总收入"这一行——差额是利息收入与手续费收入，非金融公司
      普遍 <0.2%（实测 6/8 完全一致），金融类差得远（东财旧值 28.6 实为分母太窄）。
    - `cfo_np = 经营现金流净额 / 净利润`，净利润 = 利润总额 - 所得税（**含少数股东**）。
      摘要里没有"净利润"这一行，也没有少数股东损益，这个差额是唯一的算法；它与旧快照
      同一分母（实测 353 期里 348 期完全一致，其余是旧值自己错）。

    累计口径对累计：季报的现金流与收入都是年初至今，两边同期相除，不做单季还原。
    """
    rows: list[dict] = []
    for stat in sorted(wanted):
        cflow = cash.get(stat) or {}
        income = inc.get(stat) or {}
        cfo = cflow.get(L_CFO, float("nan"))
        revenue = income.get(L_REVENUE, float("nan"))
        pretax = income.get(L_PRETAX, float("nan"))
        tax = income.get(L_TAX, float("nan"))
        # 利润总额 - 所得税 = 净利润（含少数股东）。任一项缺失就整列给 NaN：
        # 拿归母冒充会让少数股东权益大的公司（保险、地产）系统性偏大。
        net = pretax - tax if (pretax == pretax and tax == tax) else float("nan")
        cfo_or = _safe_ratio(cfo, revenue)
        cfo_np = _safe_ratio(cfo, net)
        if cfo_or != cfo_or and cfo_np != cfo_np:
            # 这一期现金流表没数（未披露/源端没有）。不写空行：现金流表的域是
            # "有报告期就有数"，空行会让"这一期缺失"看起来像"这一期是空值"。
            continue
        rows.append({"code": code, "stat_date": stat,
                     "cfo_or": cfo_or, "cfo_np": cfo_np})
    return rows


def fundamentals_for(code: str, wanted: Iterable[date], inc: dict, bal: dict,
                     share_rows: Sequence[Shares], *,
                     degenerate: list | None = None,
                     fallback: list | None = None) -> list[dict]:
    """把一只股票的三表摊成 `wanted` 里那些报告期的九列。

    `degenerate` 收集"TTM 算不了、退回年化"的报告期，`fallback` 收集"bps 用期末权益"
    与"股本取更晚的一条"。两者都是质量水位，必须能被数出来。
    """
    net = _income_net(inc)
    rows: list[dict] = []
    for stat in sorted(wanted):
        base = _row(code, stat, bal, _shares_at(share_rows, stat), fallback=fallback)
        eps_ttm = float("nan")
        profit = _ttm(net, stat)
        quarter = {3: 1, 6: 2, 9: 3, 12: 4}[stat.month]
        if profit == profit:
            eps_ttm = _ratio(profit, base["total_share"])
        elif stat in net:
            # 退化：累计值按季度线性年化。与旧实现同一条退化式，记数不隐瞒。
            # 判存在要用 `in`，不是 `net.get(stat) == net.get(stat)`：后者在缺这一期时
            # 是 `None == None`，为真，随后 `net[stat]` 抛 KeyError。
            eps_ttm = _ratio(net[stat] * 4.0 / quarter, base["total_share"])
            if degenerate is not None:
                degenerate.append(f"{code}@{stat}")
        bps = base["bps"]
        base.update({"eps_ttm": eps_ttm,
                     "roe_ttm": _ratio(eps_ttm, bps) if bps > 0 else float("nan")})
        rows.append(base)
    return rows


def _get_json(url: str, transport: GetTransport) -> dict:
    raw = transport(url)
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise SourceError(f"响应不是 JSON：{raw[:80]!r}") from exc


def _ask_records(ep: str, code: str, transport: GetTransport, retries: int,
                 kinds: bool = True) -> list[dict]:
    """取一个接口的 `records`。重试只对通道错误做，`UnknownCode` 立刻上抛。

    `kinds=True` 时还要求四个报告类型键都在。实测这条会**偶发**：同一个代码连打三次，
    第一次回的记录里只有 `middle/one/three`、`year` 整个不见了，第二次又齐了——
    缺的那一块会被摊成"这只票没有年报"，安静地少一年，而且计数上算 `missing`
    （无披露）而不是失败。所以键缺失按通道抖动重试；键在但是空列表是正常的
    （新股确实可能还没有年报）。
    """
    url = f"{BASE}{ep}?{urllib.parse.urlencode({'scode': code, 'sign': SIGN})}"
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            body = _get_json(url, transport)
            status = body.get("code")
            if status != 200:
                raise SourceError(f"{ep} 回 code={status} msg={body.get('msg')}")
            records = (body.get("data") or {}).get("records") or []
            if kinds and records and any(k not in records[0] for k in KIND_MONTHDAY):
                missing = [k for k in KIND_MONTHDAY if k not in records[0]]
                raise SourceError(f"{ep} 回的报告类型不全（缺 {missing}）")
            return records
        except UnknownCode:
            raise
        except Exception as exc:  # noqa: BLE001 - 通道错误重试，最后一并上抛
            last = exc
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    raise SourceError(f"{code} {ep} 取数失败：{type(last).__name__}: {last}")


def _ask(ep: str, code: str, transport: GetTransport, retries: int) -> dict:
    """只要第一条记录（三表接口恒为一条，五个年度 × 四个报告类型都在里面）。"""
    records = _ask_records(ep, code, transport, retries)
    return records[0] if records else {}


@dataclass
class Run:
    """一次批量取数的结果与账目。每个数字都要能回答"少了的是哪一类"。"""

    frame: pd.DataFrame
    periods: list[date]
    cash: pd.DataFrame = field(default_factory=pd.DataFrame)   # 现金流（独立数据集）
    unknown: list[str] = field(default_factory=list)     # 源端没有这个代码
    missing: list[str] = field(default_factory=list)     # 有代码但三表是空的
    failed: list[str] = field(default_factory=list)      # 通道失败
    undated: list[str] = field(default_factory=list)     # 补到数但没有公告日
    degenerate: list[str] = field(default_factory=list)  # TTM 算不了、退回年化
    fallback: list[str] = field(default_factory=list)    # bps 用期末权益 / 股本取更晚一条
    ann_pages: int = 0
    elapsed: float = 0.0
    budget_hit: bool = False

    def summary(self) -> dict:
        return {"rows": int(len(self.frame)), "cashflow_rows": int(len(self.cash)),
                "periods": [str(d) for d in self.periods],
                "unknown": len(self.unknown), "missing": len(self.missing),
                "failed": len(self.failed), "undated": len(self.undated),
                "degenerate": len(self.degenerate), "fallback": len(self.fallback),
                "ann_pages": self.ann_pages,
                "elapsed_seconds": round(self.elapsed, 1), "budget_hit": self.budget_hit}

    def evidence(self) -> dict:
        """与行情侧同一套写法：判据、参数、结论一次写清，供事后复核。"""
        return {
            "schema": 1,
            "kind": "cninfo_fin",
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": "www.cninfo.com.cn/data20",
            "transport": f"{BASE}（三表摘要 + 股本结构）+ {ANN_URL}（定期报告公告日）",
            "caliber": {
                "eps_ttm": "TTM 归属母公司净利润 / 总股本（自己算）",
                "bps": "平均所有者权益 / 总股本（期初期末简单平均，近似旧缓存的加权平均；"
                       "含少数股东与永续债，取不到归母，故只能近似）",
                "roe_ttm": "eps_ttm / bps（恒等式，与旧缓存一致）",
                "debt_ratio": "总负债 / 总资产",
                "total_share": "股本结构 F003N × 10000（股）",
                "float_share": "股本结构 F022N × 10000（股）",
                "ann_date": "定期报告公告日，同一报告期取最晚（更正后覆盖）",
            },
            "result": self.summary(),
            "verdict": "ok" if not self.failed and not self.budget_hit else "incomplete",
            "samples": {"failed": self.failed[:10], "undated": self.undated[:10],
                        "degenerate": self.degenerate[:10], "fallback": self.fallback[:10]},
        }


def _ann_window(stat: date, today: date) -> tuple[date, date] | None:
    """一个报告期的公告爬取窗口：[报告期次日, 法定截止 + 宽限]，不超过今天。"""
    month, day, shift = DEADLINE[(stat.month, stat.day)]
    stop = min(date(stat.year + shift, month, day) + timedelta(days=DEADLINE_GRACE), today)
    start = stat + timedelta(days=1)
    return (start, stop) if start <= stop else None


def _ann_title_period(title: str) -> date | None:
    """标题 → 报告期。`摘要`/`英文版` 不算披露那份报表的那一天。"""
    if any(skip in title for skip in TITLE_SKIP):
        return None
    year = TITLE_YEAR.search(title)
    if not year:
        return None
    for keyword, (month, day) in TITLE_KINDS:
        if keyword in title:
            return date(int(year.group(1)), month, day)
    return None


def _ann_date_of(item: dict) -> date | None:
    """公告日。**优先用 `adjunctUrl` 里的日期**，它才是公告在网站上挂出来的那天。

    `announcementTime` 常常早一天（000001 2026 三季报：时间戳解出 10-23，PDF 路径是
    `finalpage/2026-10-24/…`，旧缓存的 pubDate 也是 10-24）——那是"报送/入库"时刻。
    PIT 上宁可晚一天：取早的那天，等于假设收盘时就能读到次日才发布的报表。
    """
    match = re.search(r"(\d{4}-\d{2}-\d{2})", str(item.get("adjunctUrl") or ""))
    if match:
        try:
            return date.fromisoformat(match.group(1))
        except ValueError:
            pass
    stamp = item.get("announcementTime")
    if isinstance(stamp, (int, float)) and stamp > 0:
        return pd.Timestamp(int(stamp), unit="ms", tz="UTC").date()
    return None


def ann_dates(periods: Sequence[date], *, post: PostTransport | None = None,
              pause: float = PAUSE_SECONDS, budget: float | None = BUDGET,
              today: date | None = None) -> tuple[dict[tuple[str, date], date], int]:
    """爬定期报告公告，返回 `{(代码, 报告期): 公告日}` 与翻过的页数。

    **按日期窗批量拉，不按股票逐只问**：一个报告期一个窗口（约 1 个月，实测
    3 周内 5,602 条公告），一份窗口就覆盖了两个市场全部公司；逐只问是 5,000 次
    往返，同一件事贵 50 倍。同一报告期出现多次（更正、修订版）时取最晚。

    **`pageNum ≥ 101` 会静默回第 1 页**（2026-11-28 实测：page 100 与 101 的
    `adjunctUrl` 指纹一个不同一个相同，而 `totalpages` 照样报 186）。这不是报错，
    是"看起来翻完了"的那一类假成功：按页数循环会拿第 1 页 87 次，凑够 5,602 条
    的账面数字，深市那一半永远读不到。所以这里两道闸：页数超 `PAGE_CAP` 就把日期窗
    对半拆（单日还超才报错），并且逐页比对 `adjunctUrl` 指纹，重复即抛。
    """
    if not periods:
        return {}, 0
    post = post or _default_post
    today = today or date.today()
    state = {"pages": 0, "started": time.time()}

    def crawl(start: date, stop: date) -> dict[tuple[str, date], date]:
        found: dict[tuple[str, date], date] = {}
        seen: set[str] = set()
        page, total = 1, 1
        while page <= total:
            if budget is not None and time.time() - state["started"] >= budget:
                raise BudgetExceeded(
                    f"公告爬取 {budget:.0f}s 内没跑完（已 {state['pages']} 页，"
                    f"卡在 {start}~{stop} 第 {page}/{total} 页）：源端变慢或被限速")
            if state["pages"]:
                time.sleep(pause)
            body = _ann_page(post, page, start, stop)
            state["pages"] += 1
            if page == 1:
                total = int(body.get("totalpages") or 1)
                if total > PAGE_CAP:
                    if start >= stop:
                        raise SourceError(
                            f"{start} 一天就有 {total} 页，超过单次可翻上限 {PAGE_CAP}："
                            f"再加分类条件，别把截断当全量")
                    mid = start + (stop - start) // 2
                    found.update(crawl(start, mid))
                    found.update(crawl(mid + timedelta(days=1), stop))
                    return found
            items = body.get("announcements") or []
            if not items:
                return found
            digest = hashlib.sha256(
                "|".join(str(i.get("adjunctUrl")) for i in items).encode()).hexdigest()
            if digest in seen:
                raise SourceError(
                    f"{start}~{stop} 第 {page}/{total} 页与已取过的页内容相同："
                    f"源端把 pageNum 夹住了（实测上限 {PAGE_CAP}），拒绝收下这半份")
            seen.add(digest)
            for item in items:
                stat = _ann_title_period(str(item.get("announcementTitle") or ""))
                code = str(item.get("secCode") or "").strip().zfill(6)
                day = _ann_date_of(item)
                if stat is None or not code or day is None:
                    continue
                key = (code, stat)
                if key not in found or day > found[key]:
                    found[key] = day
            page += 1
        return found

    out: dict[tuple[str, date], date] = {}
    visited: list[tuple[date, date]] = []
    for stat in sorted(set(periods)):
        window = _ann_window(stat, today)
        if not window:
            continue
        if any(a <= window[0] and window[1] <= b for a, b in visited):
            continue          # 一季报与年报的窗口重叠，别爬两遍
        out.update(crawl(*window))
        visited.append(window)
        # 公告爬取是全批最慢的一段（20 个报告期上千页），窗口粒度就是天然的进度条。
        print(f"  ... 公告窗 {window[0]}~{window[1]} 翻完，累计 {state['pages']} 页",
              flush=True)
    return out, state["pages"]


def _ann_page(post: PostTransport, page: int, start: date, stop: date) -> dict:
    form = {"pageNum": page, "pageSize": ANN_PAGESIZE, "column": "szse",
            "tabName": "fulltext", "plate": "", "stock": "", "searchkey": "",
            "secid": "", "category": CATS, "trade": "",
            "seDate": f"{start.isoformat()}~{stop.isoformat()}",
            "sortName": "", "sortType": "", "isHLTitle": "true"}
    raw = post(ANN_URL, form)
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise SourceError(f"公告接口响应不是 JSON：{raw[:80]!r}") from exc


def _fetch_one(code: str, wanted: set[date], *, get: GetTransport, retries: int,
               pause: float) -> tuple[str, list[dict], list[dict], list[str], list[str]]:
    income = _periods(_ask(INCOME_EP, code, get, retries))
    if pause:
        time.sleep(pause)
    balance = _periods(_ask(BALANCE_EP, code, get, retries))
    if pause:
        time.sleep(pause)
    # 现金流表与利润表同一次取数就能出两个比率：多打一次请求，换一张独立数据集。
    cash = _periods(_ask(CASH_EP, code, get, retries))
    if pause:
        time.sleep(pause)
    share_rows = _shares(_ask_records(SHARES_EP, code, get, retries, kinds=False))
    if not income and not balance:
        return code, [], [], [], []
    degenerate: list[str] = []
    fallback: list[str] = []
    rows = fundamentals_for(code, wanted, income, balance, share_rows,
                           degenerate=degenerate, fallback=fallback)
    cash_rows = cashflow_for(code, wanted, cash, income)
    return code, rows, cash_rows, degenerate, fallback


def fetch_quarters(codes: Sequence[str], quarters: Sequence[tuple[int, int]], *,
                   workers: int = WORKERS, transport: GetTransport | None = None,
                   post: PostTransport | None = None, pause: float = PAUSE_SECONDS,
                   budget: float | None = BUDGET, retries: int = RETRIES,
                   with_dates: bool = True, today: date | None = None) -> Run:
    """取回 `quarters` 这些报告期的财务行。取不到的**分类记数**，绝不返半份当整份。

    `transport/post=None` 才走网络（默认值不能写死函数引用，否则测试替换不掉）。
    """
    started = time.time()
    get = transport or _default_get
    wanted = {stat_of(year, quarter) for year, quarter in quarters}
    if not wanted:
        raise SourceError("报告期窗口为空：没有要补的季度")
    codes = [str(c).zfill(6) for c in codes]
    run = Run(frame=pd.DataFrame(), periods=sorted(wanted))

    rows: list[dict] = []
    cash_rows: list[dict] = []
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = {pool.submit(_fetch_one, code, wanted, get=get, retries=retries,
                           pause=pause): code for code in codes}
    deadline = None if budget is None else started + budget
    done: set = set()
    pending: set = set(futures)
    next_mark = PROGRESS_EVERY
    while pending:
        left = None if deadline is None else max(0.0, deadline - time.time())
        finished, pending = wait(pending, timeout=left)
        if not finished and pending:
            run.budget_hit = True
            for future in pending:
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            run.failed.extend(futures[f] for f in list(pending)[:20])
            raise BudgetExceeded(
                f"{budget:.0f}s 内只完成 {len(done)}/{len(codes)} 只，"
                f"剩下 {len(pending)} 只没取：源端变慢或被限速，调小 workers 重跑")
        for future in finished:
            done.add(future)
            code = futures[future]
            try:
                _code, code_rows, code_cash, degenerate, fallback = future.result()
            except UnknownCode:
                run.unknown.append(code)
                continue
            except Exception as exc:  # noqa: BLE001 - 单只失败不能拖垮整批
                run.failed.append(f"{code}({type(exc).__name__}: {exc})")
                continue
            run.degenerate.extend(degenerate)
            run.fallback.extend(fallback)
            if not code_rows:
                run.missing.append(code)
            rows.extend(code_rows)
            cash_rows.extend(code_cash)
        if len(done) >= next_mark:
            # 全市场回补要跑一小时，而"跑到哪儿了"必须能在日志里看见：没有这一行，
            # 一个卡住不动的进程和一个正常慢跑的进程长得一模一样。
            print(f"  ... 已取 {len(done):,}/{len(codes):,} 只，"
                  f"{time.time() - started:.0f}s", flush=True)
            # 直接跳到下一个整百位：最后一批 future 会一次全回来，逐个补打会把同一
            # 个数字重复 9 遍（实测），看起来像卡住了。
            next_mark = (len(done) // PROGRESS_EVERY + 1) * PROGRESS_EVERY
    pool.shutdown(wait=True)

    frame = pd.DataFrame(rows)
    cash = pd.DataFrame(cash_rows)
    if frame.empty and cash.empty:
        run.elapsed = time.time() - started
        return run
    dates: dict = {}
    if with_dates:
        dates, run.ann_pages = ann_dates(sorted(wanted), post=post, pause=pause,
                                         budget=budget, today=today)
    run.frame = _finish_frame(frame, FUNDAMENTAL_COLUMNS, dates, run,
                              date_aware=with_dates)
    run.cash = _finish_frame(cash, CASHFLOW_COLUMNS, dates, run,
                             date_aware=with_dates)
    run.elapsed = time.time() - started
    return run


def _finish_frame(frame: pd.DataFrame, columns: Sequence[str], dates: dict,
                  run: "Run", *, date_aware: bool) -> pd.DataFrame:
    """贴公告日、去无公告日的行、按 (code, 报告期) 去重。两张表同一步、同一份公告日。

    现金流与三表是同一份定期报告，公告日当然相同——所以这里共用 `dates`，不另爬一遍。

    `date_aware` 与 `dates` 是两件事：**爬了但一条都没找到**（`dates` 为空）时，所有
    行都得按"缺公告日"丢掉并记数；只有"这次根本没爬公告"（`date_aware=False`）才跳过
    这一步。把两者混成一个 `if dates:`，那天源端一份公告都爬不到，行会带着空公告日
    混进缓存——PIT 上等于用未来数据。
    """
    if frame.empty:
        return frame
    if date_aware:
        keys = list(zip(frame["code"], frame["stat_date"]))
        frame = frame.assign(ann_date=[dates.get(k) for k in keys])
        no_date = frame["ann_date"].isna()
        run.undated = sorted(set(run.undated) | set(frame.loc[no_date, "code"]))
        frame = frame[~no_date]
    frame["code"] = frame["code"].astype(str).str.zfill(6)
    for col in ("ann_date", "stat_date"):
        if col in frame.columns:
            frame[col] = pd.to_datetime(frame[col], errors="coerce").dt.normalize()
    frame = frame.reindex(columns=[c for c in columns if c in frame.columns])
    if "code" in frame.columns:
        frame = (frame.sort_values(["code", "stat_date"])
                      .drop_duplicates(["code", "stat_date"], keep="last")
                      .reset_index(drop=True))
    return frame


def compare_frame(cache: pd.DataFrame, fresh: pd.DataFrame, *,
                  fields: Sequence[str] = ("roe_ttm", "debt_ratio", "eps_ttm", "bps",
                                           "total_share", "float_share"),
                  tolerance: float = 0.01, limit: int = 10) -> dict:
    """新取的行与缓存逐 (code, 报告期) 比。**只读**。

    这份报告要回答的不是"有没有差别"，而是"差别是不是同一个口径"：同一口径下
    重算两次只应有浮点噪声（`bps` 因旧口径用**平均**权益，允许 1% 以内），
    若中位数就偏了 10%，那是换口径而不是换来源。
    """
    if cache is None or cache.empty:
        raise SourceError("缓存里没有财务行，没法对账")
    bugs: dict[str, list[dict]] = {}
    counts: dict[str, int] = {}
    stats: dict[str, dict] = {}
    left = cache.copy()
    right = fresh.copy()
    for frame in (left, right):
        frame["code"] = frame["code"].astype(str).str.zfill(6)
        frame["stat_date"] = pd.to_datetime(frame["stat_date"], errors="coerce").dt.normalize()
    merged = left.merge(right, on=["code", "stat_date"], how="inner",
                        suffixes=("_cache", "_new"))
    for col in fields:
        cache_col, new_col = f"{col}_cache", f"{col}_new"
        if cache_col not in merged.columns or new_col not in merged.columns:
            continue          # 这一列有一侧根本没有：不冒充"0 处不一致"
        a = pd.to_numeric(merged[cache_col], errors="coerce")
        b = pd.to_numeric(merged[new_col], errors="coerce")
        both = a.notna() & b.notna()
        if not both.any():
            counts[col] = 0
            continue
        rel = (b[both] - a[both]).abs() / a[both].abs().where(a[both].abs() > 0, 1.0)
        bad = merged[both][rel > tolerance]
        counts[col] = int(len(bad))
        stats[col] = {"n": int(both.sum()), "median_rel": float(rel.median()),
                      "p95_rel": float(rel.quantile(0.95)), "max_rel": float(rel.max()),
                      "cache_missing": int((a.notna() & b.isna()).sum()),
                      "new_missing": int((a.isna() & b.notna()).sum())}
        bugs[col] = [{"code": r["code"], "stat_date": str(r["stat_date"])[:10],
                      "cache": r[cache_col], "new": r[new_col]}
                     for _, r in bad.head(limit).iterrows()]
    cache_keys = set(zip(left["code"], left["stat_date"]))
    new_keys = set(zip(right["code"], right["stat_date"]))
    return {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "cache_rows": int(len(left)), "new_rows": int(len(right)),
        "matched": int(len(merged)),
        "only_in_cache": len(cache_keys - new_keys),
        "only_in_new": len(new_keys - cache_keys),
        "tolerance": tolerance, "mismatch_counts": counts,
        "stats": stats, "mismatch_samples": bugs,
    }


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _parse_quarters(text: str) -> list[tuple[int, int]]:
    out = []
    for token in text.split(","):
        token = token.strip().upper()
        if not token:
            continue
        if "Q" not in token:
            raise ValueError(f"季度记法应为 YYYYQn，收到 {token!r}")
        year_s, q_s = token.split("Q", 1)
        quarter = int(q_s)
        if quarter not in (1, 2, 3, 4):
            raise ValueError(f"季度只能是 1~4，收到 {token!r}")
        out.append((int(year_s), quarter))
    if not out:
        raise ValueError("季度窗口为空")
    return sorted(set(out))


def main(argv: Sequence[str] | None = None) -> int:
    """单只冒烟：把一只股票的若干报告期摊出来看，不做任何写回。

        .\\.venv\\Scripts\\python.exe -m data.sources.cninfo_fin --code 000001 --quarters 2026Q3
    """
    parser = argparse.ArgumentParser(prog="data.sources.cninfo_fin",
                                     description="巨潮三表 → 季频财务（只读冒烟）")
    parser.add_argument("--code", action="append", required=True, help="6 位代码，可重复")
    parser.add_argument("--quarters", required=True, help="逗号分隔的 YYYYQn")
    parser.add_argument("--no-dates", action="store_true", help="不爬公告日（只为看数）")
    parser.add_argument("--json", default=None, help="把结果另存一份 JSON")
    args = parser.parse_args(argv)
    try:
        quarters = _parse_quarters(args.quarters)
        run = fetch_quarters(args.code, quarters, with_dates=not args.no_dates)
    except (SourceError, ValueError) as exc:
        print(f"取数失败：{type(exc).__name__}: {exc}")
        return 1
    print(f"报告期 {[str(d) for d in run.periods]}，{len(run.frame)} 行，" +
          f"耗时 {run.elapsed:.1f}s")
    if not run.frame.empty:
        with pd.option_context("display.width", 200, "display.max_columns", 20):
            print(run.frame.to_string(index=False))
    print("账目：", json.dumps(run.summary(), ensure_ascii=False))
    if args.json:
        _write_json(Path(args.json), run.evidence())
    return 0 if not run.failed else 3


if __name__ == "__main__":
    sys.exit(main())
