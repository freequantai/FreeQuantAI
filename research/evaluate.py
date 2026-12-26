# Copyright https://aquantai.hongsu.top/

"""评估层：IC、分位数组合、多空、半衰期、策略回测与三组对照（16.2 / 16.4 / 16.6）。

所有函数只读宽表，不碰数据库、不写文件。

一个刻意的简化要先说清楚：Phase Zero 的回测只处理「排名跌出缓冲区」与
「持有满 30 日」两类离场，默认不模拟事件止损、除权强制卖出、停牌复牌顺延。
这些摩擦会在正式回测（第五阶段）里补齐；Phase Zero 只回答一个问题——
**因子扣费后还有没有信息量**，不需要把执行细节做到最后一位小数。

但有三项是"明知该有、不能再留白"的，都以**默认关闭**的方式实现，因为默认开着
会让 14.33% 这个基准在改动前后无法逐位可比：

1. 跌停卖不掉（7.7.4）——`simulate(limit_down=...)`：卖单在跌停日失效、逐日
   重试，连续 2 个交易日跌停后才成交的标的再吃 20 日禁买令。
2. 涨停买不到（7.7.2）——`simulate(limit_up=...)`：候选当日涨停就顺延下一位。
3. 回撤降档（8.5）——`simulate(dd_control=True)`：15% 起降到 3 只、20% 起降到
   1 只并停止新开仓、≥30% 记一次 Kill Switch。

三项都各有一个探针单独跑（`_execution_probe.py` / `_drawdown_probe.py`），
主流程里不打开。默认关闭不是判断它们不重要，而是"基准数字与含摩擦数字必须
分别署名"——把它们混进同一个 14.33% 里，之后就没人说得清那个数是什么口径。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

import config

# 7.7.4 第 4 条：连续 2 日跌停才卖出成功的标的，20 个交易日内禁止再买入。
# 放在这里而不是 config：它是规则里的一个固定数，从不参与扫描，进了 config
# 只会让指纹跟着变、把"加了跌停撮合"误报成"改了参数"。
LIMIT_BAN_DAYS = 20

# 8.5 的五档回撤熔断阈值。同样放在这里而不是 config：它们是 8.5 已经定死的规则
# 数，从不参与扫描；进了 config，"把回撤熔断写进回测"这件事就会被指纹当成
# "改了参数"。8.5.1 自己给出的替代方案（首档提到 20%）是另一套阈值，在
# _drawdown_probe.py 里作为对照跑，不改这里。
DD_TIERS = (0.15, 0.20, 0.25, 0.30)


# ====================================================================== IC
def row_corr(
    a: pd.DataFrame,
    b: pd.DataFrame,
    min_obs: int,
    chunk: int,
    method: str = "spearman",
) -> pd.Series:
    """逐行（逐交易日）横截面相关。

    method="spearman" 时用 rank 后求 Pearson，等价于 Spearman，向量化计算比
    逐行 scipy 快两个数量级；method="pearson" 保留原值。

    两个口径都要，是因为 16.6 把 IC 与 RankIC 当两个指标：IC 会被极端值拉伸，
    RankIC 不会。只有两者都达标，才说明信号不是靠少数票撑起来的。
    """
    out = []
    for start in range(0, len(a), chunk):
        a_chunk = a.iloc[start:start + chunk]
        b_chunk = b.iloc[start:start + chunk]
        mask = a_chunk.notna() & b_chunk.notna()
        n = mask.sum(axis=1)

        xa = a_chunk.where(mask)
        xb = b_chunk.where(mask)
        if method == "spearman":
            xa = xa.rank(axis=1)
            xb = xb.rank(axis=1)
        xa = xa.sub(xa.mean(axis=1), axis=0)
        xb = xb.sub(xb.mean(axis=1), axis=0)

        num = (xa * xb).sum(axis=1)
        den = np.sqrt((xa ** 2).sum(axis=1) * (xb ** 2).sum(axis=1))
        out.append((num / den).where(n >= min_obs))

    if not out:
        return pd.Series(dtype="float64", index=a.index)
    return pd.concat(out).reindex(a.index)


def row_rank_corr(a: pd.DataFrame, b: pd.DataFrame, min_obs: int, chunk: int) -> pd.Series:
    """Spearman 版，保留名字给只关心排名相关的调用方。"""
    return row_corr(a, b, min_obs, chunk, method="spearman")


def ic_series(
    score: pd.DataFrame,
    fwd: pd.DataFrame,
    min_obs: int | None = None,
    method: str = "spearman",
) -> pd.Series:
    min_obs = min_obs or config.MIN_CROSS_SECTION
    return row_corr(score, fwd, min_obs, config.CHUNK_ROWS, method=method)


def ic_summary(ic: pd.Series) -> dict:
    """IC 的常用统计量。t 值用于判断均值是否显著异于 0。"""
    ic = ic.dropna()
    if ic.empty:
        return {"mean": np.nan, "std": np.nan, "ir": np.nan, "t": np.nan,
                "pos_ratio": np.nan, "n": 0}
    mean, std = ic.mean(), ic.std(ddof=1)
    n = len(ic)
    return {
        "mean": float(mean),
        "std": float(std),
        "ir": float(mean / std) if std and std > 0 else np.nan,
        "t": float(mean / (std / np.sqrt(n))) if std and std > 0 else np.nan,
        "pos_ratio": float((ic > 0).mean()),
        "n": int(n),
    }


# ====================================================================== 分位数组合
def quantile_portfolios(
    score: pd.DataFrame,
    fwd: pd.DataFrame,
    eligible: pd.DataFrame,
    n_groups: int = config.N_GROUPS,
    holding: int = config.HOLDING_DAYS,
) -> tuple[pd.DataFrame, pd.Series]:
    """按综合分分 n_groups 组，等权持有 holding 日，非重叠再平衡（16.4）。

    返回 (每组每期收益明细, 每组年化收益)。

    非重叠是关键：重叠持有会把同一段收益重复计入，年化结果虚高。
    """
    s = score.where(eligible)
    rows = []
    for i in range(0, len(s) - holding, holding):
        row = s.iloc[i]
        ret = fwd.iloc[i]
        valid = row.notna() & ret.notna()
        if valid.sum() < config.MIN_CROSS_SECTION:
            continue
        pct = row[valid].rank(pct=True)
        r = ret[valid]
        rec = {"date": s.index[i]}
        for g in range(1, n_groups + 1):
            lo, hi = (g - 1) / n_groups, g / n_groups
            pick = (pct > lo) & (pct <= hi)
            rec[f"G{g}"] = float(r[pick].mean()) if pick.any() else np.nan
        rows.append(rec)

    detail = pd.DataFrame(rows).set_index("date") if rows else pd.DataFrame()
    if detail.empty:
        return detail, pd.Series(dtype="float64")

    periods_per_year = config.ANNUAL_TRADING_DAYS / holding
    ann = {}
    for col in detail.columns:
        series = detail[col].dropna()
        if series.empty:
            ann[col] = np.nan
            continue
        growth = float(np.prod(1.0 + series.to_numpy()))
        ann[col] = growth ** (periods_per_year / len(series)) - 1.0
    return detail, pd.Series(ann)


def monotonicity(ann: pd.Series) -> float:
    """组序与年化收益的 Spearman 相关。1.0 = 完美单调。"""
    vals = ann.dropna()
    if len(vals) < 3:
        return np.nan
    x = np.arange(len(vals), dtype="float64")
    rx = pd.Series(x).rank().to_numpy()
    ry = pd.Series(vals.to_numpy()).rank().to_numpy()
    return float(np.corrcoef(rx, ry)[0, 1])


def long_short(ann: pd.Series) -> float:
    top = ann.get(f"G{len(ann)}", np.nan)
    bot = ann.get("G1", np.nan)
    return float(top - bot) if pd.notna(top) and pd.notna(bot) else np.nan


# ====================================================================== 半衰期
def half_life(score: pd.DataFrame, fwd: dict[int, pd.DataFrame]) -> tuple[dict[int, float], float]:
    """因子 IC 随前瞻期衰减，找到 IC 降到首期一半所需的天数（16.6）。"""
    ics = {}
    for h in config.HALF_LIFE_HORIZONS:
        if h not in fwd:
            continue
        stats = ic_summary(ic_series(score, fwd[h]))
        ics[h] = stats["mean"]

    if not ics:
        return {}, np.nan
    base = ics.get(min(ics))
    if not np.isfinite(base) or base <= 0:
        return ics, np.nan

    target = base / 2.0
    hs = sorted(ics)
    for prev, cur in zip(hs, hs[1:]):
        if ics[prev] >= target >= ics[cur] and ics[prev] != ics[cur]:
            frac = (ics[prev] - target) / (ics[prev] - ics[cur])
            return ics, float(prev + frac * (cur - prev))
    return ics, (np.inf if ics[hs[-1]] >= target else float(hs[0]))


# ====================================================================== 因子相关性
def factor_corr(ranks: dict[str, pd.DataFrame], eligible: pd.DataFrame) -> pd.DataFrame:
    """各因子之间的平均横截面相关系数。高于 0.6 说明在计量同一个效应（16.6）。"""
    names = list(ranks)
    mat = pd.DataFrame(np.eye(len(names)), index=names, columns=names)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            pa = ranks[a].where(eligible)
            pb = ranks[b].where(eligible)
            ic = row_rank_corr(pa, pb, config.MIN_CROSS_SECTION, config.CHUNK_ROWS)
            v = float(ic.mean()) if not ic.dropna().empty else np.nan
            mat.loc[a, b] = mat.loc[b, a] = v
    return mat


# ====================================================================== 排名矩阵
def rank_matrix(score: pd.DataFrame, eligible: pd.DataFrame) -> pd.DataFrame:
    """全市场排名（1 = 最好），不可交易处为 NaN。"""
    return score.where(eligible).rank(axis=1, ascending=False, method="first")


# ====================================================================== 策略回测
def simulate(
    rank: pd.DataFrame,
    px: pd.DataFrame,
    n_hold: int = config.N_HOLD,
    buy_rank: int | None = None,
    sell_rank: int | None = None,
    sub_rank: int | None = None,
    rebalance: int = config.REBALANCE_DAYS,
    cost: float = config.COST_ROUND_TRIP,
    time_stop: int = config.TIME_STOP_DAYS,
    exposure: pd.Series | None = None,
    limit_down: pd.DataFrame | None = None,
    limit_up: pd.DataFrame | None = None,
    record_trades: bool = False,
    dd_control: bool = False,
    dd_tiers: tuple[float, ...] | None = None,
    dd_equity: pd.Series | None = None,
) -> dict:
    """等权 N 只 + 缓冲带 + 时间止损的组合模拟（7.6 / 7.7 / 7.8）。

    buy_rank 默认由 缓冲倍数 推出，这样 P2（缓冲区倍数）扫描只改一个数，
    不会出现"改了卖出门槛但忘了改买入门槛"的半途状态。

    成本口径与 7.9 一致：每建仓一次计一次「来回成本」，因为每个仓位最终都会
    卖出一次。成本在买入时一次性扣除，卖出不再扣——否则同一笔来回会被计两次。

    **年化成本按"占总资产的比例"累加，不按金额累加。** 净值涨 8 倍后同样一笔
    0.30% 交易，金额是原来的 8 倍，但费率没变；按金额累加会把年化成本算成 4 倍。
    这个错误会让"高收益组"看起来成本更高，进而误判成本敏感度。

    权重不做日频再平衡（7.6.3），只在补仓时按当时总资产的 1/active 建仓。
    买不满的部分留在现金里，这部分闲置会在报告的仓位利用率一栏体现——不假装
    它能被立即投出去。

    exposure 为择时档位（1.0 / 0.5 / 0.25，见 7.8）：单笔目标金额恒为 total / n_hold，
    降档只减少"持有几只"，省下来的钱留在现金里。所以 50% 档 = 3 只 × 1/6、
    25% 档 = 1 只 × 1/6（实际暴露 16.7%，比标称更低），与 7.8 的档位表逐格对应。
    **不能写成 total / active**：那会把降档变成"把仓位合并到少数几只"——持仓数
    少了，暴露仍是 100%，那是集中而不是防御（见 16.5 的 P6 修订）。

    record_trades 只在主回测里打开：随机对照要跑 1,000 次，每次都留一份逐笔明细
    是几十万个字典，内存换不来任何结论。打开后返回的 trade_log 供 16.8 的
    收益集中度与 16.2 的胜率/盈亏比/持仓天数使用。

    limit_down 为逐日跌停布尔表（data.limit_down_flags）。给了它就按 7.7.4 撮合：
    卖出信号当日若跌停，卖单失效、仓位保留、此后每个交易日重试，实际成交日才
    计现金；连续 2 个交易日跌停后才成交的标的下 20 日禁买令。返回的
    limit_blocked / limit_extra_days / limit_pnl_delta 是 7.7.4 要求的"单独计量"：
    第三个数字正是「实际亏损与信号的偏差」，负数表示跌停之后又跌、顺延确实亏了
    （这是 7.7.4 警告的尾部风险），正数表示跌停后反弹、顺延反而救了钱。

    limit_up 为逐日涨停布尔表（data.limit_up_flags）。给了它就按 7.7.2 处置：
    候选当日涨停则买不进，直接看下一位候选（涨停说明它正在被市场验证，放弃并
    顺延是规格已经定好的做法，不需要额外的追高判断）。`limit_up_skipped` 记跳过
    了多少个买入机会。

    注意 limit_up 只减少"可买的机会"，**不对单次运行的年化给方向**：被跳过的那
    只把钱推给下一位候选，此后每个调仓日的持仓都可能不同。实测里就出现过打开涨
    停限制后年化反而更高（替代候选本身跑得更好）。所以判读它只能看 limit_up_skipped
    这个事件计数，不能把年化差额当成"涨停挡掉的钱"——那是路径分叉，不是因果。

    dd_control 打开 8.5 的回撤降档：每个调仓日先算「相对历史最高净值」的回撤，
    15%～20% 把持仓上限压到 3 只，20% 起压到 1 只并停止新开仓，≥30% 记一次
    Kill Switch。返回 dd_episodes（掉进熔断几次）、dd_entries（各档被「升档进入」
    几次）、dd_rebal（各档占了几个调仓日）、dd_worst（调仓日口径的最深回撤）。

    与 8.5 原文有两处刻意的偏离，必须和数字一起读：

    (1) 恢复是自动的——回撤收窄到 15% 以下，下一个调仓日就恢复满仓。8.5.2 要求
    人工确认，且恢复条件是"信号重新通过健康度检查"而不是"回撤收窄"。自动恢复
    比规格宽松（它会在反弹第一时间重新加仓），所以这里测出来的是 8.5 实盘效果
    的**乐观端**。这不是偷懒，是回测里唯一可机械判定的部分；一旦要让"人工确认"
    也进回测，就得先给 12.8 的健康度检查定阈值，那是一个新参数，不该在这一步顺手加。

    (2) ≥30% 的 Kill Switch 只计数、不终止。8.4 规定 Kill Switch 不得自动清仓，
    所以它的可执行部分是"不再买入"；把净值曲线冻在那一天则既不是一个收益率、
    也不是一个可以和基准比较的结果。于是 ≥25% 与 ≥30% 在回测里动作相同，
    差别只落在 dd_entries 里第 3 档还是第 4 档被记了一次。

    dd_tiers 只在跑对照时用：8.5.1 自己提出过一个替代方案（"若使用者不接受
    15% 的触发频率，正确做法是把首档提高到 20%"），要验它就得换这四个数。
    默认值恒为 8.5 的表，所以基准路径不受影响。

    dd_equity 换掉回撤的判据曲线，默认（None）用本组合自己的净值。**默认这一支
    有个必须知道的后果：它是吸收态。** 降到 1 只并禁止新开仓之后，组合九成以上
    是现金，净值根本没有能力涨回峰值，于是回撤判据永远停在阈值之上、再也解不开
    降档——实测这一支的年化是 0.19%、仓位利用率 2.3%（`_drawdown_probe.py` 的
    B 格）。这不是实现 bug，而是"用被降档后的净值守被降档后的净值"必然的结局，
    也正是 8.5.2 写明"恢复不许程序自动完成"的原因。

    所以要做非吸收的对照，就得给一条**影子账户**净值（通常是同一策略不设熔断
    那一次的净值）：它只依赖 ≤t 的信息，可以当成实盘里"另开一个纸面组合"来读，
    对应 8.5.2 的"策略信号是否重新健康"。这一支才是 8.5 的效果测量，默认那一支
    是"照字面自动化 8.5 会怎样"的证伪。
    """
    buy_rank = buy_rank or config.BUY_RANK
    sell_rank = sell_rank or config.SELL_RANK
    sub_rank = sub_rank or config.SUB_RANK
    tiers = DD_TIERS if dd_tiers is None else tuple(dd_tiers)
    if len(tiers) != len(DD_TIERS):
        raise ValueError(f"dd_tiers 必须是 {len(DD_TIERS)} 档，收到 {tiers}")

    days = px.index
    n_days = len(days)
    px_np = px.to_numpy(dtype="float64")
    rank_np = rank.to_numpy(dtype="float64")
    cols = list(px.columns)
    pos_of = {c: k for k, c in enumerate(cols)}
    exp_np = (exposure.reindex(days).ffill().to_numpy(dtype="float64")
              if exposure is not None else np.ones(n_days, dtype="float64"))
    exp_np = np.where(np.isfinite(exp_np), exp_np, 1.0)
    # 跌停表按 px 的日期与列重排：形状对不齐时 pandas 会静默错位，那种 bug
    # 表现为"撮合结果时好时坏"，最难查。所以先 reindex 再转 numpy。
    ld_np = (limit_down.reindex(index=days, columns=cols).fillna(False).to_numpy(dtype=bool)
             if limit_down is not None else None)
    lu_np = (limit_up.reindex(index=days, columns=cols).fillna(False).to_numpy(dtype=bool)
             if limit_up is not None else None)
    # 影子账户的回撤序列：一次算完，循环里只查表。跑动峰值只往前看，所以整条
    # 序列在任何一个 t 上都只依赖 ≤t 的信息——这正是它可以当判据的前提。
    if dd_equity is None:
        dd_ext_np = None
    else:
        ext = dd_equity.reindex(days).ffill().to_numpy(dtype="float64")
        ext = np.where(np.isfinite(ext), ext, 0.0)
        ext_peak = np.maximum.accumulate(ext)
        dd_ext_np = np.where(ext_peak > 0, 1.0 - ext / ext_peak, 0.0)

    slot_code = [-1] * n_hold
    slot_cap0 = [0.0] * n_hold
    slot_px0 = [0.0] * n_hold
    slot_entry = [0] * n_hold
    # 建仓当时的总资产：单笔盈亏占组合的比重用它的分母，不用当前总资产。
    # 用后来涨大的总资产做分母，会把早期的交易算成"几乎没贡献"。
    slot_eq0 = [0.0] * n_hold
    trade_log: list[dict] = []

    # 7.7.4 的三本账。pend 记的是"已经决定卖、但被跌停挡住"的仓位：
    # [原始原因, 信号日, 连续跌停日数, 信号日市值]。信号日市值单独留一份，
    # 是为了算出「顺延到底多赚了还是多亏了」——那个差值才是 7.7.4 要的
    # "实际亏损与信号的偏差"，光报事件数说明不了它有没有伤到收益。
    pend: dict[int, list] = {}
    ban_until = np.full(len(cols), -1, dtype="int64")
    limit_blocked = 0       # 卖单失效事件数（按信号计，不按天数计）
    limit_extra_days = 0    # 被动多持有的交易日合计
    limit_pnl_delta = 0.0   # 顺延期损益，占建仓时总资产的比例，累加
    limit_bans = 0          # 触发 20 日禁买令的次数（7.7.4 第 4 条）
    limit_up_skipped = 0    # 因当日涨停而放弃的买入机会（7.7.2）
    # 8.5 的五档回撤熔断。两个计数器分工不同：dd_entries 记"升档进入几次"，
    # 8.5.1 那句"约六成年份触发一次"数的是事件不是天数；dd_rebal 记"各档待了
    # 几个调仓日"，回答的是"打断持续多久"。只留一个数，这两件事会混成一团。
    dd_entries = np.zeros(4, dtype="int64")   # [15%, 20%, 25%, 30%] 各升档几次
    dd_rebal = np.zeros(4, dtype="int64")     # 各档在调仓日上出现的次数
    dd_episodes = 0                           # 越过首档的次数（8.5.1 的"被打断几次"）
    dd_worst = 0.0                            # 调仓日口径的最深回撤（小数）
    dd_lvl = 0                                # 上一个调仓日所在档位（0 = 正常）

    cash = 1.0
    trades = 0
    cost_ratio = 0.0
    invested_days = 0.0
    equity = np.zeros(n_days, dtype="float64")

    def slot_value(s: int, t: int) -> float:
        """单个仓位在 t 日的市值。跌停顺延要在成交日重算，不能复用信号日的值。"""
        c = slot_code[s]
        if c < 0:
            return 0.0
        p = px_np[t, c]
        return slot_cap0[s] * (p / slot_px0[s]) if slot_px0[s] > 0 and np.isfinite(p) else slot_cap0[s]

    def mark(i: int) -> tuple[list[float], float]:
        val = [slot_value(s, i) for s in range(n_hold)]
        return val, cash + sum(val)

    def close_slot(s: int, why: str, i: int, value: float | None = None,
                   delay: int = 0) -> None:
        """平掉一个仓位，并把这一笔的盈亏记进 trade_log。

        记的是「相对建仓时总资产」的贡献，不是「相对这笔本金」的收益率——
        16.8 的收益集中度问的是"收益有多少来自少数几笔"，那是组合口径。

        value 只在跌停顺延时显式传入（成交日市值）；delay 是被动多持有的日数，
        写进明细是为了让"这笔为什么晚了 5 天才卖掉"能直接从 trade_log 查。
        """
        nonlocal cash
        c = slot_code[s]
        v = val[s] if value is None else value
        if record_trades:
            base = slot_cap0[s]
            eq0 = slot_eq0[s]
            trade_log.append({
                "code": cols[c] if c >= 0 else "",
                "entry": int(slot_entry[s]),
                "exit": int(i),
                "days": int(i - slot_entry[s]),
                "ret": (v / base - 1.0) if base > 0 else np.nan,
                "contrib": ((v - base) / eq0) if eq0 > 0 else np.nan,
                "why": why,
                "limit_delay": int(delay),
            })
        cash += v
        slot_code[s] = -1

    def try_close(s: int, why: str, i: int) -> None:
        """按 7.7.4 撮合一次卖出：当日跌停则不成交，挂单留到下一个交易日重试。

        挂单的仓位仍然占着 slot，新的标的买不进来——这才是"钱被锁在卖不掉的票里"
        的真实形态。若在这里把仓位放掉、只记一笔账，回测会凭空多出一个可用仓位，
        等于假设跌停当天还能换股，而这正是 7.7.4 明令禁止的那种假设。
        """
        nonlocal limit_blocked
        if ld_np is not None and ld_np[i, slot_code[s]]:
            if s not in pend:
                pend[s] = [why, i, 0, slot_value(s, i)]
                limit_blocked += 1
            pend[s][2] += 1
            return
        close_slot(s, why, i)

    def retry_pending(t: int) -> None:
        """7.7.4：被跌停挡下的卖单每天重试一次，成交日按当日市值结算。

        信号日当天不重试（那天已经确认卖不掉），从下一个交易日起算。成交后立刻
        释放 slot，当天的建仓就能用到这笔现金——否则一笔拖了 3 天的卖单会让现金
        白躺 20 天，把顺延的代价算成两倍。
        """
        nonlocal limit_extra_days, limit_pnl_delta, limit_bans
        for s in list(pend):
            c = slot_code[s]
            if c < 0:
                del pend[s]
                continue
            why, sig, nd, v0 = pend[s]
            if t <= sig:
                continue
            if ld_np is not None and ld_np[t, c]:
                pend[s][2] = nd + 1
                continue
            v1 = slot_value(s, t)
            close_slot(s, why, t, value=v1, delay=t - sig)
            eq0 = slot_eq0[s]
            limit_pnl_delta += (v1 - v0) / eq0 if eq0 > 0 else 0.0
            limit_extra_days += t - sig
            if nd >= 2:
                ban_until[c] = t + LIMIT_BAN_DAYS
                limit_bans += 1
            del pend[s]

    for i in range(0, n_days, rebalance):
        val, total = mark(i)
        retry_pending(i)

        # ---- 离场 1：排名跌出缓冲区；或持有满 20 日且没回到买入区
        for s in range(n_hold):
            c = slot_code[s]
            if c < 0:
                continue
            if s in pend:      # 已经挂着跌停失效的卖单，交给逐日重试，不重复下单
                continue
            r = rank_np[i, c]
            held = i - slot_entry[s]
            if np.isfinite(r) and r > sell_rank:
                try_close(s, "跌出缓冲区", i)
            elif held >= time_stop and (not np.isfinite(r) or r > buy_rank):
                try_close(s, "超时未回买入区", i)

        # ---- 8.5 的五档回撤熔断
        # 判据默认取本组合自己的净值：用 total（今日建仓前的组合市值）而不是
        # equity[i]，因为 equity[i] 要到下面的撮合循环结束才有值，而"今天还买
        # 不买"必须在那之前定下来；峰值取 equity[:i] 的最大值，只看走过的路。
        # 给了 dd_equity 就改成查那条影子序列，理由见文档字符串（吸收态）。
        #
        # 档位必须单调：回撤越深，允许的只数只减不增、对新开仓的限制只会更严。
        # 8.5 的表里 25% 与 30% 两行没写只数，若按"每一行各自设一个数"去实现，
        # 最深那两档会退回满仓——那种错只在回撤最深的几个调仓日显形，最容易漏。
        cap = n_hold        # 今日允许持有的上限（与择时档位取更严的那个）
        block_open = False  # 今日是否完全禁止新开仓
        if dd_control and total > 0:
            if dd_ext_np is not None:
                dd = float(dd_ext_np[i])
            else:
                peak = float(equity[:i].max()) if i > 0 else 0.0
                peak = max(peak, total)
                dd = 1.0 - total / peak
            dd_worst = max(dd_worst, dd)
            lvl = 0
            for k, thr in enumerate(tiers):
                if dd >= thr:
                    lvl = k + 1
                    dd_rebal[k] += 1
            # 升档才算"被打断一次"，在同一档里连续待 40 个调仓日仍只算一次。
            # 直接从 0 跳到第 3 档时只记第 3 档——那正是它跳进去的那一档。
            # dd_episodes 另记"从正常状态掉进熔断"多少次，因为 8.5.1 那句
            # "约六成年份触发一次"数的是这个，不是档位数。
            if dd_lvl == 0 and lvl > 0:
                dd_episodes += 1
            if lvl > dd_lvl:
                dd_entries[lvl - 1] += 1
            dd_lvl = lvl
            if lvl >= 2:                   # ≥20%：降为 1 只并停止新开仓
                block_open = True
                cap = int(n_hold * 0.25)
            elif lvl == 1:                 # 15%～20%：降为 3 只
                cap = int(n_hold * 0.5)
        cap = max(1, cap)

        # ---- 离场 2：择时降档，只留排名最好的 active 只
        # 只数按 7.8 的表**向下取整**（不是 round）：25% 档在 6 只上是
        # 6 × 0.25 = 1.5，取 1 只（暴露 16.7%），而不是 2 只（33%）。
        # 7.8 写明"比标称更低，方向上是安全的"——round 会把它变成更高，
        # 恰好相反。1.0 / 0.5 两档两者同值，所以只有 25% 档会不同。
        #
        # 8.5 的只数上限 cap 与择时档位是两个独立的开关，叠在一起取更严的那个：
        # 择时看市场环境，熔断看自己已经亏了多少，两者同时收紧时不能互相抵消。
        active = n_hold if exposure is None else int(max(1, min(n_hold, int(n_hold * exp_np[i]))))
        if cap < active:
            active = cap
        opened = [s for s in range(n_hold) if slot_code[s] >= 0 and s not in pend]
        if len(opened) > active:
            def key(s: int) -> float:
                r = rank_np[i, slot_code[s]]
                return r if np.isfinite(r) else np.inf
            for s in sorted(opened, key=key)[active:]:
                try_close(s, "择时降档", i)

        # ---- 建仓：先按买入门槛，不足时顺延至替补上限（7.6.2）
        # held_pos 存的是列位置（int），不是代码字符串；两者混用会导致
        # "同一只票被买进两个仓位"，随后 slot_code.index(-1) 直接抛异常。
        held_pos = {c for c in slot_code if c >= 0}
        row = pd.Series(rank_np[i], index=cols)
        # 单笔金额只由 n_hold 决定，不由当前档位决定：降档少买几只、钱留现金。
        # 写成 total / active 会让"半仓"变成"把钱压进少数几只"，暴露仍是 100%。
        target = total / n_hold if n_hold > 0 else 0.0
        for limit in (buy_rank, sub_rank):
            # 8.5：≥20% 的回撤档里停止新开仓，已有仓位仍按上面的离场规则管理。
            # 这一行不能只写在"降档卖出"那一侧——只卖不禁止买，等于降完立刻
            # 原样买回来，熔断就成了一次免费换手。
            if block_open or len(held_pos) >= active:
                break
            cand = row[row <= limit].sort_values()
            for code in cand.index:
                if len(held_pos) >= active:
                    break
                pos = pos_of[code]
                if pos in held_pos:
                    continue
                # 7.7.4 第 4 条：连续 2 日跌停后才成交的标的，20 个交易日内禁止再买入。
                # 这不是惩罚，是防止"跌停当天割掉、第二天又按排名买回来"的假换手。
                if i < ban_until[pos]:
                    continue
                # 7.7.2：候选当日涨停就买不进，看下一位候选。continue 之后
                # cand 里下一条会接着试，所以"顺延"是循环自带的，不需要跳位索引。
                if lu_np is not None and lu_np[i, pos]:
                    limit_up_skipped += 1
                    continue
                p = px_np[i, pos]
                if not np.isfinite(p) or p <= 0 or target <= 0:
                    continue
                # 只投手里真有的钱：卖亏损仓位得到的现金可能不足一个标准仓位，
                # 这时买小一点，而不是"凑不够就不买"——后者会让现金越积越多。
                invest = min(cash, target)
                if invest < target * 0.2:
                    break
                charge = invest * cost
                s = slot_code.index(-1)
                cash -= invest
                cost_ratio += charge / total if total > 0 else 0.0
                slot_code[s] = pos
                slot_cap0[s] = invest - charge
                slot_px0[s] = p
                slot_entry[s] = i
                slot_eq0[s] = total
                held_pos.add(pos)
                trades += 1

        # ---- 填充本段净值（下一次调仓前，持仓不变）
        end = min(i + rebalance, n_days)
        for t in range(i, end):
            # 段内的跌停顺延：每个交易日都重试一次，成交日才计入现金
            retry_pending(t)
            v = cash
            for s in range(n_hold):
                v += slot_value(s, t)
            equity[t] = v
            invested_days += (v - cash) / v if v > 0 else 0.0

    eq = pd.Series(equity, index=days)
    years = n_days / config.ANNUAL_TRADING_DAYS
    final = float(eq.iloc[-1]) if n_days else np.nan
    return {
        "equity": eq,
        "annual": final ** (1.0 / years) - 1.0 if years > 0 and final > 0 else np.nan,
        "total": final - 1.0,
        "trades": trades,
        "annual_trades": trades / years if years > 0 else np.nan,
        "annual_cost": (cost_ratio / years) if years > 0 else np.nan,
        "exposure_mean": float(invested_days / n_days) if n_days else np.nan,
        # 7.7.4 要求的"单独计量"。没给 limit_down 时三项恒为 0，基准逐位不变。
        # limit_pnl_delta 是顺延期损益占建仓时总资产的比例：负数表示"跌停之后又跌"、
        # 顺延确实亏了钱，正是 7.7.4 警告的尾部风险；正数表示跌停后反弹救了钱。
        "limit_blocked": limit_blocked,
        "limit_extra_days": limit_extra_days,
        "limit_pnl_delta": float(limit_pnl_delta),
        "limit_bans": limit_bans,
        "limit_up_skipped": limit_up_skipped,
        # 8.5 的熔断记录。没开 dd_control 时三项恒为 0 / [0,0,0,0]，基准逐位不变。
        # dd_worst 是**调仓日口径**的最深回撤（判据若是影子净值，则是影子净值
        # 的回撤），所以它可能比 risk_stats 的 max_dd 浅：日频最低点不一定落在
        # 调仓日上，而熔断只可能在调仓日动作。两个数字不相等不是 bug。
        "dd_entries": [int(x) for x in dd_entries],
        "dd_rebal": [int(x) for x in dd_rebal],
        "dd_episodes": int(dd_episodes),
        "dd_worst": float(dd_worst),
        # 只有 record_trades=True 时才有内容。期末仍未平掉的仓位不计入——
        # 它们的盈亏还没实现，混进来会让集中度依赖最后一天的收盘价。
        "trade_log": trade_log,
        **risk_stats(eq),
    }


def risk_stats(eq: pd.Series) -> dict:
    """最大回撤与夏普。夏普用日频收益、无风险利率取 0。"""
    if eq.empty:
        return {"max_dd": np.nan, "sharpe": np.nan, "vol": np.nan}
    peak = eq.cummax()
    dd = (eq / peak - 1.0).min()
    ret = (eq / eq.shift(1) - 1.0).dropna()
    vol = ret.std(ddof=1) * np.sqrt(config.ANNUAL_TRADING_DAYS) if len(ret) > 1 else np.nan
    sharpe = (ret.mean() / ret.std(ddof=1) * np.sqrt(config.ANNUAL_TRADING_DAYS)
              if len(ret) > 1 and ret.std(ddof=1) > 0 else np.nan)
    return {"max_dd": float(dd), "sharpe": float(sharpe), "vol": float(vol) if vol == vol else np.nan}


# ====================================================================== 对照组
def equal_weight_benchmark(
    px: pd.DataFrame,
    eligible: pd.DataFrame,
    rebalance: int = config.REBALANCE_DAYS,
) -> dict:
    """全市场等权组合：与策略同频调仓，等权持有全部可交易标的。

    这是 16.4 里最要紧的一组对照。因子策略跑不赢"把整个股票池等权买一遍"，
    就说明因子排序没有任何价值，超额收益全来自小市值暴露。

    区间约定：在 start 日建仓，收益记在 start+1 … end 这 end-start 个交易日上
    （end = start + rebalance）。写成 ret[start+1:end] 会丢掉每个周期的最后一天，
    基准因此被系统性低估——而基准低估会直接放水验收门 4（策略 > 等权），
    这类偏差只会让结论更乐观，必须按正确口径写。
    """
    use = px.where(eligible)
    ret = (use / use.shift(1) - 1.0).to_numpy(dtype="float64")
    n_days = len(px)
    daily = np.zeros(n_days, dtype="float64")

    for start in range(0, n_days, rebalance):
        end = min(start + rebalance, n_days)
        basket = np.flatnonzero(np.isfinite(use.iloc[start].to_numpy(dtype="float64")))
        if basket.size == 0 or end - start <= 0:
            continue
        seg = ret[start + 1:end + 1][:, basket]
        ok = np.isfinite(seg)
        cnt = ok.sum(axis=1)
        total = np.where(ok, seg, 0.0).sum(axis=1)
        daily[start + 1:end + 1] = np.where(cnt > 0, total / np.maximum(cnt, 1), 0.0)

    daily = np.nan_to_num(daily, nan=0.0)
    eq_series = pd.Series(np.cumprod(1.0 + daily), index=px.index)
    years = n_days / config.ANNUAL_TRADING_DAYS
    return {
        "equity": eq_series,
        "annual": float(eq_series.iloc[-1]) ** (1.0 / years) - 1.0 if years > 0 else np.nan,
        **risk_stats(eq_series),
    }


def proxy_benchmark(px: pd.DataFrame, eligible: pd.DataFrame) -> pd.Series:
    """股票池等权指数，用作择时信号的代理基准。

    只有在缺中证1000 数据（index.parquet）时才用它，且报告必须标注"代理基准"。
    拿策略自己的股票池当择时依据有一点循环依赖，但它只决定"要不要降档"，
    不参与选股排序，误差方向可接受。
    """
    use = px.where(eligible)
    ret = (use / use.shift(1) - 1.0).mean(axis=1).fillna(0.0)
    return (1.0 + ret).cumprod()


def timing_exposure(
    bench: pd.Series,
    ma_len: int,
    extreme_drop: float = config.TIMING_EXTREME_DROP,
) -> pd.Series:
    """按 7.8 的档位表生成择时暴露。

    收盘价 >= MA：满仓；跌破 MA：半仓；跌破 MA 且 20 日跌幅超过 12%：四分之一仓。
    信号用 T-1 收盘计算并 shift(1)，T 日才作用于交易，避免用当天收盘价决定当天买卖。
    """
    ma = bench.rolling(ma_len, min_periods=max(5, ma_len // 2)).mean()
    above = bench >= ma
    drop = bench / bench.shift(20) - 1.0
    tier = pd.Series(np.where(above, config.TIMING_TIERS[0], config.TIMING_TIERS[1]), index=bench.index)
    tier = tier.mask((~above) & (drop <= extreme_drop), config.TIMING_TIERS[2])
    return tier.shift(1).bfill().fillna(config.TIMING_TIERS[0])


def shuffle_scores(score: pd.DataFrame, seed: int) -> pd.DataFrame:
    """把每个交易日的因子值在截面上随机打乱，保持分布不变（16.4 因子打乱对照）。"""
    rng = np.random.default_rng(seed)
    arr = score.to_numpy(dtype="float64").copy()
    for i in range(arr.shape[0]):
        row = arr[i]
        ok = np.isfinite(row)
        idx = np.flatnonzero(ok)
        if idx.size > 1:
            row[idx] = row[rng.permutation(idx)]
    return pd.DataFrame(arr, index=score.index, columns=score.columns)


def random_ranks(eligible: pd.DataFrame, seed: int) -> pd.DataFrame:
    """随机入场：每个调仓日对可交易标的随机排序，得到与真实排名同构的排名矩阵。"""
    rng = np.random.default_rng(seed)
    arr = eligible.to_numpy(dtype=bool)
    out = np.full(arr.shape, np.nan)
    for i in range(arr.shape[0]):
        idx = np.flatnonzero(arr[i])
        if idx.size == 0:
            continue
        order = rng.permutation(idx.size) + 1
        out[i, idx] = order
    return pd.DataFrame(out, index=eligible.index, columns=eligible.columns)


# ====================================================================== 成本敏感性
def cost_curve(
    rank: pd.DataFrame,
    px: pd.DataFrame,
    costs: list[float] | None = None,
) -> pd.DataFrame:
    """16.7：单笔成本从 0.15% 扫到 0.60%，输出年化与年化成本占比。"""
    costs = costs or config.COST_GRID
    rows = []
    for c in costs:
        res = simulate(rank, px, cost=c)
        rows.append({"cost": c, "annual": res["annual"], "annual_cost": res["annual_cost"]})
    return pd.DataFrame(rows)


def breakeven_cost(curve: pd.DataFrame, grid_max: float | None = None) -> float:
    """盈亏平衡成本：年化恰好为 0 的单笔来回成本。

    用相邻点插值而不是对全部点做一次线性拟合。拟合会把"某两个点排序反了"
    的噪声摊到整条曲线上，而这条曲线有用的信息只在穿越零点的那一小段。

    若整条网格都盈利，返回 inf —— 意思是"盈亏平衡成本高于扫描上限"，
    报告里要写成 "> 0.60%"，不能写成 0.60%。
    """
    x = curve["cost"].to_numpy(dtype="float64")
    y = curve["annual"].to_numpy(dtype="float64")
    ok = np.isfinite(y)
    x, y = x[ok], y[ok]
    for k in range(len(x) - 1):
        if y[k] == 0:
            return float(x[k])
        if (y[k] > 0) != (y[k + 1] > 0):
            return float(x[k] + (0.0 - y[k]) * (x[k + 1] - x[k]) / (y[k + 1] - y[k]))
    if len(y) and np.all(y > 0):
        return float("inf")
    return float("nan")


# ====================================================================== 分段
def annual_from_close(close: pd.Series, n_days: int | None = None) -> float:
    """一段区间的年化收益：只用首尾收盘价，中间缺行不影响。"""
    s = close.dropna()
    if len(s) < 2:
        return float("nan")
    n = (len(s) - 1) if n_days is None else int(n_days)
    if n <= 0:
        return float("nan")
    total = float(s.iloc[-1] / s.iloc[0] - 1.0)
    return float((1.0 + total) ** (config.ANNUAL_TRADING_DAYS / n) - 1.0)


def segment_results(
    rank: pd.DataFrame,
    px: pd.DataFrame,
    benchmark: pd.Series | None = None,
    eligible: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """按 16.1 的 11 个区间分别跑一遍，不允许只报汇总。

    区间太短的（"熔断" 一个月、"微盘股踩踏" 一个月）不足 30 个交易日，
    年化是噪声，不给数字。但**不跳过这一行**：16.1 要求 11 个区间全报，
    报告里出现 9 行而文档说 11 行，读者只会怀疑数据缺失，
    然后去查一个根本不存在的 bug。少报与错报一样是坏结果。
    """
    rows = []
    if eligible is not None:
        width_series = pd.Series(
            eligible.reindex(index=px.index, columns=px.columns)
            .fillna(False).to_numpy(dtype=bool).sum(axis=1),
            index=px.index, dtype="float64")
    else:
        width_series = None

    def width_of(mask: pd.Series) -> float:
        return float("nan") if width_series is None else float(width_series.loc[mask].mean())

    def note_of(n_days: int) -> str:
        """只写"这段不够长"。"宽度不足"单列成列，不写成句子。

        16.1：某段股票池宽度突然下降（数据缺失）时，该段结果作废。
        没有这一列，报告无法区分"因子在 2015 年失效"和"2015 年数据没抓全"——
        两者处置完全相反：前者是策略问题，后者是数据问题。
        但把同一句解释重复 11 遍会让人跳过整张表，所以这里只留标记，说明写在表下。
        """
        return f"仅 {n_days} 个交易日，不足 30 日，不评估" if n_days < 30 else ""

    for start, end, label in config.SEGMENTS:
        mask = (px.index >= pd.Timestamp(start)) & (px.index <= pd.Timestamp(end))
        n_days = int(mask.sum())
        width = width_of(mask)
        # True/False/NaN：宽度够、宽度不足、无法判定（没传 eligible）
        wide = (np.nan if not np.isfinite(width) else width >= config.MIN_UNIVERSE_FOR_RANKS)
        bench_ann = (np.nan if benchmark is None
                     else annual_from_close(benchmark.reindex(px.index)[mask]))
        if n_days < 30:
            rows.append(
                {
                    "区间": f"{start} ~ {end}",
                    "市场状态": label,
                    "交易日": n_days,
                    "日均可交易": width,
                    "宽度达标": wide,
                    "年化": np.nan,
                    "基准年化": bench_ann,
                    "超额": np.nan,
                    "总收益": np.nan,
                    "最大回撤": np.nan,
                    "笔数": 0,
                    "年化成本": np.nan,
                    "备注": note_of(n_days),
                }
            )
            continue
        sub_rank = rank.loc[mask]
        sub_px = px.loc[mask]
        res = simulate(sub_rank, sub_px)
        rows.append(
            {
                "区间": f"{start} ~ {end}",
                "市场状态": label,
                "交易日": n_days,
                "日均可交易": width,
                "宽度达标": wide,
                "年化": res["annual"],
                "基准年化": bench_ann,
                "超额": res["annual"] - bench_ann,
                "总收益": res["total"],
                "最大回撤": res["max_dd"],
                "笔数": res["trades"],
                "年化成本": res["annual_cost"],
                "备注": note_of(n_days),
            }
        )
    return pd.DataFrame(rows)


def trade_stats(
    log: list[dict],
    total_return: float,
    years: float,
) -> dict:
    """逐笔成交的分布与收益集中度（16.2 收益与风险 / 16.8 收益集中度）。

    单笔贡献 = 该笔盈亏 ÷ **建仓时**的组合总值。用建仓时的总资产做分母，
    是因为同一笔交易在净值涨了 8 倍之后占的分量理应更大；若统一切成"占本金"，
    早年的一笔会与末年的一笔等价，集中度就成了笔数统计，不再是收益统计。

    "剔除最好 5 笔后的总收益"是算术扣减，不是重跑一遍模拟：复利下先扣掉哪一笔
    会改变后面所有仓位的大小，重跑才准确，但重跑一次要 1.2 秒 × 无数组合。
    这个近似会**略微低估**扣减后的收益（那笔钱本可以继续复利），方向保守，
    报告里写明口径即可——把口径写清楚比算得漂亮更重要。
    """
    nan = float("nan")
    empty = {
        "笔数": 0, "胜率": nan, "盈亏比": nan, "平均持仓天数": nan,
        "中位单笔收益": nan, "前5%贡献占比": nan,
        "剔除最好5笔后年化": nan, "最好一笔贡献": nan, "最差一笔贡献": nan,
        "离场原因": {},
    }
    if not log:
        return empty

    contrib = np.array([t["contrib"] for t in log], dtype="float64")
    ret = np.array([t["ret"] for t in log], dtype="float64")
    days = np.array([t["days"] for t in log], dtype="float64")
    ok = np.isfinite(contrib) & np.isfinite(ret)
    contrib, ret, days = contrib[ok], ret[ok], days[ok]
    n = len(contrib)
    if n == 0:
        return empty

    win = ret > 0
    pos = float(contrib[contrib > 0].sum())
    order = np.argsort(-contrib)
    k = max(1, int(np.ceil(0.05 * n)))
    top_share = float(contrib[order[:k]].sum() / pos) if pos > 0 else nan

    best5 = float(contrib[order[:5]].sum())
    adj_total = float(total_return - best5)
    adj_ann = ((1.0 + adj_total) ** (1.0 / years) - 1.0
               if years > 0 and adj_total > -1.0 else nan)

    reasons: dict[str, int] = {}
    for t in log:
        reasons[t["why"]] = reasons.get(t["why"], 0) + 1

    return {
        "笔数": n,
        "胜率": float(win.mean()),
        "盈亏比": (float(ret[win].mean() / abs(ret[~win].mean()))
                   if win.any() and (~win).any() and ret[~win].mean() != 0 else nan),
        "平均持仓天数": float(days.mean()),
        "中位单笔收益": float(np.median(ret)),
        "前5%贡献占比": top_share,
        "剔除最好5笔后年化": adj_ann,
        "最好一笔贡献": float(contrib[order[0]]),
        "最差一笔贡献": float(contrib[order[-1]]),
        "离场原因": reasons,
    }


def excess_stats(eq: pd.Series, bench: pd.Series | None = None) -> dict:
    """16.2 第一类（收益与风险）里除年化以外的必报项。

    相对基准的量只在**两边都有值**的交易日上计算：基准缺一年时若拿 ffill 的
    水平线去比，信息比率会凭空变好（超额波动被压成 0），这正是 2011 年那次
    静默丢年最危险的地方。宁可某个数字显示"—"，也不要一个假的好数字。

    阿尔法与贝塔用日频 OLS：r_策略 = α + β·r_基准 + ε，α 乘 250 年化。
    第零阶段不用因子模型，只做单变量回归——多因子归因需要逐日持仓，那不在
    这条流水线的能力范围内，写在报告的"未计算"里比糊一个数字诚实。
    """
    nan = float("nan")
    out = {
        "累计收益": nan, "卡玛": nan, "月胜率": nan, "正收益月份占比": nan,
        "超额年化": nan, "信息比率": nan, "超额最大回撤": nan,
        "阿尔法": nan, "贝塔": nan,
    }
    if eq is None or len(eq) < 2:
        return out
    s = eq.dropna()
    if len(s) < 2:
        return out
    total = float(s.iloc[-1] / s.iloc[0] - 1.0)
    years = len(s) / config.ANNUAL_TRADING_DAYS
    ann = (1.0 + total) ** (1.0 / years) - 1.0 if years > 0 and total > -1 else nan
    st = risk_stats(s / s.iloc[0])
    out["累计收益"] = total
    out["卡玛"] = float(ann / abs(st["max_dd"])) if np.isfinite(ann) and st["max_dd"] < 0 else nan

    # 月胜率：月频取自月末净值。日频"胜率"没有意义——涨跌各半是常态。
    m = s.resample("ME").last().dropna()
    if len(m) >= 2:
        mr = m.pct_change().dropna()
        out["月胜率"] = float((mr > 0).mean())
        out["正收益月份占比"] = float((mr > 0).mean())

    if bench is None:
        return out
    b = bench.reindex(s.index)
    ok = b.notna()
    if ok.sum() < 30:
        return out
    rs = s[ok].pct_change().dropna()
    rb = b[ok].pct_change().dropna()
    idx = rs.index.intersection(rb.index)
    rs, rb = rs.loc[idx], rb.loc[idx]
    if len(rs) < 30:
        return out
    d = rs - rb
    sd = float(d.std(ddof=1))
    out["超额年化"] = float(d.mean() * config.ANNUAL_TRADING_DAYS)
    out["信息比率"] = (float(d.mean() / sd * np.sqrt(config.ANNUAL_TRADING_DAYS))
                       if sd > 0 else nan)
    ratio = (s[ok] / b[ok]).dropna()
    if len(ratio) > 1:
        out["超额最大回撤"] = float((ratio / ratio.cummax() - 1.0).min())
    var = float(rb.var(ddof=1))
    if var > 0:
        beta = float(rs.cov(rb) / var)
        out["贝塔"] = beta
        out["阿尔法"] = float((rs.mean() - beta * rb.mean()) * config.ANNUAL_TRADING_DAYS)
    return out


def industry_tilt(
    log: list[dict],
    eligible: pd.DataFrame,
    industry: pd.Series,
) -> pd.DataFrame:
    """买入笔数的行业分布 vs 股票池的行业分布（16.8 归因的可得部分）。

    这不是 Brinson：Brinson 要把超额收益拆成配置效应 + 选股效应 + 交互效应，
    需要逐日的行业权重与行业收益，本阶段的模拟器只留净值与笔数。但它能回答
    16.8 里那个更前置的问题——**组合是选出来的，还是某个行业被买走了**。
    若某个行业的买入占比长期高于它在池中的占比，那"选股能力"里就混着行业押注，
    风格反转时会以最难受的方式暴露（2024-01 的微盘股踩踏就是这种结构）。

    笔数口径按「建仓次数」，不是市值权重：一笔拿了 40 天和一笔拿了 5 天各算一次。
    想看权重口径要先有逐日持仓，那是第四阶段的事。
    """
    if not log or eligible is None or industry is None or len(industry) == 0:
        return pd.DataFrame()
    ind = industry.reindex(eligible.columns).fillna("未分类").astype(str)
    total_days = max(len(eligible), 1)
    pool = ind.groupby(ind).groups
    rows = []
    buys = pd.Series([t["code"] for t in log]).value_counts()
    for name, cols in sorted(pool.items(), key=lambda kv: -len(kv[1])):
        cnt = float(eligible[list(cols)].to_numpy(dtype=bool).sum()) / total_days
        b = float(sum(buys.get(c, 0) for c in cols))
        rows.append({"行业": name, "买入笔数": int(b), "池内日均只数": cnt})
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["买入占比"] = df["买入笔数"] / max(df["买入笔数"].sum(), 1)
    df["池内占比"] = df["池内日均只数"] / max(df["池内日均只数"].sum(), 1e-9)
    df["偏离"] = df["买入占比"] - df["池内占比"]
    return df.sort_values("偏离", ascending=False).reset_index(drop=True)


def size_exposure(log: list[dict], mcap: pd.DataFrame, min_cross: int | None = None) -> dict:
    """16.8 的市值暴露：持仓相对当日**全池**的市值 z 分数（σ 单位）。

    这个数字回答的是"这套因子有没有偷偷变成小盘/大盘押注"，而不是"市值因子
    贡献了多少收益"。2024-01 的微盘股踩踏就是这么来的：策略名义上是多因子选股，
    实际上买的全是同一类小票，风格一反转全组一起失效。

    口径（三条都必须随数字一起报，否则会被误读）：
      1. 市值 = **不复权**收盘价 × 总股本。用后复权价乘股本会凭空放大市值——
         复权价是"把分红送股折回去"的连续价格，而股本是当期真实股数，两者不能乘。
      2. z 分数在建仓日算一次，截面是当日全池（不是持仓、也不是全市场）。
      3. 汇总取所有买入笔的均值：正数=系统性买大票，负数=系统性买小票。

    局限：模拟器只留净值与笔数，没有逐日持仓，所以持有期内市值漂移估不出来。
    这一条要写在报告里，不能只说"已计算"。
    """
    if not log or mcap is None or len(mcap) == 0:
        return {}
    need = min_cross or config.MIN_CROSS_SECTION
    lcap = np.log(mcap.where(mcap > 0))
    zs: list[float] = []
    ratios: list[float] = []
    for t in log:
        pos = int(t["entry"])
        if pos < 0 or pos >= len(lcap):
            continue
        code = t["code"]
        if code not in lcap.columns:
            continue
        row = lcap.iloc[pos]
        vals = row.dropna()
        if len(vals) < need:
            continue
        sd = float(vals.std(ddof=0))
        if not np.isfinite(sd) or sd <= 0:
            continue
        # 用 .get 而不是 [code]：列存在但当日为 NaN（停牌/未上市）时不能当 0
        x = row.get(code, np.nan)
        if not np.isfinite(x):
            continue
        zs.append((float(x) - float(vals.mean())) / sd)
        raw = mcap.iloc[pos]
        med = float(raw.dropna().median())
        v = raw.get(code, np.nan)
        if med > 0 and np.isfinite(v):
            ratios.append(float(v) / med)
    if not zs:
        return {}
    z = float(np.mean(zs))
    return {
        "暴露(σ)": z,
        "覆盖笔数": len(zs),
        "买入笔数": len(log),
        "中位市值比": float(np.median(ratios)) if ratios else np.nan,
        "超限": bool(abs(z) > config.MAX_SIZE_EXPOSURE),
    }


def yearly_results(
    eq: pd.Series,
    benchmark: pd.Series | None = None,
    log: list[dict] | None = None,
) -> pd.DataFrame:
    """把一条净值曲线切成自然年，逐年报收益与笔数（16.9 第 7 项）。

    与 16.1 的 11 个分段是两套口径，两者都要报：
    分段回答"在什么样的市场里失效"，逐年回答"哪一年赚的"。
    只用分段，读者会以为 2010–2013 是一个点；只用逐年，
    又会看不见"熔断"这种一个月级别的结构。

    逐年收益取该年第一个与最后一个净值之比，跨年缝隙（年末到次年首个交易日）
    不计入任何一年，所以逐年连乘会略小于全样本总收益。宁可少算，不可跨年偷收益。
    笔数按**离场日**归属，与净值收益对齐。
    """
    if eq is None or eq.empty:
        return pd.DataFrame()
    rows = []
    by_year: dict[int, int] = {}
    if log:
        for t in log:
            y = int(eq.index[t["exit"]].year)
            by_year[y] = by_year.get(y, 0) + 1
    bench = benchmark.reindex(eq.index) if benchmark is not None else None
    for y, sub in eq.groupby(eq.index.year):
        s = sub.dropna()
        if len(s) < 2:
            continue
        ret = float(s.iloc[-1] / s.iloc[0] - 1.0)
        b = np.nan
        if bench is not None:
            bs = bench.loc[sub.index].dropna()
            if len(bs) >= 2:
                b = float(bs.iloc[-1] / bs.iloc[0] - 1.0)
        rows.append({
            "年份": int(y),
            "交易日": int(len(s)),
            "策略收益": ret,
            "基准收益": b,
            "超额": ret - b,
            "笔数": by_year.get(int(y), 0),
            "年末净值": float(s.iloc[-1]),
        })
    return pd.DataFrame(rows)
