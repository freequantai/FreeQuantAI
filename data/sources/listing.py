# Copyright https://aquantai.hongsu.top/

"""交易所自己的上市公司名录：代码表不该是最后一个挂在第三方通道上的取数动作。

两条口子（2026-11-28 实测）：

* **沪市** `query.sse.com.cn/security/stock/getStockListData2.do`：JSONP + `pageHelp`
  分页，一行给 `SECURITY_CODE_A` / `COMPANY_ABBR` / `LISTING_DATE` / `LISTING_BOARD`。
  必须带 `Referer`，否则回 403 的 HTML。`pageHelp.pageSize=5000` 一次就把 1,604 只
  全给回来（服务端自己夹到 `pageSize=2000`，`pageCount=1`）。
* **深市** `www.szse.cn/api/report/ShowReport/data?CATALOGID=1110&TABKEY=tab1`：
  「A股列表」，**每页固定 20 行**（传 `PAGESIZE` 直接 403，这个坑先踩了），
  2,905 只 = 146 页。一行给 `agdm` / `agjc` / `agssrq` / `bk` / `sshymc`，
  连行业都有——`fetch_industry` 将来也能搬过来。

**只做加法，不改已有行。** 交易所的名单只有"现在还在上市"的票，退市股不在里面。
若按整表 `drop_duplicates(keep="last")` 合并，新名单会把老行的 `delist_date` 抹成空，
"已退市"就变成"在册"——这一步不会报错，只会让股票池慢慢把退市股算成可选。所以
`refresh()` 只把**池子里没有的代码**并进去，已有的行一个字段都不动。

**频率。** 名录一天变一两次（新股上市、退市摘牌），不必每跳都拉；19:00 那一跳只补行情。
深市 146 页约 1–2 分钟，放在周频或人工触发的那一步。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

import pandas as pd

SSE_URL = "http://query.sse.com.cn/security/stock/getStockListData2.do"
SSE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
               "Referer": "https://www.sse.com.cn/"}
SSE_PAGE_SIZE = 5000

SZSE_URL = "https://www.szse.cn/api/report/ShowReport/data"
SZSE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://www.szse.cn/market/stock/list/index.html"}
SZSE_CATALOG, SZSE_TAB, SZSE_PAGE_SIZE = "1110", "tab1", 20
PAUSE = 0.2

Transport = Callable[[str], bytes]
UNIVERSE_COLUMNS = ["code", "name", "list_date", "delist_date", "board"]


class SourceError(RuntimeError):
    """名录取不回来。"""


def _default_transport(url: str) -> bytes:
    headers = SSE_HEADERS if "sse.com.cn" in url and "szse" not in url else SZSE_HEADERS
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def _boards() -> tuple[str, ...]:
    """股票池要的板块。与 `research/fetch.py::fetch_universe` 同一条纪律：
    科创板（688）与北交所不进池，在源头就滤掉。"""
    return ("主板", "创业板")


def board_of(code: str) -> str:
    """按代码前缀定板块。刻意不复用 `research/data.py::board_of`：那一侧是"当脚本跑"
    的布局（顶层 `import config`），这边是包，导入必撞名（见 `data/update.py` 的注释）。"""
    code = str(code).zfill(6)
    if code.startswith(("300", "301")):
        return "创业板"
    if code.startswith("688"):
        return "科创板"
    if code.startswith(("000", "001", "002", "003", "600", "601", "603", "605")):
        return "主板"
    return "其他"


def _clean_name(text: str) -> str:
    """深市简称是 HTML（`<a …><u>万  科Ａ</u></a>`）：去标签、把多空格并成一个。"""
    plain = re.sub(r"<[^>]+>", "", str(text or ""))
    return re.sub(r"\s+", " ", plain).strip()


def _parse_jsonp(raw: bytes) -> dict:
    text = raw.decode("utf-8", "replace").strip()
    try:
        return json.loads(text[text.index("(") + 1: text.rindex(")")])
    except (ValueError, IndexError) as exc:
        raise SourceError(f"沪市名录响应不是 JSONP：{text[:80]!r}") from exc


def sse_listing(*, transport: Transport | None = None) -> pd.DataFrame:
    """沪市主板 A 股名录（一次请求）。"""
    transport = transport or _default_transport
    params = {"jsonCallBack": "jsonpCallback", "isPagination": "true", "stockCode": "",
              "csrcCode": "", "areaName": "", "stockType": "1",
              "pageHelp.cacheSize": "1", "pageHelp.beginPage": "1",
              "pageHelp.pageSize": str(SSE_PAGE_SIZE), "pageHelp.pageNo": "1"}
    payload = _parse_jsonp(transport(f"{SSE_URL}?{urllib.parse.urlencode(params)}"))
    page = payload.get("pageHelp") or {}
    rows = page.get("data") or []
    total = int(page.get("total") or 0)
    if not rows:
        raise SourceError("沪市名录返回 0 行（空与失败同形，不落盘）")
    if total and len(rows) != total:
        # 分页少给一页不会报错，只会让股票池少几只——这一条必须硬拦。
        raise SourceError(f"沪市名录只取到 {len(rows)} 行，服务端自报 {total} 行")
    frame = pd.DataFrame([{
        "code": str(r.get("SECURITY_CODE_A") or "").strip(),
        "name": str(r.get("COMPANY_ABBR") or "").strip(),
        "list_date": r.get("LISTING_DATE"),
    } for r in rows])
    return frame[frame["code"].str.len() == 6].reset_index(drop=True)


def szse_listing(*, transport: Transport | None = None, pause: float = PAUSE) -> pd.DataFrame:
    """深市 A 股名录（146 页，每页固定 20 行）。"""
    transport = transport or _default_transport
    rows: list[dict] = []
    total = pages = 0
    page = 1
    while True:
        query = urllib.parse.urlencode({"SHOWTYPE": "JSON", "CATALOGID": SZSE_CATALOG,
                                        "TABKEY": SZSE_TAB, "PAGENO": str(page)})
        raw = transport(f"{SZSE_URL}?{query}")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise SourceError(f"深市名录第 {page} 页不是 JSON：{raw[:80]!r}") from exc
        block = next((b for b in (payload if isinstance(payload, list) else [payload])
                      if str(((b or {}).get("metadata") or {}).get("tabkey")) == SZSE_TAB), None)
        if block is None:
            raise SourceError(f"深市名录第 {page} 页没有 {SZSE_TAB} 这一块")
        meta = block.get("metadata") or {}
        total = int(meta.get("recordcount") or 0)
        pages = int(meta.get("pagecount") or 0)
        chunk = block.get("data") or []
        if not chunk:
            raise SourceError(f"深市名录第 {page}/{pages} 页是空的（已有 {len(rows)} 行）")
        rows.extend(chunk)
        if page >= pages:
            break
        page += 1
        if pause:
            time.sleep(pause)
    if len(rows) != total:
        raise SourceError(f"深市名录取回 {len(rows)} 行，服务端自报 {total} 行")
    frame = pd.DataFrame([{
        "code": str(r.get("agdm") or "").strip(),
        "name": _clean_name(r.get("agjc")),
        "list_date": r.get("agssrq"),
        "board": str(r.get("bk") or "").strip(),
    } for r in rows])
    return frame[frame["code"].str.len() == 6].reset_index(drop=True)


def fetch(*, transport: Transport | None = None, pause: float = PAUSE) -> pd.DataFrame:
    """两市名录合成一张 `universe` 同列的表（未上市日期一律转成 NaT）。"""
    sh = sse_listing(transport=transport)
    sz = szse_listing(transport=transport, pause=pause)
    merged = pd.concat([sh, sz], ignore_index=True)
    merged["board"] = merged["code"].map(board_of)
    merged["list_date"] = pd.to_datetime(merged["list_date"], errors="coerce")
    merged["delist_date"] = pd.NaT
    merged = (merged[merged["board"].isin(_boards())]
              .drop_duplicates("code").sort_values("code").reset_index(drop=True))
    if merged.empty:
        raise SourceError("两市名录合起来是空的：板块过滤或字段名变了")
    return merged[UNIVERSE_COLUMNS]


def refresh(store, frame: pd.DataFrame | None = None, *,
            transport: Transport | None = None) -> dict:
    """把**池子里没有的代码**并进 `universe.parquet`。已有行一个字段都不动。"""
    frame = fetch(transport=transport) if frame is None else frame
    old = store.frame("universe") if store.has("universe") else pd.DataFrame(
        columns=UNIVERSE_COLUMNS)
    known = set(old["code"].astype(str).str.zfill(6))
    fresh = frame[~frame["code"].astype(str).str.zfill(6).isin(known)].copy()
    if not fresh.empty:
        merged = pd.concat([old, fresh], ignore_index=True).sort_values("code")
        store.replace("universe", merged.reset_index(drop=True))
    return {"listed": len(frame), "known": len(known), "added": len(fresh),
            "added_codes": sorted(fresh["code"].astype(str))[:20]}


def compare(store, frame: pd.DataFrame) -> dict:
    """名录 vs 本地股票池：该进池的没进、池里有而交易所没有的（多半是退市股）。"""
    old = store.frame("universe") if store.has("universe") else pd.DataFrame(
        columns=UNIVERSE_COLUMNS)
    known = set(old["code"].astype(str).str.zfill(6))
    listed = set(frame["code"].astype(str).str.zfill(6))
    missing = sorted(listed - known)
    extra = sorted(known - listed)
    return {"listed": len(listed), "known": len(known), "missing": missing,
            "missing_sample": missing[:20], "extra": len(extra),
            "extra_sample": extra[:20]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data.sources.listing",
                                     description="交易所上市公司名录 → universe")
    parser.add_argument("--cache", default="research/cache", help="universe.parquet 所在目录")
    parser.add_argument("--refresh", action="store_true", help="把新代码并进 universe（只加不改）")
    parser.add_argument("--out", default=None, help="把名录另存一份 parquet")
    args = parser.parse_args(argv)

    from data.cache import ParquetStore

    store = ParquetStore(Path(args.cache))
    try:
        frame = fetch()
    except SourceError as exc:
        print(f"名录取不回来：{exc}")
        return 1
    result = compare(store, frame)
    print(f"{datetime.now():%Y-%m-%d %H:%M} 交易所名录 {result['listed']:,} 只，"
          f"本地池子 {result['known']:,} 只")
    print(f"  该进池没进 {len(result['missing'])} 只：{result['missing_sample']}")
    print(f"  池里有、名录没有 {result['extra']} 只（退市股不会出现在名录里）："
          f"{result['extra_sample']}")
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
        print(f"  名录另存 {path}")
    if args.refresh:
        added = refresh(store, frame)
        print(f"  新增 {added['added']} 只：{added['added_codes']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
