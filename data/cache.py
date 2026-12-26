# Copyright https://aquantai.hongsu.top/

"""底层表存储：Parquet 文件的读与原子写。

这一层**不是**数据入口——数据入口是 `core.data_portal.DataPortal`（2.2）。
这里只负责"把 parquet 读成 DataFrame"，不做任何 as-of 判断。分层的原因很直接：
as-of 是策略正确性的前提，必须只有一个地方实现；如果每张表各自过滤一次，
总有一天会有第三处忘了过滤。

原子写（6.1.1）：同目录写临时文件，成功后 `os.replace` 覆盖。直接写目标路径的话，
中途断电会留下一个截断的 parquet——它照样"存在"，读取侧优先读它，于是之后
每一次回测都栽在一个坏文件上，报错还指向 parquet 解析，看起来像数据源的问题。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Mapping

import pandas as pd

__all__ = [
    "CacheError",
    "TABLE_FILES",
    "FrameStore",
    "ParquetStore",
    "atomic_write_frame",
    "caliber_report",
    "read_frame",
]

# 表名 → 文件名。研究侧（research/cache）与正式侧（data_store）用同一套命名，
# 这样切换数据源只需要换目录，不需要换代码。
TABLE_FILES: dict[str, str] = {
    "prices": "prices.parquet",
    "fundamentals": "fundamentals.parquet",
    "cashflow": "cashflow.parquet",
    "index": "index.parquet",
    "universe": "universe.parquet",
    "industry": "industry.parquet",
}

# 每张表的必需列。缺列直接在读的时候报错，而不是让下游拿到一个 KeyError——
# 后者会出现在一个完全无关的模块里，找起来很费时间。
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "prices": ("date", "code", "open", "high", "low", "close", "amount"),
    "fundamentals": ("code", "ann_date", "stat_date", "roe_ttm", "debt_ratio", "eps_ttm", "bps"),
    "cashflow": ("code", "ann_date", "stat_date", "cfo_or", "cfo_np"),
    "index": ("date", "code", "close"),
    "universe": ("code", "name", "list_date", "delist_date", "board"),
    "industry": ("code", "industry_1"),
}

_DATE_COLUMNS = ("date", "ann_date", "stat_date", "list_date", "delist_date")


class CacheError(RuntimeError):
    """缓存文件缺失、列不全或类型不对。"""


def _normalise(name: str, df: pd.DataFrame) -> pd.DataFrame:
    missing = [c for c in REQUIRED_COLUMNS.get(name, ()) if c not in df.columns]
    if missing:
        raise CacheError(f"{name} 缺少列 {missing}；实际列 {list(df.columns)}")
    for col in _DATE_COLUMNS:
        if col in df.columns and not pd.api.types.is_datetime64_any_dtype(df[col]):
            df[col] = pd.to_datetime(df[col], errors="coerce")
    if "code" in df.columns and df["code"].dtype == object:
        df["code"] = df["code"].astype("string")
    return df


def read_frame(path: str | Path, name: str | None = None,
               columns: Iterable[str] | None = None) -> pd.DataFrame:
    """读一个 parquet。`name` 用来查必需列与做日期列归一。"""
    file_path = Path(path)
    if not file_path.exists():
        raise CacheError(f"缓存文件不存在：{file_path}")
    try:
        df = pd.read_parquet(file_path, columns=list(columns) if columns else None)
    except Exception as exc:  # noqa: BLE001 - pyarrow 的报错类型不稳定，原样带出去
        raise CacheError(f"读取 {file_path.name} 失败：{exc}") from exc
    return _normalise(name, df) if name else df


class FrameStore:
    """内存表存储。测试与合成数据用它，行为与 `ParquetStore` 一致。"""

    def __init__(self, frames: Mapping[str, pd.DataFrame]) -> None:
        self._frames = {k: _normalise(k, v.copy()) for k, v in frames.items()}

    def has(self, name: str) -> bool:
        return name in self._frames

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._frames))

    def frame(self, name: str) -> pd.DataFrame:
        if name not in self._frames:
            raise CacheError(f"存储里没有表 {name!r}；已有 {self.names()}")
        # 返回副本：调用方（DataPortal）会加临时列做过滤，不能污染存储。
        return self._frames[name].copy()


class ParquetStore:
    """目录式 parquet 存储，按表名懒加载并缓存。

    一张 `prices` 是 1,294 万行 / 308 MB，读一次约 3~5 秒；策略每天要读很多次，
    所以加载后常驻内存。按第零阶段的实测，全尺寸面板占约 1 GB，这台机器扛得住。
    """

    def __init__(self, cache_dir: str | Path, files: Mapping[str, str] | None = None) -> None:
        self.dir = Path(cache_dir)
        self.files = dict(files or TABLE_FILES)
        self._cache: dict[str, pd.DataFrame] = {}

    def has(self, name: str) -> bool:
        return name in self.files and (self.dir / self.files[name]).exists()

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(n for n in self.files if self.has(n)))

    def table_path(self, name: str) -> Path:
        if name not in self.files:
            raise CacheError(f"未知的表 {name!r}")
        return self.dir / self.files[name]

    def frame(self, name: str) -> pd.DataFrame:
        if name in self._cache:
            return self._cache[name]
        df = read_frame(self.table_path(name), name=name)
        self._cache[name] = df
        return df

    def reload(self, name: str) -> pd.DataFrame:
        self._cache.pop(name, None)
        return self.frame(name)

    def replace(self, name: str, df: pd.DataFrame) -> Path:
        """原子写回并**同步内存里的那一份**。

        自己拼 `atomic_write_frame` 再 `reload` 会把 1,294 万行读两遍；而写完不同步
        更糟——当天剩下的任务还看着旧行情，出错时查一周也查不出为什么"昨天补的数据
        今天还没用上"。
        """
        path = atomic_write_frame(df, self.table_path(name))
        self._cache[name] = df
        return path

    def describe(self) -> list[dict[str, object]]:
        """给 `main.py --check` 用的一览：表名、行数、列数、文件大小。"""
        out = []
        for name in self.names():
            path = self.table_path(name)
            df = self.frame(name)
            out.append({
                "table": name,
                "rows": len(df),
                "columns": len(df.columns),
                "mb": round(path.stat().st_size / 1024 / 1024, 1),
                "path": str(path),
            })
        return out

    def scan(self) -> list[dict[str, object]]:
        """只看页脚的表清单：行数取 parquet 元数据，列取 schema。

        与 `describe()` 的区别是**不读数据**。`prices` 是 1,294 万行 / 308 MB，
        `describe()` 会把它整张读进内存（3~5 秒、约 1 GB）；而启动自检只想确认
        "文件在、能解析、必需列齐全"，付不起这个代价。元数据在文件尾部，毫秒级。
        """
        import pyarrow.parquet as pq

        out: list[dict[str, object]] = []
        for name in self.names():
            path = self.table_path(name)
            try:
                handle = pq.ParquetFile(path)
                columns = list(handle.schema_arrow.names)
                rows = int(handle.metadata.num_rows)
            except Exception as exc:  # noqa: BLE001 - pyarrow 的报错类型不稳定，原样带出去
                raise CacheError(f"{path.name} 无法解析：{exc}") from exc
            missing = [c for c in REQUIRED_COLUMNS.get(name, ()) if c not in columns]
            out.append({
                "table": name,
                "rows": rows,
                "columns": len(columns),
                "missing": missing,
                "mb": round(path.stat().st_size / 1024 / 1024, 1),
                "path": str(path),
            })
        return out


def atomic_write_frame(df: pd.DataFrame, path: str | Path, **kwargs) -> Path:
    """原子写 parquet：先写同目录临时文件，成功后 `os.replace` 覆盖（6.1.1）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp{os.getpid()}")
    try:
        df.to_parquet(tmp, index=False, **kwargs)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def caliber_report(path: str | Path, days: int = 60) -> dict[str, object]:
    """行情口径体检，给 `main.py --check` 用（6.1.1 第 5 条）。

    查的是**不变量**，不是"看着像"：同一根 bar 里 `high ≥ max(open, close)`、
    `low ≤ min(open, close)`，且 `open/close` 的中位数接近 1。四列同口径时这三条恒成立；
    一旦有两列停在原始价，第一条立刻大面积违反，而"因子中位数"那类判据看不出——
    坏的那一段自己是自洽的。

    **要抽两个窗口**：最近 `days` 个交易日（当前口径），以及历史上每年的最后一个交易日。
    2026-11-14 那次事故正是"2010–2025 修好了、2026 段坏着"——只看最新一段会漏掉反向的
    "中间某年坏着"，只看中位数会漏掉整段。价格本体 13.9M 行，但 `date` 列只占 0.1 秒、
    按日期过滤走谓词下推（14 个行组，实测 0.02 秒/次），所以这套抽样不贵。
    """
    path = Path(path)
    stamps = pd.read_parquet(path, columns=["date"])["date"]
    unique = pd.DatetimeIndex(stamps.drop_duplicates().sort_values())
    if len(unique) == 0:
        return {"days": 0, "rows": 0, "ratio": float("nan"), "bad": 0, "bad_share": 0.0,
                "first": None, "last": None, "years": 0, "probe_rows": 0,
                "probe_bad": 0, "probe_bad_share": 0.0}

    recent = list(unique[-max(1, int(days)):])
    per_year = pd.Series(unique.to_numpy()).groupby(unique.year).max().tolist()
    picks = sorted(set(recent) | set(per_year))
    frame = pd.read_parquet(path,
                            columns=["date", "code", "open", "high", "low", "close", "close_raw"],
                            filters=[("date", "in", [stamp.to_pydatetime() for stamp in picks])])
    frame["date"] = pd.to_datetime(frame["date"])

    def _share(part: pd.DataFrame) -> tuple[int, int, float, float]:
        numbers = part[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
        usable = numbers.notna().all(axis=1) & (numbers > 0).all(axis=1)
        numbers = numbers[usable]
        if numbers.empty:
            return 0, 0, float("nan"), 0.0
        top = numbers[["open", "close"]].max(axis=1)
        bottom = numbers[["open", "close"]].min(axis=1)
        # 容差按 float32 落盘的末位噪声给，不是"允许一点点错"：真错起来是几倍，不是千分之几。
        bad = (numbers["high"] < top * (1 - 1e-3)) | (numbers["low"] > bottom * (1 + 1e-3))
        return len(numbers), int(bad.sum()), float((numbers["open"] / numbers["close"]).median()), \
            float(bad.mean())

    rows, bad, ratio, share = _share(frame[frame["date"].isin(set(recent))])
    probe_rows, probe_bad, _, probe_share = _share(
        frame[frame["date"].isin(set(per_year) - set(recent))])
    return {
        "days": len(recent), "rows": rows, "ratio": ratio, "bad": bad, "bad_share": share,
        "first": str(unique[0].date()), "last": str(unique[-1].date()),
        "years": len(per_year), "probe_rows": probe_rows, "probe_bad": probe_bad,
        "probe_bad_share": probe_share,
    }
