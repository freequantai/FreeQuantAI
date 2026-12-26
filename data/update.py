# Copyright https://aquantai.hongsu.top/

"""按日增量更新行情缓存（6.1 的落地）。

**为什么不是重跑全量**：全量会把 2010 年以来的行情重取一遍（4,800 只 × 17 年，四十多万次
往返）。实盘每天只需要补"缓存最后一天之后的那几天"。所以这里只做增量：读缺口 → 每只
股票一次请求覆盖整段缺口 → 原子写回。

三条与 6.1.1 一致的约定：

1. **缺口由数据自身决定**，不由 wall clock 决定。取 `prices` 的最后一天 +1 到今天；
   缓存已经覆盖到今天就没有缺口，任务直接成功（幂等）。
2. **写回必须是原子的**（临时文件 + `os.replace`）。半截 parquet 会被读取侧当成
   完整文件，之后每一次回测都栽在它上面，而报错指向 parquet 解析。
3. **没有新行就不重写文件**。13 张表里最贵的是 `prices`（1,294 万行），重写一次
   几十秒；"今天没有缺口"必须是零成本。
4. **落盘的行必须有证据**。每次真正取数都在落盘前写一份 `evidence/bars/<首日>.json`：
   取数参数、行数、失败与无数据的只数、这批行的 sha256、以及一句判词（`ok` /
   `partial` / `empty`）。没有它，"今天的数据是哪次取回来的"只能靠日志猜；日志会轮转，
   证据不会。某类取数还没接证据时，它的目录**不存在**——这是故意的，缺的半截要看得见
   （财务增量目前就还没有）。

**行情只从交易所自己取**（`--source exchange`，见 `exchange_update`）：沪市走上交所
云行情、深市走深交所报表、后复权自己用"前收"滚（`data.sources.hfq`）。一次一天，多日
缺口明确拒绝——理由写在 `exchange_day` 的模块注释里；放假停机之后的多日缺口由人按日
逐次补，没有第二条远端通道兜底。

"取一只股票"这一个动作仍抽成可注入的 `fetch` 参数：测试与演练用假数据，不联网。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

import pandas as pd

from data.cache import CacheError, ParquetStore

__all__ = ["UpdateResult", "last_cached", "gap", "weekdays_between", "single_weekday",
           "append_prices", "append_index", "update", "resolve_codes",
           "exchange_update", "rows_digest", "write_evidence", "EVIDENCE_COLUMNS"]

# 一只股票一段区间的行情：`fetch(code, start, end) -> DataFrame | None`
PriceFetcher = Callable[[str, str, str], "pd.DataFrame | None"]


@dataclass
class UpdateResult:
    """一次增量更新的结果。`days` 是新增的交易日（去重后）。"""

    first: date | None
    last: date | None
    rows: int
    index_rows: int
    codes: int
    skipped: bool = False
    note: str = ""
    digest: str = ""          # 交给 append 的那批行的内容指纹，写进证据
    evidence: str = ""        # 证据文件路径，空表示这一轮没落证据

    def __bool__(self) -> bool:
        return self.rows > 0 or self.skipped


def last_cached(store: ParquetStore, table: str = "prices") -> date | None:
    """缓存里最后一天。只读 `date` 一列——整张表 1,294 万行，读全列没有必要。

    不能用 `read_frame(columns=["date"])`：那个函数会拿**选中的列**去查必需列，
    只选了一列就必然报"缺 code/open/..."。这里直接走 pyarrow 的列裁剪。
    """
    if not store.has(table):
        return None
    path = store.table_path(table)
    try:
        frame = pd.read_parquet(path, columns=["date"])
    except Exception as exc:  # noqa: BLE001 - 坏文件要报成缓存错误，而不是 pyarrow 解析错
        raise CacheError(f"读取 {path.name} 的日期列失败：{exc}") from exc
    days = pd.to_datetime(frame["date"], errors="coerce").dropna()
    return None if days.empty else days.max().date()


def gap(store: ParquetStore, end: date | None = None) -> tuple[date, date] | None:
    """还缺哪一段。`None` 表示不缺（缓存已经覆盖到 `end` 当天或更晚）。"""
    end = end or date.today()
    last = last_cached(store)
    if last is None:
        raise CacheError("行情缓存是空的：增量更新只能补缺口，不能凭空建库")
    if last >= end:
        return None
    return last + pd.Timedelta(days=1), end


def weekdays_between(start: date, stop: date) -> int:
    """`start ~ stop`（含两端）里有几个工作日。

    只用来判"这一段里有没有可能出现交易日"。**它不是交易日历**：中国的法定节假日
    落在工作日上，这里照样算成工作日——宁可多问一次源端，也不敢把真交易日跳过去。
    但周末是交易所永不开门的那两天（调休也不开），所以"全是周末"这一段必然取不到
    任何东西，问四五千只票只是白跑。
    """
    return int(len(pd.bdate_range(pd.Timestamp(start), pd.Timestamp(stop))))


def single_weekday(start: date, stop: date) -> date | None:
    """缺口里只有一个工作日时返回那一天，否则 `None`。

    缺口是按**日历**算的（`gap` 给的是 last+1 ~ end），所以每周一次的常规一跳也是
    "三天"：11-28 周六 ~ 11-30 周一。用 `start != stop` 去判"是不是只有一天"，会把
    每一个周一都拦下来——这种"看起来更严格"的判断，代价是主链路直接停摆。要问的是
    "里面有几个可能开市的日子"，不是"跨了几个日期"。
    """
    days = pd.bdate_range(pd.Timestamp(start), pd.Timestamp(stop))
    return days[-1].date() if len(days) == 1 else None


# 证据里指纹覆盖的列。顺序固定：同一批行无论按什么顺序从源端回来，指纹都要一样。
EVIDENCE_COLUMNS = ("date", "code", "open", "high", "low", "close",
                    "close_raw", "prev_close_raw", "volume", "amount")


def rows_digest(frame: pd.DataFrame) -> str:
    """一批行的内容指纹。

    取数这件事最难对外证明的不是"我落了多少行"，而是"落的就是这次取回来的那些行"。
    指纹按 `(date, code)` 排序后算，所以源端返回顺序变了不影响它；同一段区间同一份
    数据重取，指纹应该逐字相同——不同就说明源端改过数，那是要查的事，不是噪声。
    空帧返回空串，而不是空串的 sha256：让"没取到"和"取到了空"在证据里长得不一样。
    """
    if frame is None or frame.empty:
        return ""
    cols = [c for c in EVIDENCE_COLUMNS if c in frame.columns]
    out = frame.loc[:, cols].copy()
    out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    out["code"] = out["code"].astype(str)
    out = out.dropna(subset=["date"]).sort_values(["date", "code"])
    # %.10g：float32 落盘再读回来的十进制表示是稳定的，不需要更长也不会截断有效位。
    text = out.to_csv(index=False, float_format="%.10g", lineterminator="\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_evidence(cache: Path, kind: str, day: str, payload: dict) -> Path:
    """把一次取数的证据写成 `<cache>/evidence/<kind>/<day>.json`，返回路径。

    按 kind 分目录（`bars/`、将来的 `fundamentals/`），不是为了让路径好看：
    某一类取数还没有证据时，目录**不存在**能直接看出来；都塞进一天一个文件里，
    缺的那半截会伪装成"齐了"。
    """
    path = Path(cache) / "evidence" / kind / f"{day}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _bars_evidence(start_s: str, stop_s: str, codes: Sequence[str],
                   new_prices: pd.DataFrame, new_index: pd.DataFrame | None,
                   digest: str, missed: list[str], failed: list[str]) -> dict:
    """行情增量的证据正文。字段都是能拿去复核的，不放"看起来专业"的指标。"""
    with_rows = 0 if new_prices is None or new_prices.empty else int(
        new_prices["code"].astype(str).nunique())
    if failed:
        # 有失败就不算干净的一轮：落盘的行仍然有效，但"这一天取全了"这句话不能说。
        verdict = "partial"
    elif new_prices is None or new_prices.empty:
        verdict = "empty"
    else:
        verdict = "ok"
    return {
        "schema": 1,
        "kind": "bars",
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": "exchange",
        "transport": "data.sources.exchange_day",
        "params": {"start": start_s, "end": stop_s, "requested": len(codes)},
        "result": {
            "rows": 0 if new_prices is None else int(len(new_prices)),
            "codes_with_rows": with_rows,
            "missed": len(missed),
            "missed_sample": missed[:20],
            "failed": len(failed),
            "failed_sample": failed[:20],
            "index_rows": 0 if new_index is None else int(len(new_index)),
        },
        "content_sha256": digest,
        "index_sha256": rows_digest(new_index),
        "verdict": verdict,
    }


def append_prices(store: ParquetStore, frame: pd.DataFrame) -> int:
    """把新行并进 `prices.parquet`，返回**新增**行数。

    去重键是 `(date, code)`，保留后写的：同一天同一只股票只有一条 bar，后写的是
    这次真正取到的那条。排序按 `(date, code)`——`DataPortal` 的窗口切片依赖日期
    有序，乱序不会报错，只会让 `last_bars` 取到错的最后一天。
    """
    if frame is None or frame.empty:
        return 0
    needed = ("date", "code", "open", "high", "low", "close", "amount")
    missing = [c for c in needed if c not in frame.columns]
    if missing:
        raise CacheError(f"新行情缺少列 {missing}，拒绝并库（写进去就再也分不出来了）")
    new = frame.copy()
    new["date"] = pd.to_datetime(new["date"], errors="coerce").dt.normalize()
    new = new.dropna(subset=["date", "code"])

    old = store.frame("prices")
    before = len(old)
    merged = pd.concat([old, new], ignore_index=True)
    merged["date"] = pd.to_datetime(merged["date"], errors="coerce").dt.normalize()
    merged = (merged.drop_duplicates(["date", "code"], keep="last")
                    .sort_values(["date", "code"]).reset_index(drop=True))
    added = len(merged) - before
    if added <= 0:
        return 0
    store.replace("prices", merged)
    return added


def append_index(store: ParquetStore, frame: pd.DataFrame) -> int:
    """同上，给基准指数（`index.parquet`，只有 date/code/close 三列）。"""
    if frame is None or frame.empty:
        return 0
    old = store.frame("index") if store.has("index") else pd.DataFrame(
        columns=["date", "code", "close"])
    new = frame.copy()
    new["date"] = pd.to_datetime(new["date"], errors="coerce").dt.normalize()
    before = len(old)
    merged = pd.concat([old, new], ignore_index=True)
    merged["date"] = pd.to_datetime(merged["date"], errors="coerce").dt.normalize()
    merged = (merged.dropna(subset=["date", "code", "close"])
                    .drop_duplicates(["date", "code"], keep="last")
                    .sort_values(["code", "date"]).reset_index(drop=True))
    added = len(merged) - before
    if added <= 0:
        return 0
    store.replace("index", merged)
    return added


def resolve_codes(store: ParquetStore, codes: Iterable[str] | None = None,
                  limit: int = 0) -> list[str]:
    """这次要补哪些股票。**调用方与取数方必须看到同一份清单**——两边各算一次，
    `--limit` 的试跑就会变成"取全量、只用前三只"（多花八十分钟）。
    """
    if codes is None:
        if not store.has("universe"):
            raise CacheError("没有 universe.parquet：不知道要补哪些股票")
        # 这张表只有几千行，整张读进来不为难；不必为了省内存去做列裁剪。
        codes = [str(c) for c in store.frame("universe")["code"]]
    resolved = sorted({str(c) for c in codes})
    return resolved[: int(limit)] if limit else resolved


def update(store: ParquetStore, *, end: date | None = None,
           codes: Iterable[str] | None = None, limit: int = 0,
           dry_run: bool = False, fetch: PriceFetcher | None = None,
           fetch_index: Callable[[str, str], pd.DataFrame | None] | None = None,
           progress: Callable[[int, int, str], None] | None = None,
           evidence_dir: Path | None = None) -> UpdateResult:
    """补上 `prices` 的最后一天到 `end` 之间的行情。

    `fetch=None` 时没有真实通道（生产走 `exchange_update`，它自己把帧切成单只注入进来）；
    测试与演练直接传假函数。
    单只股票取不到（新股未上市、停牌到底、退市）只记一笔，不中断整轮：一只票的
    缺口不该让整个交易日没有行情。

    `evidence_dir` 给了就在落盘前写一份证据（参数、行数、指纹、判词）。它不是日志：
    日志回答"跑没跑"，证据回答"落进库的这批行是哪次取回来的、有没有取全"。
    """
    span = gap(store, end)
    if span is None:
        return UpdateResult(None, None, 0, 0, 0, skipped=True,
                            note=f"缓存已覆盖到 {last_cached(store)}，无缺口")
    start, stop = span[0], span[1]
    if weekdays_between(start, stop) == 0:
        # 2026-11-15（周日）实测：缺口 11-14~11-15，四五千只票各问一遍空数据，
        # 1,005.8 秒之后回来一句"4,944 只无数据（未上市/停牌/退市）"——整张股票池
        # 被当成退市了。周末本来就没有交易日，这一整段必然取不到东西。
        return UpdateResult(start, stop, 0, 0, 0, skipped=True,
                            note=f"{start} ~ {stop} 全在周末，没有交易日，未取数")
    start_s, stop_s = pd.Timestamp(start).strftime("%Y-%m-%d"), pd.Timestamp(stop).strftime("%Y-%m-%d")

    codes = resolve_codes(store, codes, limit)

    pieces: list[pd.DataFrame] = []
    missed: list[str] = []      # 取回来是空的：未上市、全段停牌、已退市
    failed: list[str] = []      # 抛异常：超时、被限流、返回格式变了
    for i, code in enumerate(codes, start=1):
        frame = None
        try:
            frame = fetch(code, start_s, stop_s) if fetch else None
        except Exception as exc:  # noqa: BLE001 - 单只失败不中断整轮，但必须记下来
            failed.append(f"{code}({type(exc).__name__})")
        if frame is not None and not frame.empty:
            pieces.append(frame)
        elif not failed or not failed[-1].startswith(f"{code}("):
            missed.append(code)
        if progress is not None and (i % 200 == 0 or i == len(codes)):
            progress(i, len(codes), code)

    if dry_run:
        rows = sum(len(p) for p in pieces)
        return UpdateResult(start, stop, rows, 0, len(codes) - len(missed) - len(failed),
                            note=f"dry-run：计划补 {rows:,} 行，"
                                 f"{len(missed):,} 只无数据，{len(failed):,} 只失败")

    new_prices = pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame()
    new_index = fetch_index(start_s, stop_s) if fetch_index is not None else None
    digest = rows_digest(new_prices)

    # 先写证据、再落盘：证据写不出来就整轮失败，prices 不动。
    # 反过来（先落盘再写证据）会出现"数据进了库、这一轮却记成失败"，之后缺口已经
    # 补平，下一跳不会再取一次，那份数据就永远没有证据了。
    evidence_path = ""
    if evidence_dir is not None:
        try:
            evidence_path = str(write_evidence(
                evidence_dir, "bars", start_s, _bars_evidence(
                    start_s, stop_s, codes, new_prices, new_index,
                    digest, missed, failed)))
        except OSError as exc:
            # 落盘之前失败，所以 prices 还是干净的。报成缓存错误而不是裸 OSError：
            # 19:00 那一跳要看的是一句话，不是一个 traceback。
            raise CacheError(f"证据写不出来（{evidence_dir}）：{exc}") from exc

    rows = append_prices(store, new_prices)

    index_rows = 0
    if fetch_index is not None:
        index_rows = append_index(store, new_index)

    notes = []
    if missed:
        notes.append(f"{len(missed):,} 只无数据（未上市/停牌/退市）：{missed[:5]}")
    if failed:
        # 失败与"无数据"必须分开说：前者说明取数通道有问题，后者是正常的市场事实。
        notes.append(f"{len(failed):,} 只取数失败：{failed[:5]}")
    empty_note = ("" if rows or failed
                  else "；0 行且无失败：若当天不是休市，说明上游没给数据，不能当正常")
    return UpdateResult(start, stop, rows, index_rows,
                        len(codes) - len(missed) - len(failed),
                        note="；".join(notes) + empty_note,
                        digest=digest, evidence=evidence_path)


def _slice(frame: pd.DataFrame | None, start_s: str, end_s: str) -> pd.DataFrame | None:
    """从整段里切出调用方要的那一段。`update()` 传进来的永远是同一个缺口区间，
    这里切一刀只是为了让"取一只股票"这个契约在任何调用下都成立。"""
    if frame is None or frame.empty:
        return None
    days = pd.to_datetime(frame["date"])
    mask = (days >= pd.Timestamp(start_s)) & (days <= pd.Timestamp(end_s))
    out = frame[mask]
    return out if not out.empty else None


def exchange_update(store: ParquetStore, target: Path, codes: Sequence[str],
                    day: date, *, dry_run: bool = False) -> "UpdateResult | None":
    """用交易所通道补**一天**。`dry_run` 取完就停，返回 None（不落证据、不并库）。

    **只补一天。** 沪市云行情只回"最近一个时段"（`snap` 的性质，不是参数），所以
    "补一段区间"在这条通道上做不到；假装能补，就会在缺口 >1 天时静默补一半。
    调用方必须先拦（见 `cli`）。

    `history` 只取 `day` 之前的行：后复权因子要从昨日的锚点往前滚，多取一天都会
    把"昨天的收盘"变成"今天的参考"。
    """
    from data.sources import exchange_day

    day_s = pd.Timestamp(day).strftime("%Y-%m-%d")
    history = store.frame("prices")
    history["date"] = pd.to_datetime(history["date"], errors="coerce").dt.normalize()
    history["code"] = history["code"].astype(str).str.zfill(6)
    history = history[history["date"] < pd.Timestamp(day)]
    try:
        parts = exchange_day.assemble(day_s, codes=codes, history=history)
    except Exception as exc:  # noqa: BLE001 - 适配器的异常族统一折成一句人话
        raise CacheError(f"交易所通道装配失败：{type(exc).__name__}: {exc}") from exc

    print(f"  交易所装配：{parts.rows:,} 行，指数 {len(parts.index)} 行，"
          f"停牌 {len(parts.suspended)} 只，IPO {len(parts.ipos)} 只，"
          f"股票池里没有交易所行 {len(parts.missing)} 只")
    if dry_run:
        return None
    exchange_day.write_evidence(target, parts)
    by_code = {str(c): g for c, g in parts.prices.groupby("code")}
    return update(store, end=day, codes=codes, dry_run=False,
                  fetch=lambda code, s, e: _slice(by_code.get(str(code)), s, e),
                  fetch_index=lambda s, e: _slice(parts.index, s, e),
                  evidence_dir=target)


def cli(argv: Sequence[str] | None = None) -> int:
    """`python -m data.update --end 2026-11-13 [--limit 20] [--dry-run]`"""
    import argparse

    from core.settings import load_settings

    parser = argparse.ArgumentParser(prog="data.update", description="增量更新行情缓存")
    parser.add_argument("--end", default=None, help="补到哪一天，默认今天")
    parser.add_argument("--limit", type=int, default=0, help="只补前 N 只（试跑用）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写回")
    parser.add_argument("--source", choices=("exchange",), default="exchange",
                        help="行情从哪来，只有 exchange：沪市云行情 + 深市报表，"
                             "一次一天（2026-11-27 全市场逐列比过，价格列零差异）。"
                             "参数保留，是为了让所有既有命令行与任务定义继续原样可跑。")
    parser.add_argument("--config", default=None)
    parser.add_argument("--cache", default=None,
                        help="写回哪个目录，默认取 config.yaml 的 paths.raw_cache。")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    # `--cache` 优先：它是调用方对"写回哪里"的显式声明。相对路径按工程根解析，
    # 与 config.yaml 的相对路径同一条规则（见 core.settings 的 _resolve）。
    target = Path(args.cache) if args.cache else (settings.paths.raw_cache or settings.paths.data_store)
    if not target.is_absolute():
        target = (settings.paths.root / target).resolve()
    store = ParquetStore(target)
    end = date.fromisoformat(args.end) if args.end else None
    span = gap(store, end)
    if span is None:
        print(f"缓存已覆盖到 {last_cached(store)}，无缺口。")
        return 0
    if weekdays_between(span[0], span[1]) == 0:
        print(f"缺口 {span[0]} ~ {span[1]} 全在周末，没有交易日，不取数。"
              f"缓存仍到 {last_cached(store)}。")
        return 0
    codes = resolve_codes(store, limit=args.limit)
    print(f"缺口 {span[0]} ~ {span[1]}，{len(codes):,} 只股票，开始增量更新"
          f"（来源 {args.source}{'，dry-run 不写回' if args.dry_run else ''}）")
    if args.limit:
        print(f"  --limit {args.limit}：只取清单前 {len(codes)} 只（试跑）")

    try:
        # 沪市云行情只回最近一个时段，所以这条通道一次只能补一天。缺口里有不止
        # 一个工作日时**明确拒绝**：补一半的后果是沪市那几天静默没有行，看着像
        # 全市场都没交易。注意判据是"几个工作日"而不是"跨了几个日期"——周末
        # 那两天永远不开市，周五到周一本来就是一次常规一跳。
        target_day = single_weekday(span[0], span[1])
        if target_day is None:
            print(f"交易所通道一次只补一天（沪市云行情只回最近一个时段）：缺口 "
                  f"{span[0]} ~ {span[1]} 共 {weekdays_between(span[0], span[1])} 个"
                  f"工作日。人工按 `--end` 逐日补，补到只剩一天再跑一次。")
            return 2
        result = exchange_update(store, target, codes, target_day,
                                 dry_run=args.dry_run)
        if result is None:
            print("  dry-run 到此为止：证据与 prices 都没有写回")
            return 0
    except CacheError as exc:
        print(f"增量更新失败：{exc}")
        return 1
    print(f"完成：{result.first} ~ {result.last}，新增 {result.rows:,} 行，"
          f"指数 {result.index_rows} 行，{result.codes:,} 只有数据")
    if result.evidence:
        print(f"  证据 {result.evidence}")
    if result.note:
        print(f"  备注 {result.note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
