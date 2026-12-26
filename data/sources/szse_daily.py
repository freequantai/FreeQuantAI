# Copyright https://aquantai.hongsu.top/

"""深交所「股票行情」公开报表：只读第二来源，用于对账，不进决策链。

**为什么要它。** 19:00 那一跳只有一个上游（交易所自己）。拿两份同源缓存互比
看不出"源端改过数"——两边同源，同一个错误会在两处长得一模一样。
"和我们没有共同上游"的核对对象，目前只有交易所自己公开的报表。

**三条边界，都是从坑里来的。**

1. **不进决策链。** 不写 `prices`、不写账本、不写任何策略读的东西。和
   `data/realtime.py` 同一个道理：多一个来源参与决策，账本就不可复现了。
2. **空结果必须报错。** 2026-11-28 实测：参数不对时接口返回 `error: null` +
   `recordcount: 0`，和"这天休市"完全同形。谁把 0 行当"没有数据"，谁就会在
   某天静默落一份空、并且所有检查都绿。所以这里拿不到行就抛 `EmptyResponse`。
3. **页数与条数必须自洽。** `recordcount` 是服务端自己报的总数，取回来必须正好这么多；
   对不上就是 `IncompleteResponse`。分页接口最常见的错法不是报错，是少给你一页。

**参数没有文档。** 报表接口的 `conditions` 会自描述有哪些查询项（`txtDMorJC`、
`txtBeginDate`、`TABKEY`…），但哪个组合真能返回行只能试。`discover()` 就是这件事：
把每组的结果如实报出来，命中就停。命中结果不写死在代码里，而是记进证据——下次先从
上一次命中的那组开始试。2026-11-28 实测可用的一组是
`1815_stock_snapshot` + `txtBeginDate=day&txtEndDate=day`（深市 2,943 行、295 页）。

**一天约 5 分钟。** 服务端每页固定 10 行，`PAGESIZE` 参数无效；2,943 行 = 295 页，
逐页留 1 秒间隔。当夜间对账可以接受，当主源不能——这也是它不进决策链的原因之一。

用法：

    .\\.venv\\Scripts\\python.exe -m data.sources.szse_daily --probe 2026-11-27
    .\\.venv\\Scripts\\python.exe -m data.sources.szse_daily --compare 2026-11-27
    # 证据已落盘时换一份缓存复算（比如对发布副本），秒级，不再爬
    .\\.venv\\Scripts\\python.exe -m data.sources.szse_daily --compare-from 2026-11-27 `
        --cache data_store/cache
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

import pandas as pd

REPORT_URL = "https://www.szse.cn/api/report/ShowReport/data"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.szse.cn/"}
TIMEOUT = 20.0
PAUSE_SECONDS = 1.0
# 服务端每页固定 10 行（`PAGESIZE` 参数无效，实测 100/500 都被忽略），深市约 2,900 只
# 就是 295 页；逐页 1 秒 ≈ 5 分钟。这是这个来源的真实成本，写在代码里而不是等以后
# 有人发现"对账怎么跑了五分钟"。上限留到 800：市场变大时不该先去改上限。
MAX_PAGES = 800
# 整批墙钟预算。分页是串行的，所以"每页 TIMEOUT × MAX_PAGES"最差是 4 小时以上；
# 2026-11-28 实测，同一天连着整份重爬几次之后，单页从 0.21s 掉到 2s 以上，一份就
# 超过 20 分钟——那时 19:00 那一跳既不成功也不报错，值守只看到"还没跑完"。
BUDGET = 900.0

# 取数侧目录：证据写在这里（`--cache` 的默认值也是它）。发布副本与它不同目录，
# 复算时要在两边找当日的落盘文件。
STAGING_CACHE = Path("research/cache")

COL_DATE, COL_CODE, COL_NAME = "jyrq", "zqdm", "zqjc"
COL_PREV, COL_OPEN, COL_HIGH, COL_LOW, COL_CLOSE = "qss", "ks", "zg", "zd", "ss"
COL_PCT, COL_VOL, COL_AMT = "sdf", "cjgs", "cjje"
NULLS = {"", "--", "-", "null", "None", "nan"}

# (catalogid, tabkey, 日期参数名, 取值方式)。方式 "day" 只传一个日期，
# "range" 传 [day, day] 区间。2026-11-28 实测：`1815_stock_snapshot` 必须给起止两个
# 日期，只给一个会回"请指定日期后再进行查询"；`1815_stock` 则对两种用法都回 0 行。
# 能用的那一组排在最前，其余留着当"这只接口换过写法"的证据。
CANDIDATES: tuple[tuple[str, str, str, str], ...] = (
    ("1815_stock_snapshot", "tab1", "txtBeginDate", "range"),
    ("1815_stock_snapshot", "tab1", "txtBeginDate", "day"),
    ("1815_stock", "tab1", "txtBeginDate", "range"),
)

Transport = Callable[[str], bytes]


class SourceError(RuntimeError):
    """取数失败。区别于"这天没有数据"，后者不存在——没数据也要靠 recordcount 说话。"""


class EmptyResponse(SourceError):
    """接口正常返回、但没有行：参数不对、或这天确实休市，两者在这里不可区分。"""


class IncompleteResponse(SourceError):
    """取回的行数与服务端自报的 recordcount 不一致。"""


def _default_transport(url: str) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def _url(catalog: str, tabkey: str, date_param: str, mode: str, day: str,
         page: int) -> str:
    params = {
        "SHOWTYPE": "JSON",
        "CATALOGID": catalog,
        "TABKEY": tabkey,
        "PAGENO": str(page),
        date_param: day,
    }
    if mode == "range":
        params["txtEndDate"] = day
    query = "&".join(f"{k}={urllib.parse.quote(str(v), safe='')}" for k, v in params.items())
    return f"{REPORT_URL}?{query}"


def _block(raw: bytes, tabkey: str) -> dict:
    """从报表响应里挑出要的那一块。多 tab 的响应返回的是数组，别按位置取。"""
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise SourceError(f"响应不是 JSON：{raw[:80]!r}") from exc
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list) or not payload:
        raise SourceError(f"响应结构不认识：{str(payload)[:120]}")
    for block in payload:
        meta = (block or {}).get("metadata") or {}
        if str(meta.get("tabkey", "")) == tabkey:
            return block
    raise SourceError(f"响应里没有 {tabkey} 这一块：{[ (b.get('metadata') or {}).get('tabkey') for b in payload ]}")


def _query(day: str, combo: tuple[str, str, str, str], page: int,
           transport: Transport) -> tuple[dict, bytes]:
    catalog, tabkey, date_param, mode = combo
    raw = transport(_url(catalog, tabkey, date_param, mode, day, page))
    return _block(raw, tabkey), raw


@dataclass
class Probe:
    """一组 (catalog, 日期参数) 的试问结果。error 与 rows 同时记录，不合并。"""

    catalog: str
    tabkey: str
    date_param: str
    mode: str
    error: str | None
    recordcount: int
    pagecount: int
    pagesize: int
    rows: int
    sample_keys: list[str]

    @property
    def combo(self) -> tuple[str, str, str, str]:
        return (self.catalog, self.tabkey, self.date_param, self.mode)

    def line(self) -> str:
        state = "ERROR " + self.error if self.error else f"rows={self.rows}"
        return (f"  {self.catalog}/{self.tabkey} {self.date_param}={self.mode}"
                f"  recordcount={self.recordcount}  {state}")


def discover(day: str, *, transport: Transport | None = None,
             pause: float = PAUSE_SECONDS,
             candidates: Sequence[tuple[str, str, str, str]] = CANDIDATES) -> list[Probe]:
    """逐个组合试第一页，把所有结果都留下。命中不提前退出——"哪几组都通"本身是信息。

    `transport=None` 才取真实网络：默认值不能写成 `_default_transport`，那样函数定义
    那一刻就把引用钉死了，测试里替换 `_default_transport` 不起作用，单测会真联网。
    """
    transport = transport or _default_transport
    out: list[Probe] = []
    for i, combo in enumerate(candidates):
        if i and pause:
            time.sleep(pause)
        try:
            block, _raw = _query(day, combo, 1, transport)
            meta = block.get("metadata") or {}
            rows = block.get("data") or []
            out.append(Probe(
                catalog=combo[0], tabkey=combo[1], date_param=combo[2], mode=combo[3],
                error=(str(block["error"]) if block.get("error") else None),
                recordcount=int(meta.get("recordcount") or 0),
                pagecount=int(meta.get("pagecount") or 0),
                pagesize=int(meta.get("pagesize") or 0),
                rows=len(rows),
                sample_keys=sorted(rows[0].keys()) if rows else [],
            ))
        except Exception as exc:  # noqa: BLE001 - 试问阶段所有失败都要如实记下
            out.append(Probe(combo[0], combo[1], combo[2], combo[3],
                             error=f"{type(exc).__name__}: {exc}",
                             recordcount=0, pagecount=0, pagesize=0, rows=0,
                             sample_keys=[]))
    return out


@dataclass
class Report:
    day: str
    combo: tuple[str, str, str, str]
    recordcount: int
    pagesize: int
    pagecount: int
    rows: list[dict]
    sha256: str
    fetched_at: str
    warnings: list[str]

    def to_prices(self) -> pd.DataFrame:
        return to_prices(self.rows, self.day)

    def evidence(self) -> dict:
        catalog, tabkey, date_param, mode = self.combo
        return {
            "schema": 1,
            "kind": "szse",
            "at": self.fetched_at,
            "source": "www.szse.cn",
            "transport": f"{REPORT_URL}（分页 JSON 报表）",
            "params": {"catalog": catalog, "tabkey": tabkey,
                       date_param: self.day, "mode": mode,
                       "pagesize": self.pagesize, "pagecount": self.pagecount},
            "result": {"recordcount": self.recordcount, "rows": len(self.rows)},
            "content_sha256": self.sha256,
            "verdict": "ok" if len(self.rows) == self.recordcount else "incomplete",
            "warnings": self.warnings,
        }


def fetch_day(day: str, *, transport: Transport | None = None,
              pause: float = PAUSE_SECONDS, combo: tuple[str, str, str, str] | None = None,
              probes: Sequence[Probe] | None = None,
              budget: float | None = BUDGET) -> Report:
    """按天取回全量行。取不全就抛异常，绝不返回"看起来还行"的半份。"""
    started = time.time()
    transport = transport or _default_transport
    if combo is None:
        probes = list(probes) if probes is not None else discover(
            day, transport=transport, pause=pause)
        usable = [p for p in probes if not p.error and p.rows > 0]
        if not usable:
            detail = "\n".join(p.line() for p in probes) or "（没有可试的组合）"
            raise EmptyResponse(f"{day} 没有任何一组参数取到行：\n{detail}")
        combo = usable[0].combo

    first, raw = _query(day, combo, 1, transport)
    if first.get("error"):
        raise SourceError(f"{combo[0]} 报错：{first['error']}")
    meta = first.get("metadata") or {}
    recordcount = int(meta.get("recordcount") or 0)
    pagesize = int(meta.get("pagesize") or 0)
    pagecount = int(meta.get("pagecount") or 0)
    rows = list(first.get("data") or [])
    if recordcount == 0 or not rows:
        raise EmptyResponse(f"{day} 用法 {combo} 返回 0 行（休市与参数错无法区分，不落盘）")
    if pagesize <= 0 or pagecount <= 0:
        raise IncompleteResponse(f"分页信息不完整：pagesize={pagesize} pagecount={pagecount}")
    if pagecount > MAX_PAGES:
        raise IncompleteResponse(f"页数 {pagecount} 超过上限 {MAX_PAGES}，怀疑分页参数异常")

    digest = hashlib.sha256(raw)
    seen_pages = 1
    for page in range(2, pagecount + 1):
        if budget is not None and time.time() - started >= budget:
            raise IncompleteResponse(
                f"{budget:.0f}s 内只取到 {seen_pages}/{pagecount} 页（{len(rows):,} 行）："
                f"源端在限速。错开时段重跑或调小 pause，不要把它当成'市场就这么多行'")
        if pause:
            time.sleep(pause)
        block, page_raw = _query(day, combo, page, transport)
        if block.get("error"):
            raise SourceError(f"第 {page} 页报错：{block['error']}")
        chunk = block.get("data") or []
        if not chunk:
            raise IncompleteResponse(f"第 {page}/{pagecount} 页是空的（已有 {len(rows)} 行）")
        rows.extend(chunk)
        digest.update(page_raw)
        seen_pages += 1

    warnings: list[str] = []
    if len(rows) != recordcount:
        raise IncompleteResponse(
            f"取回 {len(rows)} 行，服务端自报 {recordcount} 行（{seen_pages}/{pagecount} 页）")
    if len(rows) > pagecount * pagesize:
        warnings.append(f"行数 {len(rows)} 超过 页数×每页 {pagecount * pagesize}")
    other_days = sorted({str(r.get(COL_DATE)) for r in rows if str(r.get(COL_DATE)) != day})
    if other_days:
        # 区间用法可能把相邻交易日也带回来：不当错误，但必须写进证据。
        warnings.append(f"返回行里混有非当日交易日：{other_days[:5]}")
        rows = [r for r in rows if str(r.get(COL_DATE)) == day]
    return Report(day=day, combo=combo, recordcount=recordcount, pagesize=pagesize,
                  pagecount=pagecount, rows=rows,
                  sha256=digest.hexdigest(),
                  fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                  warnings=warnings)


def _num(value) -> float:
    """报表里的数字是字符串，停牌/无成交是 `--`。返回 NaN 而不是 0：
    0 元成交和"没有成交"在量额上是两件事。

    千分位逗号必须去掉（`"21,229.92"`）。漏了这一步 `float()` 会抛 ValueError，而
    按"解析失败就是空"的写法会把它吞成 NaN——整表量额全空、对账报 100% 不一致，
    看起来像源端坏了。
    """
    text = "" if value is None else str(value).strip().replace(",", "")
    if text in NULLS:
        return float("nan")
    try:
        return float(text)
    except ValueError:
        return float("nan")


def to_prices(rows: Sequence[dict], day: str | None = None) -> pd.DataFrame:
    """报表行 → 与 `prices.parquet` 同名同单位的列。

    单位是这一步唯一的坑：报表给的是万股/万元，缓存里是股/元。差 10,000 倍不会报错，
    只会让对账把所有行都判成不一致。
    """
    records = []
    for row in rows:
        code = str(row.get(COL_CODE) or "").strip()
        if not code:
            continue
        records.append({
            "date": pd.Timestamp(str(row.get(COL_DATE) or day)),
            "code": code,
            "prev_close_raw": _num(row.get(COL_PREV)),
            "open": _num(row.get(COL_OPEN)),
            "high": _num(row.get(COL_HIGH)),
            "low": _num(row.get(COL_LOW)),
            "close_raw": _num(row.get(COL_CLOSE)),
            "volume": _num(row.get(COL_VOL)) * 10_000,
            "amount": _num(row.get(COL_AMT)) * 10_000,
        })
    frame = pd.DataFrame(records)
    if frame.empty:
        return frame
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.normalize()
    return frame.dropna(subset=["date"]).reset_index(drop=True)


PRICE_TOLERANCE = 0.005           # 报表是两位小数；半个最小报价单位之内不算差异
RELATIVE_TOLERANCE = 0.01         # 量额用相对差：1 万股 = 10,000 股，绝对差没有意义


def compare_frame(cache: Path, theirs: pd.DataFrame, day: str, *,
                  source: str = "szse", sha256: str = "", limit: int = 10,
                  label: str = "szse",
                  price_columns: Sequence[str] = ("close_raw", "prev_close_raw")) -> dict:
    """与本地缓存逐只对账。**只读**：不写 parquet，不改任何东西。

    收的是已经加工好的行情表而不是 `Report`，这样"当日证据已落盘"时可以直接复算，
    不必再爬一遍：交易所报表按日归档，过期之后同一份就取不回来了，能复算的只有
    自己留的那一份。

    `label` 只影响报告里的键名（`szse_rows` / `only_in_szse` / 样本里的 `szse` 字段）。
    沪市（`sse_daily`）也用这一个函数，换成 `label="sse"`，对比逻辑一模一样的部分
    不该抄第二遍。

    `price_columns` 是要逐值比的价列：默认只比交易所直接给的两列。装配后的后复权
    四价（`close` / `open` / `high` / `low`）由 `exchange_day` 传进来一起比——它们
    不是"另一个来源的数字"，而是同一批行加工后的结果，差的每一分都说明推导错了。
    """
    from data.cache import ParquetStore

    if theirs is None or theirs.empty:
        raise EmptyResponse("第二来源没有可对账的行")
    theirs = theirs.copy()
    theirs["code"] = theirs["code"].astype(str).str.zfill(6)
    ours_all = ParquetStore(Path(cache)).frame("prices")
    ours_all["date"] = pd.to_datetime(ours_all["date"], errors="coerce").dt.normalize()
    ours_all["code"] = ours_all["code"].astype(str).str.zfill(6)
    ours = ours_all[ours_all["date"] == pd.Timestamp(day)]
    ours = ours[ours["code"].isin(set(theirs["code"]))]

    merged = theirs.merge(ours, on=["code", "date"], how="outer",
                          suffixes=(f"_{label}", "_ours"), indicator=True)
    both = merged[merged["_merge"] == "both"]
    left = sorted(merged.loc[merged["_merge"] == "left_only", "code"].astype(str))
    right = sorted(merged.loc[merged["_merge"] == "right_only", "code"].astype(str))
    issues: dict[str, list[dict]] = {col: [] for col in (*price_columns, "volume", "amount")}
    counts: dict[str, int] = {}
    for col in price_columns:
        a, b = both[f"{col}_{label}"], both[f"{col}_ours"]
        diff = (a - b).abs()
        bad = both[diff > PRICE_TOLERANCE]
        counts[col] = len(bad)
        if len(bad):
            issues[col] = [
                {"code": r["code"], label: r[f"{col}_{label}"], "ours": r[f"{col}_ours"]}
                for _, r in bad.head(limit).iterrows()]
    for col in ("volume", "amount"):
        a, b = both[f"{col}_{label}"].astype(float), both[f"{col}_ours"].astype(float)
        denom = a.abs().where(a.abs() > 0, 1.0)
        bad = both[((a - b).abs() / denom) > RELATIVE_TOLERANCE]
        counts[col] = len(bad)
        if len(bad):
            issues[col] = [
                {"code": r["code"], label: r[f"{col}_{label}"], "ours": r[f"{col}_ours"]}
                for _, r in bad.head(limit).iterrows()]
    return {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "day": day,
        "source": source,
        f"{label}_rows": len(theirs),
        "cache_rows": len(ours),
        "matched": len(both),
        f"only_in_{label}": len(left),
        "only_in_cache": len(right),
        # 只给个数没法行动："38 只本地没有"要能点出是哪 38 只，否则这份报告没人会跟进。
        f"only_in_{label}_sample": left[:20],
        "only_in_cache_sample": right[:20],
        # 计数与样本分开：样本受 `limit` 截断，计数不受。早先两者共用一份列表，
        # 于是"不一致 10 只"实际是"至少 10 只"——`limit` 的默认值 10 把真实数量盖住了，
        # 这正是这类报告最不该出的错（结论看着精确，其实是截断值）。
        "mismatch_counts": counts,
        "mismatch_samples": issues,
        "tolerances": {"price": PRICE_TOLERANCE, "relative": RELATIVE_TOLERANCE},
        "evidence_sha256": sha256,
        # 键要有，哪怕空：--compare 与 --compare-from 写出的报告结构得一样。
        "warnings": [],
    }


def compare(cache: Path, report: Report, *, limit: int = 10) -> dict:
    """`compare_frame` 的薄包装：从一份当日取数结果出发。"""
    result = compare_frame(cache, report.to_prices(), report.day,
                           source=f"szse:{report.combo[0]}", sha256=report.sha256,
                           limit=limit)
    result["warnings"] = report.warnings
    return result


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _write_rows(cache: Path, report: Report) -> Path | None:
    """把取回的行也落盘。

    只写 JSON 摘要的话，"只在深交所 38 只"这种结论下次要复核必须再爬 295 页；而
    交易所的报表是按日归档的，过期就取不到同一份。落成 parquet（2,943 行、几十 KB）
    就等于把当天的源端留了一份 —— 这是"自己抓、自己加工、自己落盘"里最难补的一环。
    """
    frame = report.to_prices()
    if frame.empty:
        return None
    from data.cache import atomic_write_frame

    path = Path(cache) / "evidence" / "szse" / f"{report.day}.parquet"
    atomic_write_frame(frame, path)
    return path


def _print_result(result: dict, out: Path) -> None:
    print(f"{result['day']} 对账：深交所 {result['szse_rows']:,} 行，"
          f"本地 {result['cache_rows']:,} 行，配对 {result['matched']:,}")
    print(f"  只在深交所 {result['only_in_szse']} 只，只在本地 {result['only_in_cache']} 只")
    if result["only_in_szse_sample"]:
        print(f"    深交所有、本地没有：{result['only_in_szse_sample']}")
    if result["only_in_cache_sample"]:
        print(f"    本地有、深交所没有：{result['only_in_cache_sample']}")
    for col, count in result["mismatch_counts"].items():
        print(f"  {col} 不一致 {count}")
        for row in result["mismatch_samples"][col][:5]:
            print(f"    {row}")
    print(f"  报告 {out}")


def _evidence_rows(cache: Path, day: str) -> Path:
    """当日的落盘证据。

    证据跟着**取数**写（暂存目录），而要对账的往往是**发布副本**，两份目录不同，
    所以先找 `--cache` 下，再找取数侧。找不到就报错：宁可让人先跑一次 --compare，
    也不要静默跳过——静默跳过等于"这一天没对账"却看着像对过。
    """
    for base in (Path(cache), STAGING_CACHE):
        path = Path(base) / "evidence" / "szse" / f"{day}.parquet"
        if path.exists():
            return path
    raise SourceError(f"没有 {day} 的落盘证据（找过 {cache} 与 {STAGING_CACHE}），"
                      f"先跑一次 --compare")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data.sources.szse_daily",
                                     description="深交所公开报表：只读第二来源")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--probe", metavar="DAY", help="试出哪组参数能取到行")
    group.add_argument("--fetch", metavar="DAY", help="取回一天并写证据")
    group.add_argument("--compare", metavar="DAY", help="取回一天并与本地缓存对账")
    group.add_argument("--compare-from", metavar="DAY",
                       help="用已落盘的当日证据 parquet 对账，不再爬网页")
    parser.add_argument("--cache", default="research/cache", help="对账用的本地缓存目录")
    parser.add_argument("--report-dir", default="reports", help="对账结果写哪儿")
    args = parser.parse_args(argv)

    try:
        if args.probe:
            probes = discover(args.probe)
            print(f"{args.probe} 试问结果：")
            for probe in probes:
                print(probe.line())
            usable = [p for p in probes if not p.error and p.rows > 0]
            if not usable:
                print("没有一组参数取到行——先别写解析，先修参数。")
                return 1
            print(f"可用：{usable[0].catalog}/{usable[0].tabkey} "
                  f"{usable[0].date_param}={usable[0].mode}"
                  f"（recordcount={usable[0].recordcount}）")
            return 0

        if args.fetch:
            report = fetch_day(args.fetch)
            cache = Path(args.cache)
            evidence = _write_json(cache / "evidence" / "szse" / f"{args.fetch}.json",
                                   report.evidence())
            rows = _write_rows(cache, report)
            print(f"取回 {len(report.rows):,} 行（服务端自报 {report.recordcount:,}），"
                  f"sha256={report.sha256[:16]}…")
            print(f"  证据 {evidence}")
            if rows:
                print(f"  行   {rows}")
            return 0

        if args.compare_from:
            # 复算用的是自己留的那一份：交易所报表按日归档，过期后同一份取不回来。
            day = args.compare_from
            rows_path = _evidence_rows(Path(args.cache), day)
            sha256 = ""
            meta = rows_path.with_suffix(".json")
            if meta.exists():
                sha256 = json.loads(meta.read_text(encoding="utf-8")).get("content_sha256", "")
            result = compare_frame(Path(args.cache), pd.read_parquet(rows_path), day,
                                   source="szse:evidence", sha256=sha256)
            out = _write_json(Path(args.report_dir) / f"szse_compare_{day}.json", result)
            _print_result(result, out)
            return 0

        report = fetch_day(args.compare)
        cache = Path(args.cache)
        _write_json(cache / "evidence" / "szse" / f"{args.compare}.json", report.evidence())
        _write_rows(cache, report)
        result = compare(cache, report)
        out = _write_json(Path(args.report_dir) / f"szse_compare_{args.compare}.json", result)
        _print_result(result, out)
        return 0
    except EmptyResponse as exc:
        print(f"没有数据（不等于失败）：{exc}")
        return 2
    except SourceError as exc:
        print(f"取数失败：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
