# Copyright https://aquantai.hongsu.top/

"""按季增量更新财务缓存（与 `data/update.py` 的行情增量同一套纪律）。

**为什么不是重跑全量**：那会把全市场十几年的季频财务重取一遍（四十多万次往返）。
每天只需要补"缓存最新报告期之后那几个季度"。所以这里只做增量：读缺口 → 一个季度窗口
一次取完 → 原子写回。

四条与行情增量一致、但财务特有的约定：

1. **缺口由数据自身决定**，不由 wall clock 决定。取缓存 `stat_date` 的最大值，补到
   调用方给定的 `end_stat`（法定披露截止日对应的最新报告期）。
   缓存已经覆盖到 `end_stat` 就没有缺口，零成本退出（幂等）。
2. **写回必须原子**（ParquetStore.replace 内部临时文件 + os.replace）。半截 parquet
   会被读取侧当成完整文件。
3. **没有新行就不重写文件**。财务表 20 万行，重写一次几秒；"今天没缺口"必须零成本。
4. **每个 (code, stat_date) 只留最新公告日的一条。** 这是缓存建库时就有的不变量
   （实测 205,276 行零重复），下游 `build_fundamentals` 用 `validate="one_to_one"`
   合并现金流，多出一条就会炸。更正历史不在这张表里——增量不改变这个约定，只是
   把新披露的报告期接上去。

取数通道只有一条，**巨潮**：

`cninfo`——巨潮资讯网 `data20` 的三表摘要（资产负债表 / 利润表 / 现金流表）+ 股本结构
+ 定期报告公告。交易所不发布结构化三表，巨潮是法定披露平台；口径（TTM 归母净利、
负债率、BPS、股本、两个现金流比率）在 `data/sources/cninfo_fin.py` 里由我们自己算，
不取源端现成的比率字段。同进程直连。

**一次取数出两张表，缺口各算各的。** 现金流（`cfo_or`/`cfo_np`）是独立数据集：它
的报告期集合与指标表不同，最新报告期也不同步。所以 `fin_gap` 与 `cashflow_gap`
分开算，季度窗口取并集，取回来的行按表分开并——只按指标表判缺口，现金流会永远
等不到自己那一季。两张表共用一条口径缝 `2021-12-31`（巨潮只回 5 个年度）：
缝左侧沿用早期数据源的旧快照，右侧是新口径，见 `CASHFLOW_REBUILD_START`。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd

from data.cache import CacheError, ParquetStore

__all__ = ["last_stat_cached", "quarter_end", "quarters_after", "fin_gap",
           "last_cashflow_stat", "cashflow_gap", "append_fundamentals",
           "append_cashflow", "update_fundamentals", "update_cashflow",
           "cninfo_fin_source", "cli"]

# 季末日期：报告期 statDate 就是这几个日子。
_QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}

# 巨潮只回 5 个年度：`year` 块给 2021~2025，另外三块给 2022~2026。所以现金流能
# 复算的最早报告期是 2021-12-31，更早的只能沿用旧快照——缝就打在这一天。
# 左开右闭的语义下，起点写成 2021-09-30 才能把 2021-12-31 包进来。
CASHFLOW_REBUILD_START = date(2021, 9, 30)


def quarter_end(year: int, quarter: int) -> date:
    month, day = _QUARTER_END[quarter]
    return date(year, month, day)


def last_stat_cached(store: ParquetStore) -> date | None:
    """缓存里最新的报告期。只读 `stat_date` 一列求最大值。"""
    if not store.has("fundamentals"):
        return None
    path = store.table_path("fundamentals")
    try:
        frame = pd.read_parquet(path, columns=["stat_date"])
    except Exception as exc:  # noqa: BLE001 - 坏文件要报成缓存错误，而不是 pyarrow 解析错
        raise CacheError(f"读取 {path.name} 的 stat_date 列失败：{exc}") from exc
    days = pd.to_datetime(frame["stat_date"], errors="coerce").dropna()
    return None if days.empty else days.max().date()


def quarters_after(start_stat: date, end_stat: date) -> list[tuple[int, int]]:
    """报告期落在 `(start_stat, end_stat]` 里的所有 (年, 季)，按时间升序。

    左开右闭：缓存已经有的最新报告期不重取，目标报告期要取到。
    """
    out: list[tuple[int, int]] = []
    for year in range(start_stat.year, end_stat.year + 1):
        for quarter in (1, 2, 3, 4):
            qe = quarter_end(year, quarter)
            if start_stat < qe <= end_stat:
                out.append((year, quarter))
    return out


def fin_gap(store: ParquetStore, end_stat: date) -> tuple[date, date] | None:
    """还缺哪一段报告期。`None` 表示不缺（缓存已覆盖到 `end_stat` 或更晚）。"""
    last = last_stat_cached(store)
    if last is None:
        raise CacheError("财务缓存是空的：增量只能补缺口，不能凭空建库")
    if last >= end_stat:
        return None
    return last, end_stat


def last_cashflow_stat(store: ParquetStore) -> date | None:
    """现金流缓存里最新的报告期。只读 `stat_date` 一列。"""
    if not store.has("cashflow"):
        return None
    frame = pd.read_parquet(store.table_path("cashflow"), columns=["stat_date"])
    days = pd.to_datetime(frame["stat_date"], errors="coerce").dropna()
    return None if days.empty else days.max().date()


def cashflow_gap(store: ParquetStore, end_stat: date, *,
                 rebuild: bool = False) -> tuple[date, date] | None:
    """现金流的缺口。与指标表**各算各的**：两张表的最新报告期不是一回事。

    `rebuild=True` 时不管缓存到哪儿，一律从源端能复算的最早期（2021Q4）重新取，
    用来做存量重建——旧快照是早期数据源的比例，分母口径与现在不同。
    """
    if rebuild:
        return CASHFLOW_REBUILD_START, end_stat
    last = last_cashflow_stat(store)
    if last is None:
        return CASHFLOW_REBUILD_START, end_stat
    if last >= end_stat:
        return None
    return last, end_stat


def append_fundamentals(store: ParquetStore, frame: pd.DataFrame) -> int:
    """把新披露的报告期并进 `fundamentals.parquet`，返回**新增**行数。

    去重键 `(code, stat_date)`，保留**公告日最新**的那条：同一报告期若被更正，
    新公告覆盖旧值（与缓存现有不变量一致，下游 one_to_one 合并才不会炸）。
    排序按 `(code, stat_date)`。
    """
    if frame is None or frame.empty:
        return 0
    needed = ("code", "ann_date", "stat_date", "roe_ttm", "eps_ttm", "bps")
    missing = [c for c in needed if c not in frame.columns]
    if missing:
        raise CacheError(f"新财务缺少列 {missing}，拒绝并库（写进去就再也分不出来了）")
    new = frame.copy()
    new["code"] = new["code"].astype(str).str.zfill(6)
    for col in ("ann_date", "stat_date"):
        new[col] = pd.to_datetime(new[col], errors="coerce").dt.normalize()
    new = new.dropna(subset=["code", "ann_date", "stat_date"])

    old = store.frame("fundamentals")
    before = len(old)
    merged = pd.concat([old, new], ignore_index=True)
    for col in ("ann_date", "stat_date"):
        merged[col] = pd.to_datetime(merged[col], errors="coerce").dt.normalize()
    # 先按公告日升序，再按 (code, stat_date) 去重保留最后一条 ⇒ 最新公告日胜出。
    merged = (merged.sort_values(["code", "stat_date", "ann_date"])
                    .drop_duplicates(["code", "stat_date"], keep="last")
                    .sort_values(["code", "stat_date"]).reset_index(drop=True))
    added = len(merged) - before
    if added <= 0:
        return 0
    store.replace("fundamentals", merged)
    return added


def resolve_codes(store: ParquetStore, codes: Iterable[str] | None = None,
                  limit: int = 0) -> list[str]:
    """这次要补哪些股票。与行情增量共用同一份 universe 清单。"""
    if codes is None:
        if not store.has("universe"):
            raise CacheError("没有 universe.parquet：不知道要补哪些股票")
        codes = [str(c) for c in store.frame("universe")["code"]]
    resolved = sorted({str(c) for c in codes})
    return resolved[: int(limit)] if limit else resolved


def update_fundamentals(store: ParquetStore, *, end_stat: date,
                        frame: pd.DataFrame | None = None,
                        dry_run: bool = False) -> dict:
    """把缓存财务补到 `end_stat`。`frame` 是取回来的新行（测试注入假数据）。

    返回 {status, rows_added, stat_max, since, through}。`frame=None` 且无缺口时
    零成本退出；有缺口但没给 frame 视为"取数由调用方负责"，这里只负责并库。
    """
    span = fin_gap(store, end_stat)
    if span is None:
        return {"status": "no-gap", "rows_added": 0,
                "stat_max": str(last_stat_cached(store)),
                "note": f"缓存财务已覆盖到 {last_stat_cached(store)}，无缺口"}
    since, through = span
    if dry_run:
        rows = 0 if frame is None else int(len(frame))
        return {"status": "dry-run", "rows_added": 0, "planned_rows": rows,
                "since": str(since), "through": str(through),
                "note": f"dry-run：计划补 {rows:,} 行（{since} → {through}），未写回"}
    added = append_fundamentals(store, frame)
    stat_max = last_stat_cached(store)
    if added == 0:
        return {"status": "no-new-rows", "rows_added": 0, "stat_max": str(stat_max),
                "since": str(since), "through": str(through),
                "note": "上游已核对，但没有比缓存更新的报告期（尚未到披露期或源端未发）"}
    return {"status": "appended", "rows_added": added, "stat_max": str(stat_max),
            "since": str(since), "through": str(stat_max)}


def append_cashflow(store: ParquetStore, frame: pd.DataFrame, *,
                    since: date) -> dict:
    """把新口径的现金流并进 `cashflow.parquet`，返回 `{rows_added, replaced, kept_old}`。

    `since` 是**口径缝**：`stat_date < since` 的行一行不动（那是早期数据源的
    旧快照，分母口径与现在不同，改不了也不该假装能改）；`stat_date >= since` 的行
    以新口径为准，同一 `(code, stat_date)` 新值胜出。

    缝右侧**旧行没有被新值覆盖到的，留着不删**（计入 `kept_old`）：删掉等于把
    "这只票这一期原来有数据"静默抹成"从来没有"——那是数据丢失，不是清洗。要判断
    "这块是旧口径"只能靠 `since` 那一天，不能靠行的有无。

    去重键 `(code, stat_date)`、排序 `(code, stat_date)`：与 `append_fundamentals`
    同一套不变量，下游 one_to_one 合并才不会炸。
    """
    if frame is None or frame.empty:
        return {"rows_added": 0, "replaced": 0, "kept_old": 0, "dropped_before_seam": 0}
    needed = ("code", "stat_date", "cfo_or", "cfo_np")
    missing = [c for c in needed if c not in frame.columns]
    if missing:
        raise CacheError(f"新现金流缺少列 {missing}，拒绝并库（写进去就再也分不出来了）")
    new = frame.copy()
    new["code"] = new["code"].astype(str).str.zfill(6)
    for col in ("ann_date", "stat_date"):
        if col in new.columns:
            new[col] = pd.to_datetime(new[col], errors="coerce").dt.normalize()
    new = new.dropna(subset=["code", "stat_date"])
    seam = pd.Timestamp(since)
    # 缝左侧的行属于旧快照的域：即使调用方多取了，也不让它越过缝去改写历史。
    early = int((new["stat_date"] < seam).sum())
    new = new[new["stat_date"] >= seam]
    if new.empty:
        return {"rows_added": 0, "replaced": 0, "kept_old": 0,
                "dropped_before_seam": early}

    key = ["code", "stat_date"]
    if store.has("cashflow"):
        old = store.frame("cashflow")
    else:
        old = pd.DataFrame(columns=new.columns)
    for col in ("ann_date", "stat_date"):
        if col in old.columns:
            old[col] = pd.to_datetime(old[col], errors="coerce").dt.normalize()

    if old.empty:
        merged = new
        added, replaced, kept = len(new), 0, 0
    else:
        left = old[old["stat_date"] < seam]
        right = old[old["stat_date"] >= seam]
        new_keys = set(new[key].itertuples(index=False, name=None))
        old_keys = set(old[key].itertuples(index=False, name=None))
        right_keys = set(right[key].itertuples(index=False, name=None))
        added = len(new_keys - old_keys)
        replaced = len(new_keys & right_keys)
        kept = len(right_keys - new_keys)
        # 新行排在最前 + `keep="first"` ⇒ 同一键上新的胜出；左侧旧行只在没有新值时才留下。
        merged = pd.concat([new, right, left], ignore_index=True)
        merged = merged.drop_duplicates(key, keep="first")

    merged = merged.sort_values(key).reset_index(drop=True)
    order = [c for c in ("code", "ann_date", "stat_date", "cfo_or", "cfo_np")
             if c in merged.columns]
    merged = merged[order + [c for c in merged.columns if c not in order]]
    store.replace("cashflow", merged)
    return {"rows_added": added, "replaced": replaced, "kept_old": kept,
            "dropped_before_seam": early}


def update_cashflow(store: ParquetStore, *, end_stat: date,
                    frame: pd.DataFrame | None = None, rebuild: bool = False,
                    dry_run: bool = False) -> dict:
    """把现金流补到 `end_stat`。`frame` 是取回来的新行（测试注入假数据）。

    返回 `{status, rows_added, stat_max, since, through}`，与 `update_fundamentals`
    同一套形状，但**缺口各算各的**：指标表补到位不等于现金流表补到位（两张表的最
    新报告期本来就不同）。`rebuild=True` 从 `CASHFLOW_REBUILD_START` 起重打，缝左侧
    的旧快照行原样保留——这是口径切换，不是数据修复。

    与指标表一样，**迟到更正的报告期这段增量抓不到**：季度窗口是左开的，窗口外的
    更正要等下一次 `rebuild`。写在这里是因为"没抓到"和"源端没发"在账面上长一样。
    """
    span = cashflow_gap(store, end_stat, rebuild=rebuild)
    if span is None:
        return {"status": "no-gap", "rows_added": 0,
                "stat_max": str(last_cashflow_stat(store)),
                "note": f"现金流缓存已覆盖到 {last_cashflow_stat(store)}，无缺口"}
    since, through = span
    if dry_run:
        rows = 0 if frame is None else int(len(frame))
        return {"status": "dry-run", "rows_added": 0, "planned_rows": rows,
                "since": str(since), "through": str(through),
                "note": f"dry-run：计划补 {rows:,} 行（{since} → {through}），未写回"}
    if frame is None:
        # 有缺口却没给数据：不许报成"已更新"。缺口还在，就是没补上。
        return {"status": "no-data", "rows_added": 0,
                "stat_max": str(last_cashflow_stat(store)),
                "since": str(since), "through": str(through),
                "note": f"缺口 {since} → {through} 没补上：没有取数结果"}
    counts = append_cashflow(store, frame, since=since)
    stat_max = last_cashflow_stat(store)
    out = {"status": "appended", "rows_added": counts["rows_added"],
           "replaced": counts["replaced"], "kept_old": counts["kept_old"],
           "stat_max": str(stat_max), "since": str(since), "through": str(stat_max)}
    if counts["rows_added"] == 0 and counts["replaced"] == 0:
        out["status"] = "no-new-rows"
        out["note"] = "上游已核对，但没有比缓存更新的报告期（尚未到披露期或源端未发）"
    elif counts["dropped_before_seam"]:
        out["note"] = (f"{counts['dropped_before_seam']:,} 行落在缝 {since} 之前，"
                       "按口径切换规则丢弃（旧快照的域不重写）")
    return out


@contextmanager
def cninfo_fin_source(codes: Sequence[str] | None,
                      quarters: Sequence[tuple[int, int]], *,
                      workers: int | None = None):
    """跑一次巨潮取数，产出 `{fundamentals, cashflow, summary}`。

    同进程直连，不起子进程、不落临时 parquet；**必须给具体代码清单**，它不派生股票池。
    一次往返同时出两张表：现金流（`cfo_or`/`cfo_np`）是独立数据集，域跟它自己的
    报告期走，不跟着指标表。

    `summary` 里 `missed`/`failed` 是"无披露"与"取数失败"，另外还有 `unknown`（源端没有
    这个代码，退市/写错）、`undated`（补到数但找不到公告日，PIT 上不可用）、`degenerate`
    （TTM 算不了、退回年化）、`fallback`（bps 退回期末权益 / 股本取更晚的一条）。
    这四个是质量水位：宁可多打一行，也不要让它们静默成空值。
    """
    from data.sources import cninfo_fin

    if not quarters:
        raise CacheError("季度窗口为空：没有要补的报告期")
    if not codes:
        raise CacheError("cninfo 通道必须给具体代码清单：它不派生股票池")
    run = cninfo_fin.fetch_quarters(codes, quarters,
                                    workers=workers or cninfo_fin.WORKERS)
    summary = run.summary()
    summary.update({"missed": list(run.missing), "failed": list(run.failed),
                    "unknown": list(run.unknown), "undated": list(run.undated),
                    "degenerate": list(run.degenerate),
                    "fallback": list(run.fallback)})
    yield {"fundamentals": run.frame, "cashflow": run.cash, "summary": summary}


def _report_source(name: str, summary: dict) -> None:
    """把这次取数的账目打出来。分类分开打：混在一行就没人看得见少的是哪一类。"""
    print(f"  {name} 通道：指标 {summary['rows']:,} 行，"
          f"现金流 {summary.get('cashflow_rows', 0):,} 行，"
          f"无披露 {len(summary.get('missed') or []):,} 只，"
          f"失败 {len(summary.get('failed') or []):,} 只")
    for key, label in (("unknown", "源端无此代码"), ("undated", "缺公告日（丢弃）"),
                       ("degenerate", "TTM 退化为年化"), ("fallback", "口径降级")):
        if summary.get(key):
            print(f"  {label} {len(summary[key]):,}：{list(summary[key])[:5]}")


def cli(argv: Sequence[str] | None = None) -> int:
    """`python -m data.update_fin --end-stat 2026-09-30 [--limit 5] [--dry-run]
    [--rebuild-cashflow]`"""
    import argparse

    from core.settings import load_settings
    from data.sources.cninfo_fin import SourceError as FinSourceError

    parser = argparse.ArgumentParser(prog="data.update_fin", description="按季增量更新财务缓存")
    parser.add_argument("--end-stat", required=True, help="补到哪个报告期 YYYY-MM-DD（季末）")
    parser.add_argument("--limit", type=int, default=0, help="只补前 N 只（试跑用）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写回")
    parser.add_argument("--rebuild-cashflow", action="store_true",
                        help="现金流不看缓存到哪儿，一律从源端能复算的最早期（2021Q4）重取。"
                             "换口径后只跑一次：旧快照用的是旧数据源的分母。")
    parser.add_argument("--source", choices=("cninfo",), default="cninfo",
                        help="取数通道，只有 cninfo（巨潮三表原文，口径自己算）。"
                             "参数保留，是为了让既有命令行与任务定义继续原样可跑。")
    parser.add_argument("--config", default=None)
    parser.add_argument("--cache", default=None,
                        help="写回哪个目录，默认取 config.yaml 的 paths.raw_cache。")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    target = Path(args.cache) if args.cache else (settings.paths.raw_cache or settings.paths.data_store)
    if not target.is_absolute():
        target = (settings.paths.root / target).resolve()
    store = ParquetStore(target)
    end_stat = date.fromisoformat(args.end_stat)
    try:
        fin_span = fin_gap(store, end_stat)
        cash_span = cashflow_gap(store, end_stat, rebuild=args.rebuild_cashflow)
    except CacheError as exc:
        print(f"财务增量更新失败：{exc}")
        return 1
    if fin_span is None and cash_span is None:
        print(f"缓存财务已覆盖到 {last_stat_cached(store)}，"
              f"现金流已覆盖到 {last_cashflow_stat(store)}，两张表都无缺口。")
        return 0
    # 两张表各算各的缺口，但共用同一次取数：季度窗口取**并集**，取回来的行按表分开并。
    # 分开算的理由很实在：指标表补到 2026Q3 时现金流可能还停在 2025Q4，只按指标表
    # 判缺口会让现金流永远等不到自己的那一季。
    windows: list[tuple[int, int]] = []
    for span in (fin_span, cash_span):
        if span is not None:
            windows.extend(quarters_after(*span))
    quarters = sorted(set(windows))
    if not quarters:
        print(f"缺口里没有新的报告期（指标 {fin_span}，现金流 {cash_span}），不取数。")
        return 0
    codes = resolve_codes(store, limit=args.limit)
    qtext = ",".join(f"{y}Q{q}" for y, q in quarters)

    def _span_text(span: tuple[date, date] | None) -> str:
        return "已齐" if span is None else f"{span[0]} → {span[1]}"

    print(f"指标缺口 {_span_text(fin_span)}，现金流缺口 {_span_text(cash_span)}，"
          f"季度窗口 {qtext}，{len(codes):,} 只股票"
          f"{'（dry-run，不写回）' if args.dry_run else ''}")
    if args.limit:
        print(f"  --limit {args.limit}：只取清单前 {len(codes)} 只（试跑）")

    try:
        with cninfo_fin_source(codes, quarters) as source:
            summary = source["summary"]
            _report_source(args.source, summary)
            if args.dry_run:
                print("  dry-run 到此为止：fundamentals 与 cashflow 都没有写回")
                return 0
            results: list[tuple[str, dict]] = []
            if fin_span is not None:
                results.append(("fundamentals", update_fundamentals(
                    store, end_stat=fin_span[1], frame=source["fundamentals"])))
            if cash_span is not None:
                results.append(("cashflow", update_cashflow(
                    store, end_stat=cash_span[1], frame=source["cashflow"],
                    rebuild=args.rebuild_cashflow)))
    except (CacheError, FinSourceError) as exc:
        print(f"财务增量更新失败：{exc}")
        return 1
    for name, result in results:
        print(f"完成 {name}：{result['status']}，新增 {result['rows_added']:,} 行，"
              f"报告期到 {result.get('stat_max')}")
        if result.get("note"):
            print(f"  备注 {result['note']}")
    if summary.get("failed"):
        print(f"  {len(summary['failed']):,} 只取数失败：{summary['failed'][:5]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
