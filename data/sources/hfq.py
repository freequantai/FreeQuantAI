# Copyright https://aquantai.hongsu.top/

"""后复权衔接：只靠交易所报表，把当天的不复权四价接成后复权四价。

交易所给的是不复权价与"前收"（除权参考价），缓存里要的是后复权四价。两者之间只差
一个当日因子 F，而 F 可以一天一天滚出来：

    F_t = F_{t-1} × close_raw_{t-1} / prev_close_raw_t
    hfq = F_t × raw

道理是后复权序列在除权日必须连续：hfq_t/hfq_{t-1} 等于真实涨跌，而真实涨跌就是从
"前收"算起的比值。**前收已经把送转与派息合成一个比值**，所以不需要另取一张分红表
——这是它唯一但决定性的好处。

2026-11-28 用两个交易日、2,905 只深市股票实测（见 `--verify`）：

* 2,896 只当日无除权，推算值与缓存里的后复权四价**零误差**（float32 精度）；
* 9 只除权股，推算值与旧通道（已下线）**事后重取**的值一致到小数位（000951 84.528679、
  002001 899.255371）。缓存里那 9 行反而是错的：19:33 取数时因子表还没更新，
  而 append-only 把它冻住了——这件事本身就是"自己抓、自己落盘"的理由。

用法：

    .\\.venv\\Scripts\\python.exe -m data.sources.hfq --verify 2026-11-27
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np
import pandas as pd

HFQ_COLUMNS = ("open", "high", "low", "close")
EVIDENCE = Path("research/cache")
# 相对误差阈值。存量是 float32（约 7 位有效数字），留四个数量级余量。
TOLERANCE = 1e-4
# "前收变了"的判定：半个最小报价单位。低于它的差是四舍五入，不是除权。
EX_RIGHTS_EPS = 0.005


class MissingAnchor(RuntimeError):
    """这些代码找不到锚点（新股、或缓存里还没有它）。

    不能默认给 1：给 1 等于声称"它从上市起没有除过权"，对一只已上市多年的票是错
    的，而且错了不会报错——只会在某天忽然跳一下。
    """

    def __init__(self, codes: Sequence[str]) -> None:
        self.codes = list(codes)
        shown = "、".join(self.codes[:10])
        super().__init__(f"{len(self.codes)} 只没有锚点：{shown}"
                         f"{'…' if len(self.codes) > 10 else ''}")


@dataclass
class Roll:
    factors: pd.Series
    missing: list[str]
    ex_rights: list[str]

    def summary(self) -> str:
        return (f"因子 {len(self.factors):,} 只，缺锚点 {len(self.missing)} 只，"
                f"当日除权 {len(self.ex_rights)} 只")


def anchor_factors(anchor: pd.DataFrame) -> pd.Series:
    """昨日因子：F = close / close_raw（`anchor` 按代码索引）。"""
    close = anchor["close"].astype(float)
    raw = anchor["close_raw"].astype(float)
    return (close / raw).where(raw > 0)


def roll_factors(raw: pd.DataFrame, anchor: pd.DataFrame, *,
                 default: float | None = None) -> Roll:
    """把昨日的因子滚到今天。

    `raw`：交易所当日行，需含 `code` / `close_raw` / `prev_close_raw`。
    `anchor`：每只最后一次有行情的那一行，需含 `code` / `close` / `close_raw`。
    `default`：没有锚点时用的因子（新股用 1.0）；不给就抛 `MissingAnchor`。
    """
    anchor = anchor.set_index("code") if "code" in anchor.columns else anchor
    today = raw.set_index(raw["code"].astype(str).str.zfill(6))
    code = today.index
    close_prev = anchor["close_raw"].astype(float).reindex(code)
    f_prev = anchor_factors(anchor).reindex(code)

    missing = [str(c) for c in code[f_prev.isna()]]
    if missing and default is None:
        raise MissingAnchor(missing)
    if default is not None:
        f_prev = f_prev.fillna(float(default))

    prev_close = today["prev_close_raw"].astype(float)
    # 前收为空（停牌/源端漏列）时不能滚：沿用昨日因子，不去猜。
    ratio = (close_prev / prev_close).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    factors = (f_prev * ratio).astype(float)

    moved = (close_prev - prev_close).abs()
    ex_rights = [str(c) for c in code[moved.gt(EX_RIGHTS_EPS).fillna(False).to_numpy()]]
    return Roll(factors=factors, missing=missing, ex_rights=ex_rights)


def to_hfq(raw: pd.DataFrame, factors: pd.Series) -> pd.DataFrame:
    """不复权四价 × 当日因子 → 与 `prices.parquet` 同名同顺序的一行一天。

    停牌日交易所仍有行，只是四价为空：这里保持为空，不填 0、不沿用昨收。
    """
    out = raw.copy()
    out["code"] = out["code"].astype(str).str.zfill(6)
    factor = factors.reindex(out["code"]).to_numpy(dtype=float)
    out["close"] = out["close_raw"].astype(float).to_numpy() * factor
    for col in ("open", "high", "low"):
        if col in out.columns:
            out[col] = out[col].astype(float).to_numpy() * factor
    keep = ["date", "code", "open", "high", "low", "close", "close_raw",
            "prev_close_raw", "volume", "amount"]
    out = out[[c for c in keep if c in out.columns]]
    for col in keep[2:]:
        if col in out.columns:
            out[col] = out[col].astype("float32")   # 与存量一致
    return out


def _evidence_path(cache: Path, day: str, source: str) -> Path:
    """当日交易所行落在哪。

    证据跟着**取数侧**走：缓存目录里通常没有它，只有取数落盘目录有。只认
    `--cache` 的话，换一份缓存复算时反而校验不了——`szse_daily --compare-from`
    踩过同一个坑。
    """
    for base in (Path(cache), EVIDENCE):
        path = Path(base) / "evidence" / source / f"{day}.parquet"
        if path.exists():
            return path
    raise FileNotFoundError(
        f"没有 {day} 的 {source} 落盘行（找过 {cache} 与 {EVIDENCE}）：先跑一次 "
        f"`python -m data.sources.{source}_daily --compare {day}`")


def verify(cache: Path = EVIDENCE, day: str = "", source: str = "szse",
           tolerance: float = TOLERANCE) -> dict:
    """拿交易所当日行推算后复权，与缓存逐只比。

    分两组看结论完全不同：**除权那天不一致是预期的**（缓存是取数当时的旧因子），
    其余任何不一致都是推导本身错了，必须当失败。

    `source` 只是 `evidence/<来源>/` 的目录名（`szse` / `sse`）。两市的衔接公式
    是同一条，因为交易所给的"前收"都是除权参考价。
    """
    from data.cache import ParquetStore

    cache = Path(cache)
    target = pd.Timestamp(day)
    prices = ParquetStore(cache).frame("prices")
    prices["date"] = pd.to_datetime(prices["date"], errors="coerce").dt.normalize()
    prices["code"] = prices["code"].astype(str).str.zfill(6)

    src = pd.read_parquet(_evidence_path(cache, day, source))
    src["code"] = src["code"].astype(str).str.zfill(6)

    history = prices[prices["date"] < target].sort_values("date")
    # 锚点要取"最后一次真正有价的那一行"，不是"最后一行"：停牌日缓存里也有行，只是四价
    # 为空。按最后一行取会得到 F=NaN，再被当成"这票没有历史"，报一堆假缺锚点。
    usable = history["close"].gt(0) & history["close_raw"].gt(0)
    anchor = history[usable].groupby("code", as_index=False).tail(1)
    # 校验时可以给 1.0：没有锚点就是"缓存里一行都没有"，那就是上市首日，hfq 等于不复权。
    # 生产链路上不这么用（见 `roll_factors` 的 `default`）。
    roll = roll_factors(src, anchor, default=1.0)
    rolled = to_hfq(src, roll.factors).set_index("code")

    cached = prices[(prices["date"] == target) &
                    (prices["code"].isin(rolled.index))].set_index("code")
    codes = rolled.index.intersection(cached.index)
    ex_rights = set(roll.ex_rights) & set(codes)
    # 停牌行：交易所说"没成交"，缓存里却回填了昨收的四个价。两边不是不一致，
    # 是**没法比**。单列出来，别让它混进"零误差"里冒充已核对。
    stalled = rolled.loc[codes, list(HFQ_COLUMNS)].isna().all(axis=1)
    suspended = sorted(str(c) for c in codes[stalled.to_numpy()])

    issues: dict[str, list[dict]] = {}
    hard = 0
    for col in HFQ_COLUMNS:
        mine = rolled.loc[codes, col].astype(float)
        theirs = cached.loc[codes, col].astype(float)
        rel = (mine - theirs).abs() / theirs.abs().where(theirs.abs() > 0, np.nan)
        bad = rel[rel > tolerance].dropna()
        plain = [str(c) for c in bad.index if c not in ex_rights]
        hard += len(plain)
        issues[col] = [{"code": str(c), "rolled": float(mine[c]),
                        "cached": float(theirs[c]),
                        "ex_rights": str(c) in ex_rights}
                       for c in bad.index[:20]]
    return {
        "day": day,
        "source": source,
        "rows": len(codes),
        "ex_rights": sorted(ex_rights),
        "suspended": suspended,
        "missing": roll.missing,
        "counts": {col: len(v) for col, v in issues.items()},
        "hard_mismatches": hard,
        "samples": issues,
        "tolerance": tolerance,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data.sources.hfq",
                                     description="交易所行情 → 后复权衔接校验")
    parser.add_argument("--verify", metavar="DAY", required=True,
                        help="用该日的交易所落盘行推算，与缓存逐只比")
    parser.add_argument("--cache", default=str(EVIDENCE), help="行情缓存目录")
    parser.add_argument("--source", default="szse", choices=("szse", "sse"),
                        help="用哪一市的落盘行（evidence/<来源>/<日>.parquet）")
    args = parser.parse_args(argv)

    try:
        result = verify(Path(args.cache), args.verify, args.source)
    except (FileNotFoundError, MissingAnchor) as exc:
        print(f"无法校验：{exc}")
        return 2

    print(f"{result['day']} {result['source']} 后复权推算：比对 {result['rows']:,} 只，"
          f"容差 {result['tolerance']:g}")
    print(f"  当日除权 {len(result['ex_rights'])} 只：{result['ex_rights'][:10]}")
    if result["suspended"]:
        shown = "、".join(result["suspended"][:10])
        tail = "…" if len(result["suspended"]) > 10 else ""
        print(f"  停牌 {len(result['suspended'])} 只（交易所没成交、缓存回填了昨收，"
              f"不计入比对）：{shown}{tail}")
    if result["missing"]:
        shown = "、".join(result["missing"][:10])
        tail = "…" if len(result["missing"]) > 10 else ""
        print(f"  缺锚点 {len(result['missing'])} 只（缓存里没有历史，按当天不复权处理）"
              f"：{shown}{tail}")
    for col, count in result["counts"].items():
        print(f"  {col} 不一致 {count}")
        for row in result["samples"][col][:5]:
            mark = "（除权日，缓存是旧因子）" if row["ex_rights"] else ""
            print(f"    {row['code']} 推算 {row['rolled']:.4f} / "
                  f"缓存 {row['cached']:.4f}{mark}")
    if result["hard_mismatches"]:
        print(f"结论：非除权行有 {result['hard_mismatches']} 处不一致——推导本身错了。")
        return 1
    print("结论：除除权日外零误差，可以直接接管后复权。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
