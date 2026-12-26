# Copyright https://aquantai.hongsu.top/

"""把一天的沪市 + 深市交易所行情装配成能直接并进 `prices.parquet` 的一批行。

**为什么需要一层装配。** 交易所给的是不复权价与"前收"（除权参考价），而
`prices.parquet` 要的是后复权四价。两者之间差一个当日因子，因子只能从**缓存里昨日
的锚点**往前滚（见 `data.sources.hfq`）。所以"取回来"和"能落盘"之间隔着一步加工，
这一步必须在一处发生，而且必须拿到历史——否则每只票都会从因子 1.0 开始，等于宣布
全市场今天都除过权。

**三条口径，目的是换源不换语义：**

* **停牌日填昨收。** 深市报表给 `--`、沪市快照给 `0`，而缓存里一直是"昨收 + 量额为空"。
  不填就换了一套停牌语义：账本当天的持仓估值会整块变空。所以四价填昨收、量额保持空
  ——"价格没变"与"没有成交"是两件事，各写各的。
* **只有 IPO 才允许因子 1.0。** 缓存里一行都没有 = 上市首日，hfq 等于不复权。有历史却
  找不到锚点是缓存残缺，必须抛出去：默认 1.0 的后果不是报错，是某天忽然跳一下。
* **一次只补一天。** 沪市 `snap` 只回"最近一个时段"，这是接口的性质而不是参数问题，
  所以这条通道**天生补不了历史缺口**。缺口超过一个交易日就拒绝，而不是补一半——补一半
  的后果是沪市那几天静默没有行，看着像全市场都没交易。

这三条合起来就是 `data.update --source exchange` 的全部边界。能不能切 19:00 那一跳，
取决于当天两套数据逐列比过（见 `--compare`）。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd

from data.sources import hfq, sse_daily, szse_daily

# 与 `research/config.py` 的基准口径一致：中证500 判定、中证1000 参考。
# 两只都由上交所发布，所以指数这一条也走同一个云行情通道，不问第三方。
BENCHMARKS = ("000905", "000852")
PRICE_COLUMNS = ["date", "code", "open", "high", "low", "close", "close_raw",
                 "prev_close_raw", "volume", "amount"]
QUIET = ("open", "high", "low")


class SourceError(RuntimeError):
    """装配失败。与两个适配器的异常同义：宁可整轮失败，也不落半份。"""


def market_of(code: str) -> str:
    """按代码前缀判交易所。`universe` 里只有 60x/000/001/002/003/300/301，
    68（科创板）与 90（沪 B）不在池内，但判在这里不吃亏——将来放开是个配置问题。"""
    code = str(code).zfill(6)
    return "sse" if code.startswith(("60", "68", "90")) else "szse"


def anchor_rows(history: pd.DataFrame) -> pd.DataFrame:
    """每只股票**最后一次真正有价**的那一行。

    不是"最后一行"：停牌日缓存里也有行，只是四价为空。按最后一行取会得到 F=NaN，
    再被当成"这票没有历史"，报一堆假缺锚点（`hfq.verify` 踩过同一个坑）。
    """
    usable = history["close"].gt(0) & history["close_raw"].gt(0)
    return history[usable].groupby("code", as_index=False).tail(1)


def carry_suspended(raw: pd.DataFrame, anchor: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """停牌行：把锚点的收盘价填进四价，量额保持空。返回 (帧, 停牌代码)。"""
    out = raw.copy()
    quiet = out[list(QUIET)].isna().all(axis=1)
    if not quiet.any():
        return out, []
    prev = anchor.set_index("code")["close_raw"].astype(float).reindex(
        out.loc[quiet, "code"].astype(str)).to_numpy()
    for col in ("close_raw", *QUIET):
        out.loc[quiet, col] = out.loc[quiet, col].fillna(pd.Series(prev, index=out.index[quiet]))
    out.loc[quiet, "prev_close_raw"] = out.loc[quiet, "prev_close_raw"].fillna(
        pd.Series(prev, index=out.index[quiet]))
    return out, sorted(out.loc[quiet, "code"].astype(str))


def roll(raw: pd.DataFrame, anchor: pd.DataFrame,
         history: pd.DataFrame) -> tuple[hfq.Roll, list[str]]:
    """滚当日因子。只有"缓存里根本没有它"才按 IPO 给 1.0。"""
    try:
        return hfq.roll_factors(raw, anchor), []
    except hfq.MissingAnchor as exc:
        known = set(history["code"].astype(str).str.zfill(6))
        stranger = [c for c in exc.codes if c not in known]
        broken = [c for c in exc.codes if c in known]
        if broken:
            raise hfq.MissingAnchor(broken) from exc
        return hfq.roll_factors(raw, anchor, default=1.0), sorted(stranger)


@dataclass
class Day:
    day: str
    prices: pd.DataFrame
    index: pd.DataFrame
    rows: int
    missing: list[str] = field(default_factory=list)
    suspended: list[str] = field(default_factory=list)
    ipos: list[str] = field(default_factory=list)
    ex_rights: list[str] = field(default_factory=list)
    markets: dict = field(default_factory=dict)

    def evidence(self) -> dict:
        return {
            "schema": 1,
            "kind": "exchange-day",
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "day": self.day,
            "source": "yunhq.sse.com.cn + www.szse.cn",
            "result": {"rows": self.rows, "index_rows": len(self.index),
                       "missing": len(self.missing), "suspended": len(self.suspended),
                       "ipo": len(self.ipos), "ex_rights": len(self.ex_rights)},
            "markets": self.markets,
            # 停牌、IPO、除权三类**不是缺陷**，是当天市场的事实；列出来是为了让
            # "这批行为什么少了/为什么这只票没除权" 有据可查，而不是回头猜。
            "suspended": self.suspended[:50],
            "ipos": self.ipos[:50],
            "ex_rights": self.ex_rights[:50],
            "missing": self.missing[:50],
        }


def assemble(day: str, *, codes: Iterable[str], history: pd.DataFrame,
             szse_report=None, sse_report=None, szse_frame: pd.DataFrame | None = None,
             sse_frame: pd.DataFrame | None = None,
             index_frame: pd.DataFrame | None = None,
             sse_transport=None, szse_transport=None,
             workers: int = sse_daily.WORKERS,
             retries: int = sse_daily.RETRIES) -> Day:
    """取回两市当天行情 → 补停牌 → 滚后复权 → 出 `prices.parquet` 同列的一批行。

    `history` 只用来两件事：找锚点、认 IPO。它**不会被改动**。
    `*_report` / `*_frame` 都可以传进来（对账复算、测试），省掉一次爬取：前者是适配器
    的返回值，后者是已经落盘的当日行——交易所按日归档，过期之后能复算的只有自己留的
    那一份（同 `szse_daily --compare-from` 的道理）。
    """
    target = pd.Timestamp(day).normalize()
    wanted = sorted({str(c).zfill(6) for c in codes})
    if not wanted:
        raise SourceError("没有要取的代码")
    sh = [c for c in wanted if market_of(c) == "sse"]
    sz = [c for c in wanted if market_of(c) != "sse"]

    frames = []
    if sz:
        if szse_frame is None:
            szse_report = szse_report or szse_daily.fetch_day(day, transport=szse_transport)
            szse_frame = szse_report.to_prices()
        frames.append(szse_frame)
    if sh:
        if sse_frame is None:
            sse_report = sse_report or sse_daily.fetch_day(
                day, sh, transport=sse_transport, workers=workers, retries=retries)
            sse_frame = sse_report.to_prices()
        frames.append(sse_frame)
    if not frames:
        raise SourceError(f"没有任何一市可取的代码（{len(wanted)} 只全是空代码？）")

    raw = pd.concat(frames, ignore_index=True)
    raw["code"] = raw["code"].astype(str).str.zfill(6)
    raw["date"] = target
    # 深交所报表是全市场（含 B 股、优先股），只要股票池里的这一批。
    raw = (raw[raw["code"].isin(wanted)]
           .drop_duplicates("code", keep="first").reset_index(drop=True))
    if raw.empty:
        raise SourceError(f"{day} 两市的回报里没有一只是股票池里的代码")

    got = set(raw["code"])
    missing = sorted(set(wanted) - got)
    anchor = anchor_rows(history)
    raw, suspended = carry_suspended(raw, anchor)
    rolled, ipos = roll(raw, anchor, history)
    prices = hfq.to_hfq(raw, rolled.factors).reset_index(drop=True)

    index = (index_frame if index_frame is not None
             else sse_daily.index_bars(BENCHMARKS, day, day, transport=sse_transport))
    markets = {}
    if szse_report is not None:
        markets["szse"] = szse_report.evidence()
    if sse_report is not None:
        markets["sse"] = sse_report.evidence()
    return Day(day=target.strftime("%Y-%m-%d"), prices=prices, index=index,
               rows=len(prices), missing=missing, suspended=suspended, ipos=ipos,
               ex_rights=sorted(rolled.ex_rights), markets=markets)


def write_evidence(cache: Path, day: Day) -> Path:
    """把装配好的原始行与判词落到 `<cache>/evidence/exchange/<日>.{parquet,json}`。

    与两市的证据分开存：那边记的是"交易所说了什么"，这里记的是"我们装配成了什么"。
    后者才是 `--from-evidence --compare` 复算用的那一份：交易所按日归档，爬过一次
    之后就不该再依赖网络才能复查结论。
    """
    base = Path(cache) / "evidence" / "exchange"
    base.mkdir(parents=True, exist_ok=True)
    rows = base / f"{day.day}.parquet"
    tmp = rows.with_suffix(".parquet.tmp")
    day.prices.to_parquet(tmp, index=False)
    tmp.replace(rows)
    payload = day.evidence()
    payload_path = base / f"{day.day}.json"
    tmp_json = payload_path.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    tmp_json.replace(payload_path)
    return rows


def _evidence_frame(cache: Path, source: str, day: str) -> pd.DataFrame | None:
    path = Path(cache) / "evidence" / source / f"{day}.parquet"
    return pd.read_parquet(path) if path.exists() else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data.sources.exchange_day",
                                     description="交易所行情装配一天的 prices 行")
    parser.add_argument("--day", required=True, help="要装配哪一天")
    parser.add_argument("--cache", default="research/cache", help="历史与证据所在目录")
    parser.add_argument("--compare", action="store_true",
                        help="装配完与缓存里同一天的行逐列比（要有那天的存量行）")
    parser.add_argument("--write", action="store_true", help="把装配结果写成证据")
    parser.add_argument("--from-evidence", action="store_true",
                        help="不爬，直接用 `<cache>/evidence/{sse,szse}/<日>.parquet` 复算")
    parser.add_argument("--limit", type=int, default=0, help="只取前 N 只（试跑）")
    parser.add_argument("--report-dir", default="reports",
                        help="对账结论写到哪（与两市适配器同名规则）")
    parser.add_argument("--workers", type=int, default=sse_daily.WORKERS,
                        help="沪市并发数。云行情在并发高时会卡在 TCP 握手"
                             f"（默认 {sse_daily.WORKERS}，卡住就降到 4 或 2）")
    args = parser.parse_args(argv)

    from data.cache import ParquetStore

    store = ParquetStore(Path(args.cache))
    if not store.has("universe") or not store.has("prices"):
        print(f"{args.cache} 里没有 universe/prices，无法装配")
        return 2
    history = store.frame("prices")
    history["date"] = pd.to_datetime(history["date"], errors="coerce").dt.normalize()
    history["code"] = history["code"].astype(str).str.zfill(6)
    target = pd.Timestamp(args.day).normalize()
    history = history[history["date"] < target]
    codes = sorted(str(c) for c in store.frame("universe")["code"])
    if args.limit:
        codes = codes[: args.limit]

    try:
        day = assemble(args.day, codes=codes, history=history,
                       sse_frame=_evidence_frame(Path(args.cache), "sse", args.day)
                       if args.from_evidence else None,
                       szse_frame=_evidence_frame(Path(args.cache), "szse", args.day)
                       if args.from_evidence else None,
                       workers=args.workers)
    except (SourceError, sse_daily.SourceError, szse_daily.SourceError,
            hfq.MissingAnchor) as exc:
        print(f"装配失败：{exc}")
        return 1
    print(f"{day.day} 装配：{day.rows:,} 行，指数 {len(day.index)} 行，"
          f"停牌 {len(day.suspended)} 只，IPO {len(day.ipos)} 只，"
          f"除权 {len(day.ex_rights)} 只，股票池里没有交易所行 {len(day.missing)} 只")
    if day.ipos:
        print(f"  IPO（按当天不复权处理）：{day.ipos[:10]}")
    if day.missing:
        print(f"  没有行：{day.missing[:10]}")
    if args.write:
        print(f"  证据 {write_evidence(Path(args.cache), day)}")
    if args.compare:
        result = szse_daily.compare_frame(
            Path(args.cache), day.prices, day.day, source="exchange",
            label="exchange", price_columns=("close_raw", "prev_close_raw", "close",
                                             "open", "high", "low"))
        print(f"  对账：配对 {result['matched']:,} 只，只有交易所 "
              f"{result['only_in_exchange']} 只，只有缓存 {result['only_in_cache']} 只，"
              f"不一致 {result['mismatch_counts']}")
        for col, samples in result["mismatch_samples"].items():
            for row in samples[:3]:
                print(f"    {row['code']} {col}: 交易所 {row['exchange']} / "
                      f"缓存 {row['ours']}")
        # 结论也要留一份：换源这件事的证据不是"当时跑通了"，是"三个月后还能复查"。
        target_json = Path(args.report_dir) / f"exchange_compare_{day.day}.json"
        target_json.parent.mkdir(parents=True, exist_ok=True)
        target_json.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        print(f"  报告 {target_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
