# Copyright https://aquantai.hongsu.top/

"""查 staging 里每只股票的逐年行数，找"整年静默消失"。

背景：长区间请求取中证1000 的 2010–2025 日线时，2011 全年只剩一行，接口不报错。
如果个股也有同样的毛病，那整份样本里会有若干只股票凭空少一年，而
单只行数中位数看起来完全正常——这正是最难发现的一类数据缺陷。

判据：某年一只股票 0 行，但它的上市年份早于该年、且缓存里下一年（或更晚）有数据，
就记一次"缺年"。上市当年与退市当年不判（本来就可能只有几个月）。
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

import config

STAGING = config.CACHE_DIR / "_staging"


def main() -> int:
    files = sorted(STAGING.glob("*.parquet"))
    if not files:
        print("staging 为空")
        return 0
    rows = []
    for p in files:
        try:
            df = pd.read_parquet(p, columns=["date"])
        except Exception as exc:  # noqa: BLE001
            rows.append({"code": p.stem, "error": type(exc).__name__})
            continue
        y = pd.to_datetime(df["date"]).dt.year.value_counts().sort_index()
        rows.append({"code": p.stem, "first": int(y.index.min()), "last": int(y.index.max()),
                     "years": list(y.index), "total": int(y.sum())})
    ok = [r for r in rows if "years" in r]
    years_all = sorted({yr for r in ok for yr in r["years"]})
    print(f"staging {len(files)} 只，可读 {len(ok)} 只，年份覆盖 {years_all[0]}–{years_all[-1]}")

    # 逐年缺年统计：只要某只在这年无数据、而它在更晚的年份有数据，就算缺
    gaps = []
    for r in ok:
        have = set(r["years"])
        for yr in range(r["first"], r["last"]):
            if yr not in have:
                gaps.append((r["code"], yr))
    print(f"整年缺失（上市后、退市前的空年）：{len(gaps)} 处")
    for code, yr in gaps[:20]:
        print(f"  {code} 缺 {yr}")
    if len(gaps) > 20:
        print(f"  …另有 {len(gaps) - 20} 处")

    t = pd.Series([r["total"] for r in ok])
    print(f"单只总行数：中位 {t.median():.0f}，最小 {t.min():.0f}，最大 {t.max():.0f}"
          f"，少于 500 行的 {int((t < 500).sum())} 只")
    short = sorted(ok, key=lambda r: r["total"])[:10]
    print("行数最少的 10 只：")
    for r in short:
        print(f"  {r['code']} {r['first']}–{r['last']} 共 {r['total']} 行")
    bad = [r for r in rows if "error" in r]
    if bad:
        print(f"读不出来 {len(bad)} 个：{[b['code'] for b in bad[:10]]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
