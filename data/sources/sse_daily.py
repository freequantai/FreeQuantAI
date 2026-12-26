# Copyright https://aquantai.hongsu.top/

"""上交所「云行情」快照：沪市当天的开高低收，只读第二来源、也是未来的第一来源候选。

**为什么是这一个口。** 上交所的网页表格是服务端渲染的（`table_config.js`、`common_table.js`
里连一个 `sqlId` 都没有），`commonQuery.do` 的 sqlId 只能靠猜，猜错回的是 498 字节空壳
——能认出来，但空间太大。而交易所自己的 K 线图用的是云行情：

    GET http://yunhq.sse.com.cn:32041/v1/sh1/snap/600000
    {"code":"600000","date":20261127,"time":162901,
     "snap":["浦发银行",10.72,10.69,10.72,10.44,10.55,-0.17,-1.59,79873021,844421832,...]}

字段顺序没有文档，2026-11-28 拿我们缓存里 600000 当天的行逐位对出来的：
`[0]名称 [1]昨收 [2]开 [3]高 [4]低 [5]最新(=收盘) [6]涨跌 [7]涨跌幅 [8]成交量(股) [9]成交额(元)`。
对得上到分：缓存 close_raw=10.55、prev_close_raw=10.72、volume=79,873,024（差 3 股）、
amount=844,421,824（差 8 元）。

**两道闸门，缺一不可。** 这个接口永远回"最近一个交易时段"，不看你想要哪天：

* `date != day`：你要的那天不是最近一段行情——休市、或者你把日期写错了；
* `time < 150000`：还在盘中，你手里这个"最新价"不是收盘价。

不查这两条就会在 14:30 把盘中价当成日线收盘落盘。它看起来完全正常：四位小数、量额齐全、
涨跌幅自洽，比报错难查得多。所以两条都抛 `StaleSnapshot`，不落盘。

**和深交所的差别（都是好消息）。** 代码不存在回 HTTP 404，是干脆的错，不像深交所报表那样
`recordcount: 0` 与"休市"同形；单只 ~110 ms，1,700 只用 8 个并发约 0.6 分钟，深交所那边
反过来是 295 页、5 分钟。`snap` 还认得指数（`000001` 回上证指数），将来 `fetch_index` 也能搬过来。

**今天是"只读第二来源"，不是第一来源。** 理由和 `szse_daily` 一样：它不进决策链。
要接管 19:00 那一跳，还差三件事：代码表（现在仍来自 `universe`）、指数的复权口径、
以及一次"同一天两套数据全量比过"的彩排。

用法：

    .\\.venv\\Scripts\\python.exe -m data.sources.sse_daily --probe 600000
    .\\.venv\\Scripts\\python.exe -m data.sources.sse_daily --compare 2026-11-27 --limit 40
    .\\.venv\\Scripts\\python.exe -m data.sources.sse_daily --compare-from 2026-11-27
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

import numpy as np
import pandas as pd

SNAP_URL = "http://yunhq.sse.com.cn:32041/v1/sh1/snap/{code}"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.sse.com.cn/"}
TIMEOUT = 20.0
WORKERS = 8
RETRIES = 2
# 整批的墙钟预算。单次请求有 TIMEOUT、单只有 RETRIES，但两者相乘不构成上界：
# 2026-11-28 实测，云行情在并发高时会拒接新连接（8 条都卡在 SYN_SENT），
# 那时 1,700 × 3 × 20s 最差是几小时——19:00 那一跳会挂着不动，既不成功也不报错。
# 所以整批必须有一个"到点就认失败"的上界，让值守链路记一次明确的失败。
BUDGET = 900.0
# 收盘 15:00:00。早于这个时间的快照是盘中价，不是日线。
CLOSE_TIME = 150_000
# 停牌股会回上一交易日的快照。少量是正常的（一两只停牌），
# 超过这个比例说明日期问错了——那时的"整体可用"才是最危险的状态。
MAX_STALE_SHARE = 0.02
MIN_STALE_SLACK = 5

# snap 数组下标。命名直接写死在这里，因为这是唯一一处"下标 → 语义"的翻译，
# 散到各处就没人能核对第 5 位到底是收还是昨收了。
IDX_NAME, IDX_PREV, IDX_OPEN, IDX_HIGH, IDX_LOW = 0, 1, 2, 3, 4
IDX_LAST, IDX_VOL, IDX_AMT = 5, 8, 9

# 取数侧目录：证据写这里，与 `szse_daily` 共用同一套 `<cache>/evidence/<kind>/<日>`
STAGING_CACHE = Path("research/cache")

Transport = Callable[[str], bytes]


class SourceError(RuntimeError):
    """取数失败。"""


class NoSuchCode(SourceError):
    """HTTP 404：这只代码不存在或已摘牌。不是"今天没数据"。"""


class StaleSnapshot(SourceError):
    """快照的日期/时间不是你问的那一天收盘。落盘就等于编数据。"""


class IncompleteSnapshot(SourceError):
    """有代码不是 404 却没取到——少几行的"完整"比失败更难查。"""


def _default_transport(url: str) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise NoSuchCode(url.rsplit("/", 1)[-1]) from exc
        raise


@dataclass
class Quote:
    code: str
    date: int
    time: int
    name: str
    prev_close: float
    open: float
    high: float
    low: float
    last: float
    volume: float
    amount: float

    @classmethod
    def parse(cls, code: str, raw: bytes) -> Quote:
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise SourceError(f"{code} 响应不是 JSON：{raw[:80]!r}") from exc
        body = payload.get("snap") if isinstance(payload, dict) else None
        if not isinstance(body, list) or len(body) <= IDX_AMT:
            # 结构变了要立刻停：按位取值，少一位就会把成交额当成交量落下去。
            raise SourceError(f"{code} 快照结构不认识：{str(payload)[:120]}")
        return cls(
            code=str(payload.get("code") or code), date=int(payload["date"]),
            time=int(payload["time"]), name=str(body[IDX_NAME]),
            prev_close=float(body[IDX_PREV]), open=float(body[IDX_OPEN]),
            high=float(body[IDX_HIGH]), low=float(body[IDX_LOW]),
            last=float(body[IDX_LAST]), volume=float(body[IDX_VOL]),
            amount=float(body[IDX_AMT]),
        )


def snap(code: str, *, transport: Transport | None = None) -> tuple[Quote, bytes]:
    """问一只。`transport=None` 才走网络——默认值别写成 `_default_transport`，
    否则函数定义那一刻就把引用钉死了，测试里替换它不起作用。"""
    transport = transport or _default_transport
    raw = transport(SNAP_URL.format(code=code))
    return Quote.parse(code, raw), raw


@dataclass
class Report:
    day: str
    quotes: list[Quote]
    not_listed: list[str]
    suspended: list[str]
    sha256: str
    fetched_at: str
    workers: int

    def to_prices(self) -> pd.DataFrame:
        return to_prices(self.quotes, self.day)

    def evidence(self) -> dict:
        return {
            "schema": 1,
            "kind": "sse",
            "at": self.fetched_at,
            "source": "yunhq.sse.com.cn",
            "transport": f"{SNAP_URL}（逐只 JSON 快照）",
            "params": {"endpoint": "/v1/sh1/snap", "workers": self.workers,
                       "requested": len(self.quotes) + len(self.not_listed) + len(self.suspended)},
            "result": {"rows": len(self.quotes), "not_listed": len(self.not_listed),
                       "suspended": len(self.suspended)},
            "content_sha256": self.sha256,
            "verdict": "ok" if self.quotes else "empty",
            "warnings": ([f"停牌/未交易 {len(self.suspended)} 只：{self.suspended[:10]}"]
                         if self.suspended else []),
        }


def _ask(code: str, transport: Transport, retries: int) -> tuple[Quote | None, str, bytes]:
    """单只取一次（带重试）。返回 (quote, 状态, 原始字节)；状态 ∈ ok / 404 / error。"""
    last = ""
    for attempt in range(retries + 1):
        try:
            quote, raw = snap(code, transport=transport)
            return quote, "ok", raw
        except NoSuchCode:
            return None, "404", b""
        except Exception as exc:  # noqa: BLE001 - 重试后仍失败要原样上报
            last = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
    return None, f"error:{last}", b""


def fetch_day(day: str, codes: Iterable[str], *, transport: Transport | None = None,
              workers: int = WORKERS, retries: int = RETRIES,
              comparator: int | None = None,
              budget: float | None = BUDGET) -> Report:
    """把一天的快照全取回来。**少几只就抛异常**，不返回"看起来还行"的半份。"""
    transport = transport or _default_transport
    wanted = sorted({str(c).zfill(6) for c in codes})
    if not wanted:
        raise IncompleteSnapshot("没有要取的代码")

    # 用 `wait` 而不是逐个 `future.result()`：后者按提交顺序等，头部一只卡住就把后面
    # 全部堵死，墙钟预算也就无从执行。
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = {pool.submit(_ask, code, transport, retries): code for code in wanted}
    done, pending = wait(futures, timeout=budget)
    if pending:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        sample = "、".join(futures[f] for f in list(pending)[:5])
        raise IncompleteSnapshot(
            f"{budget:.0f}s 内只取回 {len(done)}/{len(wanted)} 只，"
            f"剩下 {len(pending)} 只没回（{sample}…）。并发太高时云行情会卡在握手，"
            f"降 workers 重跑，别把它当成源端没数据")
    pool.shutdown(wait=True)
    results: list[tuple[Quote | None, str, bytes]] = [f.result() for f in futures]

    quotes: list[Quote] = []
    not_listed: list[str] = []
    suspended: list[str] = []
    failed: dict[str, str] = {}
    digest = hashlib.sha256()
    want = int(pd.Timestamp(day).strftime("%Y%m%d"))

    for code, (quote, state, raw) in zip(wanted, results):
        if state == "404":
            not_listed.append(code)
            continue
        if quote is None:
            failed[code] = state
            continue
        if quote.time < CLOSE_TIME:
            raise StaleSnapshot(f"{code} 快照时间 {quote.time:06d} 早于收盘 "
                                f"{CLOSE_TIME:06d}：这是盘中价，不是 {day} 的收盘")
        if quote.date > want:
            raise StaleSnapshot(f"{code} 快照日期 {quote.date} 晚于 {day}")
        if quote.date < want:
            suspended.append(code)      # 这天没成交，快照停在上一交易日
            continue
        quotes.append(quote)
        digest.update(code.encode())
        digest.update(raw)

    if failed:
        shown = "、".join(f"{c}（{s}）" for c, s in sorted(failed.items())[:5])
        raise IncompleteSnapshot(f"{len(failed)} 只没取到：{shown}"
                                 f"{'…' if len(failed) > 5 else ''}")

    # 先判"整批日子对不对"，再判"一条都没有"：全批都是停牌时，前者才是真正的原因。
    slack = max(MIN_STALE_SLACK, int(MAX_STALE_SHARE * len(wanted)))
    if len(suspended) > slack:
        raise StaleSnapshot(
            f"{len(suspended)}/{len(wanted)} 只的快照不在 {day}——日期问错了吧？"
            f"（今天最多容忍 {slack} 只停牌）")
    if not quotes:
        raise IncompleteSnapshot(
            f"{day} 一行都没取到（404 {len(not_listed)} 只、停牌 {len(suspended)} 只）")
    if comparator is not None and len(quotes) < comparator * 0.9:
        raise IncompleteSnapshot(f"只取到 {len(quotes)} 行，不到对照数 {comparator} 的 90%")

    quotes.sort(key=lambda q: q.code)
    return Report(day=day, quotes=quotes, not_listed=sorted(not_listed),
                  suspended=sorted(suspended), sha256=digest.hexdigest(),
                  fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                  workers=max(1, workers))


def to_prices(quotes: Sequence[Quote], day: str | None = None) -> pd.DataFrame:
    """快照 → 与 `prices.parquet` 同名同单位的列（不复权）。

    只出 `close_raw` 不出 `close`：后复权由 `data.sources.hfq` 用"前收"滚出来，
    一步只做一件事。`prev_close` 是交易所给的**除权参考价**，正是滚因子要用的那一个。

    **停牌股要先把 0 改成空。** 2026-11-27 实测（600381、603398）：停牌那天
    快照给的是 `open=high=low=0`、`close=前收`、`volume=amount=0`。0 元不是价格——
    它会通过所有"低价股"筛选，让任何收益率算成 -100%，还会触发行情口径体检里
    `high ≥ max(open, close)` 的那条不变量。没有成交就是没有四价，落成空。
    """
    if not quotes:
        return pd.DataFrame(columns=["date", "code", "prev_close_raw", "open", "high",
                                     "low", "close_raw", "volume", "amount"])
    frame = pd.DataFrame([{
        "date": day or f"{q.date:08d}",
        "code": q.code,
        "prev_close_raw": q.prev_close,
        "open": q.open,
        "high": q.high,
        "low": q.low,
        "close_raw": q.last,
        "volume": q.volume,
        "amount": q.amount,
    } for q in quotes])
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.normalize()
    stalled = (frame["volume"] == 0) & (frame["open"] == 0)
    if stalled.any():
        frame.loc[stalled, ["open", "high", "low", "volume", "amount"]] = np.nan
    return frame.dropna(subset=["date"]).reset_index(drop=True)


def codes_from_cache(cache: Path, day: str, *, prefix: str = "60",
                     lookback: int = 5) -> list[str]:
    """从行情缓存里抄一份沪市代码表。

    **这是权宜之计，写在函数名上。** 正式链路的代码表该来自交易所自己的
    `security/stock/getStockListData2.do`（2026-11-28 实测可用，75 KB 一份），
    否则"取数不问第三方"只做到了一半——代码表还是缓存反过来喂的。
    眼下对账只需要"缓存里有的这一批"，用它足够。
    """
    path = Path(cache) / "prices.parquet"
    stamps = pd.read_parquet(path, columns=["date"])["date"].drop_duplicates().sort_values()
    cutoff = stamps[stamps < pd.Timestamp(day)].tail(lookback)
    if len(cutoff) == 0:
        raise SourceError(f"{cache} 里没有 {day} 之前的行情，拿不到代码表")
    frame = pd.read_parquet(
        path, columns=["date", "code"],
        filters=[("date", "in", [s.to_pydatetime() for s in cutoff])])
    codes = frame["code"].astype(str).str.zfill(6)
    return sorted(set(codes[codes.str.startswith(prefix)]))


DAY_K_URL = "http://yunhq.sse.com.cn:32041/v1/sh1/dayk/{code}"
# 日 K 的每一根：`[日, 开, 高, 低, 收, 量, 额]`。**没有前收**，所以它只能供指数用——
# 个股的后复权要靠 `snap` 的第 1 位（除权参考价），这一点决定了下面两条路的用途不同。
K_COLUMNS = ["date", "open", "high", "low", "close", "volume", "amount"]
# `end` 超出 total 会被夹到 total（实测 `begin=0&end=99999` → 5,319 根、2005 年起），
# 所以一次要全序列就够，不必先问 total 再问窗口——两跳变一跳。
K_SPAN = "?begin=0&end=999999"


def kline(code: str, *, transport: Transport | None = None) -> tuple[pd.DataFrame, bytes]:
    """一只日 K 的全序列。**没有前收**，只给指数用（见 `K_COLUMNS` 的注释）。"""
    transport = transport or _default_transport
    raw = transport(DAY_K_URL.format(code=code) + K_SPAN)
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise SourceError(f"{code} 日 K 不是 JSON：{raw[:80]!r}") from exc
    bars = payload.get("kline") if isinstance(payload, dict) else None
    if not isinstance(bars, list) or not bars:
        raise IncompleteSnapshot(
            f"{code} 日 K 是空的（total={payload.get('total') if isinstance(payload, dict) else '?'}）")
    if any(not isinstance(b, (list, tuple)) or len(b) != len(K_COLUMNS) for b in bars):
        # 结构一变就必须停：按位取值，少一位就是把成交额当成交量存进去。
        raise SourceError(f"{code} 日 K 结构不认识：{bars[0]!r}")
    frame = pd.DataFrame(bars, columns=K_COLUMNS)
    frame["date"] = pd.to_datetime(frame["date"].astype(str), format="%Y%m%d", errors="coerce")
    frame = frame.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
    for col in K_COLUMNS[1:]:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame.insert(1, "code", str(code).zfill(6))
    return frame, raw


def index_bars(codes: Iterable[str], start: str, stop: str, *,
               transport: Transport | None = None) -> pd.DataFrame:
    """基准指数的日收盘（`date` / `code` / `close`，与 `index.parquet` 同列）。

    走 `dayk` 而不是 `snap`：`snap` 只回最近一个时段，补不了多日缺口；`dayk` 一次给
    全序列，按区间切一刀就是了。指数不需要后复权，也就不需要那条只有 `snap` 才有的前收。

    区间内一行都没有时返回空帧而不是抛异常——当天休市是正常结论，由调用方判（与
    `szse_daily.fetch_day` 的"空即异常"不同：那边空与参数错同形，这边不含糊）。
    """
    transport = transport or _default_transport
    lo, hi = pd.Timestamp(start), pd.Timestamp(stop)
    frames = []
    for code in codes:
        frame, _ = kline(code, transport=transport)
        hit = frame[(frame["date"] >= lo) & (frame["date"] <= hi)]
        frames.append(hit[["date", "code", "close"]])
    if not frames:
        return pd.DataFrame(columns=["date", "code", "close"])
    return (pd.concat(frames, ignore_index=True)
            .drop_duplicates(["code", "date"]).sort_values(["code", "date"])
            .reset_index(drop=True))


def compare(cache: Path, report: Report, *, limit: int = 10) -> dict:
    """与本地缓存逐只对账。对比逻辑与深交所共用一份（`label` 只改报告键名）。"""
    from data.sources.szse_daily import compare_frame

    result = compare_frame(cache, report.to_prices(), report.day,
                           source="sse:snap", sha256=report.sha256, limit=limit,
                           label="sse")
    result["suspended"] = len(report.suspended)
    result["not_listed"] = len(report.not_listed)
    return result


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _write_rows(cache: Path, report: Report) -> Path | None:
    frame = report.to_prices()
    if frame.empty:
        return None
    from data.cache import atomic_write_frame

    path = Path(cache) / "evidence" / "sse" / f"{report.day}.parquet"
    atomic_write_frame(frame, path)
    return path


def _evidence_rows(cache: Path, day: str) -> Path:
    for base in (Path(cache), STAGING_CACHE):
        path = Path(base) / "evidence" / "sse" / f"{day}.parquet"
        if path.exists():
            return path
    raise SourceError(f"没有 {day} 的沪市落盘证据（找过 {cache} 与 {STAGING_CACHE}），"
                      f"先跑一次 --compare")


def _print_result(result: dict, out: Path | None) -> None:
    print(f"{result['day']} 对账：上交所 {result['sse_rows']:,} 行，"
          f"本地 {result['cache_rows']:,} 行，配对 {result['matched']:,}")
    print(f"  只在上交所 {result['only_in_sse']} 只，只在本地 {result['only_in_cache']} 只"
          f"（快照停在上一交易日 {result['suspended']} 只、404 {result['not_listed']} 只）")
    if result["only_in_sse_sample"]:
        print(f"    上交所有、本地没有：{result['only_in_sse_sample']}")
    if result["only_in_cache_sample"]:
        print(f"    本地有、上交所没有：{result['only_in_cache_sample']}")
    for col, count in result["mismatch_counts"].items():
        print(f"  {col} 不一致 {count}")
        for row in result["mismatch_samples"][col][:5]:
            print(f"    {row}")
    if out is not None:
        print(f"  报告 {out}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data.sources.sse_daily",
                                     description="上交所云行情快照：沪市只读来源")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--probe", metavar="CODE", help="问一只，把字段与原始数组打出来")
    group.add_argument("--fetch", metavar="DAY", help="取回一天并写证据")
    group.add_argument("--compare", metavar="DAY", help="取回一天并与本地缓存对账")
    group.add_argument("--compare-from", metavar="DAY",
                       help="用已落盘的当日证据 parquet 对账，不再逐只请求")
    parser.add_argument("--cache", default=str(STAGING_CACHE), help="对账用的本地缓存目录")
    parser.add_argument("--report-dir", default="reports", help="对账结果写哪儿")
    parser.add_argument("--limit", type=int, default=0,
                        help="只取前 N 只（冒烟用；0 表示全量）")
    parser.add_argument("--workers", type=int, default=WORKERS)
    args = parser.parse_args(argv)

    try:
        if args.probe:
            quote, raw = snap(args.probe)
            payload = json.loads(raw)
            print(f"{quote.code} {quote.name} {quote.date} {quote.time:06d}")
            for i, value in enumerate(payload["snap"][:10]):
                print(f"  [{i}] {value}")
            print(f"解析：昨收 {quote.prev_close} 开 {quote.open} 高 {quote.high} "
                  f"低 {quote.low} 收 {quote.last} 量 {quote.volume:,.0f} "
                  f"额 {quote.amount:,.0f}")
            return 0

        if args.compare_from:
            day = args.compare_from
            rows_path = _evidence_rows(Path(args.cache), day)
            sha256 = ""
            meta = rows_path.with_suffix(".json")
            if meta.exists():
                sha256 = json.loads(meta.read_text(encoding="utf-8")).get("content_sha256", "")
            frame = pd.read_parquet(rows_path)
            from data.sources.szse_daily import compare_frame

            result = compare_frame(Path(args.cache), frame, day, source="sse:evidence",
                                   sha256=sha256, label="sse")
            result["suspended"] = 0
            result["not_listed"] = 0
            out = _write_json(Path(args.report_dir) / f"sse_compare_{day}.json", result)
            _print_result(result, out)
            return 0

        codes = codes_from_cache(Path(args.cache), args.fetch or args.compare)
        if args.limit:
            codes = codes[:args.limit]
        report = fetch_day(args.fetch or args.compare, codes, workers=args.workers)
        cache = Path(args.cache)
        _write_json(cache / "evidence" / "sse" / f"{report.day}.json", report.evidence())
        rows = _write_rows(cache, report)
        print(f"取回 {len(report.quotes):,} 只（404 {len(report.not_listed)} 只、"
              f"停牌 {len(report.suspended)} 只），sha256={report.sha256[:16]}…")
        if rows:
            print(f"  行   {rows}")
        if args.fetch:
            return 0
        result = compare(cache, report)
        out = _write_json(Path(args.report_dir) / f"sse_compare_{report.day}.json", result)
        _print_result(result, out)
        return 0
    except StaleSnapshot as exc:
        print(f"快照不是当日收盘，不落盘：{exc}")
        return 2
    except NoSuchCode as exc:
        print(f"代码不存在：{exc}")
        return 2
    except SourceError as exc:
        print(f"取数失败：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
