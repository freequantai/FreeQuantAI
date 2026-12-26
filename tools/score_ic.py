# Copyright https://aquantai.hongsu.top/

"""样本外 IC：拿账户库 `daily_universe` 里**实际打过的分**，对远期收益算截面相关。

为什么不让日报的滚动 IC 顶替它：日报算的是**最近 20 个截面**（`window=20`），
它回答"这个月因子还灵不灵"，不回答"这一年怎么样"。跨整年的样本外复盘必须用
全区间，否则 2026-11 值那段回升会盖住 2026-06 值那段垮塌。

两处口径必须写死，否则算出来的数没有对照对象：

1. **用的是打过分的池子，不是全市场。** 打分只在入池的 3,400～3,700 只上做，
   IC 的分母就是这些票；拿全市场去配对等于换了一个问题。
2. **IC 与 RankIC 都要报。** 16.6 把两者当两个指标：IC 是 Pearson（会被极值拉伸），
   RankIC 是 Spearman（不会）。只有两者都站得住，才说明信号不是靠少数票撑的。

实现直接调 `research/evaluate.ic_series` —— 它是规格 16.6 判定流程里用的那一份。
不在这里重写公式，是因为"换个算法得到另一组数"时，要讨论的应该是口径而不是让
报告好看一点。`research/` 下面的模块是当脚本跑的（顶层 `import config`），所以这里
把 `research/` 插到 `sys.path` 最前面，并且**不导入应用侧的 `data` 包**：两个同名
`data` 在同一进程里会撞车，那正是 `--fetch` 坏掉的原因（见 data/update.py）。

用法：
    python tools/score_ic.py --config data_store/replay2026.yaml \\
        --start 2026-01-05 --end 2026-11-13 --horizon 20
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# **顺序是有意义的。** 先让应用侧的 `data` 包进 `sys.modules`，再把 `research/` 插到
# 搜索路径最前面。反过来做的话，`core.data_portal` 里的 `from data.cache import ...`
# 会解析到 `research/data.py`（那也是叫 data 的一个模块），报的却是
# `'data' is not a package` —— 一个和真实原因毫无关系的错误。这正是 `--fetch`
# 坏掉过的那次撞车（见 data/update.py 的注释），只不过这次发生在另一个方向上。
from core.settings import load_settings  # noqa: E402

sys.path.insert(0, str(ROOT / "research"))
import config  # noqa: E402  （research/config.py：只有 pathlib，没有别的依赖）
from evaluate import ic_series, ic_summary  # noqa: E402  （research/evaluate.py）


def _read_prices(path: Path, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """只读 date / code / close 三列。`prices.parquet` 有 373 MB、近 1,400 万行，
    整表读进来只为算一年的 IC 是浪费。"""
    import pyarrow.parquet as pq

    try:
        table = pq.read_table(path, columns=["date", "code", "close"],
                              filters=[("date", ">=", start), ("date", "<=", end)])
        return table.to_pandas()
    except Exception:  # noqa: BLE001 - date 不是可下推的日期类型时退回整表再筛
        frame = pq.read_table(path, columns=["date", "code", "close"]).to_pandas()
        stamp = pd.to_datetime(frame["date"])
        return frame[(stamp >= start) & (stamp <= end)].assign(date=stamp)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="样本外 IC（按账户库实际打过的分）")
    parser.add_argument("--config", default=None)
    parser.add_argument("--db", default=None, help="默认取配置里的数据库")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--horizon", type=int, default=20, help="远期收益的交易日数，默认 20")
    parser.add_argument("--min-obs", type=int, default=0, help="0 表示用 config.MIN_CROSS_SECTION")
    parser.add_argument("--top", type=int, default=40, help="分位收益看前/后多少名，默认 40（7.6.2 的买入口径）")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    db_path = Path(args.db) if args.db else Path(settings.paths.database)
    start, end = pd.Timestamp(args.start), pd.Timestamp(args.end)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        scores = pd.read_sql_query(
            "SELECT trade_date, code, score FROM daily_universe"
            " WHERE score IS NOT NULL AND trade_date BETWEEN ? AND ?",
            conn, params=(args.start, args.end))
    finally:
        conn.close()
    if scores.empty:
        print(f"{db_path} 在 {args.start} ~ {args.end} 没有打过分：先跑 --factors")
        return 1

    score = scores.pivot(index="trade_date", columns="code", values="score")
    score.index = pd.to_datetime(score.index)

    # 多读一段：最后一行的 20 日远期收益要用到 end 之后的价格。多读 60 个自然日足够
    # 覆盖 20 个交易日（春节长假也不超过 20 个自然日）。
    close = _read_prices(Path(settings.paths.raw_cache) / "prices.parquet",
                         start, end + pd.Timedelta(days=60))
    close["date"] = pd.to_datetime(close["date"])
    price = close.pivot_table(index="date", columns="code", values="close", aggfunc="last")

    fwd = price.shift(-args.horizon) / price - 1.0
    common = score.index.intersection(fwd.index)
    score, fwd = score.loc[common], fwd.loc[common]

    print(f"库 {db_path}")
    print(f"区间 {args.start} ~ {args.end}，{len(common)} 个截面 × 最多 {score.shape[1]} 只，"
          f"远期 {args.horizon} 个交易日")

    rows = []
    for label, method in (("IC", "pearson"), ("RankIC", "spearman")):
        series = ic_series(score, fwd, args.min_obs or None, method=method)
        stats = ic_summary(series)
        rows.append((label, series, stats))
        print(f"{label:>7}  均值 {stats['mean']:+.4f}  IC_IR {stats['ir']:+.3f}  "
              f"t {stats['t']:+.1f}  正占比 {stats['pos_ratio']:.1%}  截面 {stats['n']}")

    print("")
    print("逐月（RankIC 均值 / 截面数）：")
    rank = rows[1][1].dropna()
    last = rank.index.max()
    # 这里用 ASCII 的 `-`：控制台是 GBK，U+2212 的减号编不出来，脚本会死在最后一行。
    print(f"  注：最后一天只能算到 D-{args.horizon}（{last:%Y-%m-%d}），"
          f"这一段以后还没有收益，不参与。")
    for month, group in rank.groupby(rank.index.strftime("%Y-%m")):
        print(f"  {month}  {group.mean():+.4f}  {len(group):>3} 个截面")

    # 分位收益：IC 是"排序对不对"，这里是"按这个排序真买到手能拿多少"。两者会分叉——
    # 6 只的组合从 3,500 只里挑 6 只，IC 再高也可能落到分子上的少数票手里。把这一段
    # 单独打出来，才知道亏钱是信号失灵还是集中度把信号抵掉了。
    print("")
    print(f"分位收益（持有 {args.horizon} 个交易日，等权、不含费用）：")
    order = score.rank(axis=1, ascending=False)
    # 后 N 名用"排名序号 > 入池只数 − N"来挑。**不要**对 `order` 再做一次升序 rank：
    # 排名本来就是 1..n 的排列，再排一次会原样返回它自己，前 40 与后 40 于是变成同一
    # 批股票、两个数一位不差——那种"太整齐"的结果就是索引写错了，不是市场规律。
    ranked = order.notna().sum(axis=1).to_numpy()[:, None]
    worst = pd.DataFrame(order.to_numpy() > ranked - args.top,
                         index=order.index, columns=order.columns)
    top = fwd.where(order <= args.top).mean(axis=1)
    bottom = fwd.where(worst).mean(axis=1)
    pool = fwd.where(score.notna()).mean(axis=1)
    scale = config.ANNUAL_TRADING_DAYS / args.horizon
    print(f"  前 {args.top} 名  每期 {top.mean():+.3%}  折年 {top.mean() * scale:+.2%}")
    print(f"  后 {args.top} 名  每期 {bottom.mean():+.3%}  折年 {bottom.mean() * scale:+.2%}")
    print(f"  全池均等权    每期 {pool.mean():+.3%}  折年 {pool.mean() * scale:+.2%}")
    print(f"  前 {args.top} 相对全池  每期 {(top - pool).mean():+.3%}  "
          f"折年 {(top - pool).mean() * scale:+.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
