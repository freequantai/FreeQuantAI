# Copyright https://aquantai.hongsu.top/

"""第零阶段一次性脚本：这五个因子扣费后还有没有信息量。

用法：
    python run_phase0.py --synthetic      # 只验证流水线是否跑通，不给结论
    python run_phase0.py                  # 用 research/cache 下的真实缓存
    python run_phase0.py --quick          # 少跑几百次对照，出报告更快

它只回答第十七章第零阶段的九条验收门，不做界面、不做撮合、不进正式目录结构。
所有阈值都从 config.py 取，不在这里写死——否则报告与设计文档会慢慢分叉。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

import config
import data
import evaluate
import factors
import report


# ====================================================================== 小工具
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AQuantAI 2.0 第零阶段因子可行性验证")
    p.add_argument("--synthetic", action="store_true", help="用合成数据验证流水线，不给结论")
    p.add_argument("--quick", action="store_true", help="对照次数降到 1/5，仅用于调试")
    p.add_argument("--trials", type=int, default=None, help="随机入场对照次数")
    p.add_argument("--shuffle-trials", type=int, default=None, help="因子打乱对照次数")
    p.add_argument("--tag", type=str, default=None, help="输出目录后缀")
    p.add_argument("--no-segments", action="store_true", help="跳过分段（仅调试用）")
    p.add_argument("--no-sweep", action="store_true", help="跳过 P1~P6 参数扫描")
    return p.parse_args(argv)


def config_fingerprint() -> str:
    """配置指纹。结果与配置必须绑定，否则报告不可复现（第十五章第 12 项）。"""
    payload = {k: getattr(config, k) for k in dir(config) if k.isupper()}
    blob = json.dumps(payload, default=str, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def pct(x: float, nd: int = 2) -> str:
    if x is None or (isinstance(x, float) and np.isinf(x)):
        return ""
    if x is None or not np.isfinite(x):
        return "—"
    return f"{x * 100:.{nd}f}%"


def breakeven_text(x: float) -> str:
    """盈亏平衡成本要区分"恰好 0.60%"和"高于 0.60%"，两者意义完全不同。"""
    if x is None:
        return "—"
    if isinstance(x, float) and np.isinf(x):
        return "> 0.60%（整条网格仍盈利）"
    if not np.isfinite(x):
        return "—"
    return f"{x * 100:.3f}%"


# ====================================================================== 因子层
def factor_metrics(feats: dict, horizon: int = 15) -> pd.DataFrame:
    """每个因子在 horizon 上的 IC / IC_IR / RankIC / 半衰期（16.6）。"""
    fwd = feats["fwd"][horizon]
    rows = []
    for name, rank in feats["rank"].items():
        panel = rank.where(feats["eligible"])
        ic_pearson = evaluate.ic_series(panel, fwd, method="pearson")
        ic_rank = evaluate.ic_series(panel, fwd, method="spearman")
        s_p = evaluate.ic_summary(ic_pearson)
        s_r = evaluate.ic_summary(ic_rank)
        decay, hl = evaluate.half_life(panel, feats["fwd"])

        ic_ok = s_p["mean"] > config.IC_MIN and s_p["ir"] > config.IC_IR_MIN
        rank_ok = s_r["mean"] > config.RANK_IC_MIN if name == "MOM" else True
        rows.append(
            {
                "因子": name,
                "IC": s_p["mean"],
                "IC_IR": s_p["ir"],
                "IC_t": s_p["t"],
                "IC>0 占比": s_p["pos_ratio"],
                "RankIC": s_r["mean"],
                "半衰期(日)": hl,
                "样本天数": s_p["n"],
                "IC 达标": bool(ic_ok),
                "RankIC 达标": bool(rank_ok),
                "结论": "达标" if (ic_ok and rank_ok) else "不达标",
                "_decay": decay,
            }
        )
    return pd.DataFrame(rows)


def composite_metrics(feats: dict, horizon: int = 15) -> dict:
    score = feats["score"].where(feats["eligible"])
    fwd = feats["fwd"][horizon]
    s = evaluate.ic_summary(evaluate.ic_series(score, fwd, method="spearman"))
    s["pearson"] = evaluate.ic_summary(evaluate.ic_series(score, fwd, method="pearson"))
    return s


# ====================================================================== 基准
BENCH_NAMES = config.BENCHMARK_NAMES


def bench_name(code: str) -> str:
    return BENCH_NAMES.get(str(code).zfill(6), str(code))


def bench_series(ds: data.Dataset, code: str) -> tuple[pd.Series, pd.Series] | None:
    """某只指数的收盘序列与**逐年覆盖率**。缓存里没有这只就返回 None。

    只判"有没有"不够：曾经取到过一份 000852 的 2010–2025 序列，**2011 年整年缺失**
    （长区间请求被静默截断），ffill 之后基准在 2011 年是一条水平线，"策略 vs 基准"
    这个比较于是自动变成假的，而报告上一切正常。所以这里按年查覆盖度。
    """
    idx = data.read_table(config.BENCHMARK_TABLE)
    if idx is None or idx.empty:
        return None
    idx = idx.copy()
    idx["date"] = pd.to_datetime(idx["date"])
    idx["code"] = idx["code"].astype(str).str.zfill(6)
    one = idx[idx["code"] == str(code).zfill(6)]
    if one.empty:
        return None
    close = one.set_index("date")["close"].sort_index()
    covered = close.reindex(ds.dates).notna()
    return close, covered.groupby(ds.dates.year).mean()


def load_benchmark(ds: data.Dataset) -> tuple[pd.Series | None, str]:
    """门 3 的**判定**基准（中证500，全样本可判）。缺失或年度覆盖不足时返回 None。"""
    name = bench_name(config.BENCHMARK_CODE)
    got = bench_series(ds, config.BENCHMARK_CODE)
    if got is None:
        return None, f"index 缓存里找不到{name}（{config.BENCHMARK_CODE}），验收门 3 无法判定"
    close, per_year = got

    bad = per_year[per_year < 0.8]
    if not bad.empty:
        years = "、".join(f"{y}（{r:.0%}）" for y, r in bad.items())
        # 缺年有两种，处置相反：取数被静默截断（重取能修）与源里根本没有（重取无用）。
        # 判据是缓存里该年的**原始行数**，不是覆盖率。2026-11-09 实测 sh.000852 的 2011
        # 年切到季、切到月都只回 1 行（2011-08-31 一根孤零零的 bar），而同一天的
        # 000905 / 000300 各有 244 行——那一年在源里就是空的。判定基准换成 000905
        # 正是为了绕开这个洞，所以走到这个分支意味着 000905 也坏了，不是缺年那么轻。
        raw = close.index.to_series().dt.year.value_counts()
        hole = [str(y) for y in bad.index if int(raw.get(y, 0)) < 5]
        why = (f"其中 {'、'.join(hole)} 在数据源里本身就没有（切到月区间重取仍只有零星几行），"
               f"--fix-index 修不了；只能在有基准的年份上判这条门，或换一个有完整历史的基准"
               f"——后者要写进规格，不能在这一层偷偷换") if hole else \
              "这类缺年是取数时被静默截断，先跑 python research/fetch.py --fix-index"
        return None, f"{name}年度覆盖不足：{years}，验收门 3 无法判定；{why}"
    return (close.reindex(ds.dates).ffill(),
            f"{name}（{config.BENCHMARK_CODE}），年度覆盖最低 {per_year.min():.0%}")


def annualise(series: pd.Series) -> dict:
    years = len(series) / config.ANNUAL_TRADING_DAYS
    if years <= 0 or len(series) == 0:
        return {"annual": np.nan, "max_dd": np.nan, "sharpe": np.nan, "vol": np.nan}
    final = float(series.iloc[-1] / series.iloc[0])
    out = {"annual": final ** (1.0 / years) - 1.0 if final > 0 else np.nan}
    out.update(evaluate.risk_stats(series / series.iloc[0]))
    return out


# ====================================================================== 对照组
def random_control(
    eligible: pd.DataFrame,
    px: pd.DataFrame,
    trials: int,
    seed: int,
) -> np.ndarray:
    """随机入场：每个调仓日打乱可交易标的的排名，其余规则完全不变。"""
    out = np.empty(trials, dtype="float64")
    for k in range(trials):
        rank = evaluate.random_ranks(eligible, seed + k)
        out[k] = evaluate.simulate(rank, px)["annual"]
    return out


def shuffle_control(
    score: pd.DataFrame,
    eligible: pd.DataFrame,
    px: pd.DataFrame,
    trials: int,
    seed: int,
) -> np.ndarray:
    """因子打乱：保持每期得分分布，去掉"谁排前面"的信息。"""
    out = np.empty(trials, dtype="float64")
    for k in range(trials):
        rank = evaluate.rank_matrix(evaluate.shuffle_scores(score, seed + k), eligible)
        out[k] = evaluate.simulate(rank, px)["annual"]
    return out


# ====================================================================== 参数扫描
def sweep_params(
    ds: data.Dataset,
    prep: dict,
    feats: dict,
    base_rank: pd.DataFrame,
    bench: pd.Series,
) -> pd.DataFrame:
    """P1～P6 单参数扫描（16.5）。禁止全网格，此处每次只动一个参数。"""
    rows: list[dict] = []
    buy = config.BUY_RANK

    def add(param: str, value, res: dict) -> None:
        rows.append(
            {
                "参数": param,
                "取值": value,
                "年化": res["annual"],
                "最大回撤": res["max_dd"],
                "夏普": res["sharpe"],
                "笔数": res["trades"],
                "年化成本": res["annual_cost"],
            }
        )

    # P1 动量回看窗口：要重建因子，其余参数取默认
    for w in config.PARAM_GRIDS["P1 动量回看窗口"]:
        f2 = factors.build_all(ds, prep=prep, mom_window=w)
        add("P1 动量回看窗口", w, evaluate.simulate(
            evaluate.rank_matrix(f2["score"], f2["eligible"]), ds.close))

    # P2 缓冲区倍数：卖出线 = 买入线 × 倍数；替补上限同步按 1.5 倍放大，
    # 否则倍数取 2 时会出现"替补上限高于卖出线"的自相矛盾组合。
    for m in config.PARAM_GRIDS["P2 缓冲区倍数"]:
        mult = int(m)
        add("P2 缓冲区倍数", m, evaluate.simulate(
            base_rank, ds.close, sell_rank=buy * mult, sub_rank=max(buy + 1, buy * mult // 2)))

    # P3 调仓周期
    for d in config.PARAM_GRIDS["P3 调仓周期"]:
        add("P3 调仓周期", d, evaluate.simulate(base_rank, ds.close, rebalance=int(d)))

    # P4 持仓数量
    for n in config.PARAM_GRIDS["P4 持仓数量"]:
        add("P4 持仓数量", n, evaluate.simulate(base_rank, ds.close, n_hold=int(n)))

    # P5 行业内中性化：要重建排名
    for flag in config.PARAM_GRIDS["P5 行业内中性化"]:
        if flag:
            f2 = factors.build_all(ds, prep=prep, industry_neutral=True)
            add("P5 行业内中性化", "开", evaluate.simulate(
                evaluate.rank_matrix(f2["score"], f2["eligible"]), ds.close))
        else:
            add("P5 行业内中性化", "关", evaluate.simulate(base_rank, ds.close))

    # P6 择时均线长度
    for ma in config.PARAM_GRIDS["P6 择时均线长度"]:
        exp = evaluate.timing_exposure(bench, int(ma))
        res = evaluate.simulate(base_rank, ds.close, exposure=exp)
        add("P6 择时均线长度", ma, res)

    return pd.DataFrame(rows)


def stability(df: pd.DataFrame, limit: float = config.GATE_PARAM_STABILITY) -> pd.DataFrame:
    """相邻取值的年化差异。超过 limit 说明该参数在拟合噪声（16.5 第 4 条）。"""
    rows = []
    for name, g in df.groupby("参数", sort=False):
        g = g.reset_index(drop=True)
        worst, worst_pair = 0.0, ""
        for k in range(len(g) - 1):
            a, b = g.loc[k, "年化"], g.loc[k + 1, "年化"]
            if not (np.isfinite(a) and np.isfinite(b)):
                continue
            base = max(abs(a), abs(b), 0.01)
            rel = abs(a - b) / base
            if rel > worst:
                worst, worst_pair = rel, f"{g.loc[k, '取值']}→{g.loc[k + 1, '取值']}"
        rows.append(
            {
                "参数": name,
                "最大相邻差": worst,
                "发生位置": worst_pair,
                "结论": "稳定" if worst <= limit else "不稳定",
            }
        )
    return pd.DataFrame(rows)


# ====================================================================== 验收门
def benchmark_window(ds: data.Dataset, equity: pd.Series,
                     code: str | None = None) -> dict | None:
    """在"双方都有数据的最长连续年份块"上比一次：同一窗口算两次，不拿全样本策略比局部基准。

    两个用途，方向性不同，必须说清：

    1. **判定**基准缺年时的补充判定（第 2 轮的口径）。被剔除的年份恰好是策略亏得最多的
       两年（2010 -9.7%、2011 -23.1%），所以这个窗口对策略**有利**。在它上面输了是硬
       结论（判定不通过），赢了也只能维持"无法判定"。
    2. **参考**基准并排印（第 4 轮起的用途）。中证1000 缺 2011 整年，但它是策略风格的
       原生基准，不该因为缺一年就从报告里消失。于是把它的共同窗口结果印在门 3 的同一格
       里、标"不参与判定"——判定归中证500，解释力归中证1000。
    """
    code = str(code or config.BENCHMARK_ALT_CODE).zfill(6)
    got = bench_series(ds, code)
    if got is None:
        return None
    close, per_year = got
    good = sorted(int(y) for y in per_year[per_year >= 0.8].index)

    blocks: list[list[int]] = []
    cur: list[int] = []
    for y in good:
        if cur and y != cur[-1] + 1:
            blocks.append(cur)
            cur = []
        cur.append(y)
    if cur:
        blocks.append(cur)
    if not blocks:
        return None
    # 并列取更靠后的块：近年的市场结构更接近当下，也更容易被交易者接受
    block = max(blocks, key=lambda b: (len(b), b[-1]))
    if len(block) < 3:
        return None

    lo = pd.Timestamp(f"{block[0]}-01-01")
    hi = ds.dates[ds.dates.year == block[-1]][-1]
    strat = equity.loc[(equity.index >= lo) & (equity.index <= hi)]
    if len(strat) < config.ANNUAL_TRADING_DAYS:
        return None
    b = close.reindex(strat.index).ffill()
    return {
        "代码": code,
        "窗口": f"{block[0]}-01-01 ~ {block[-1]}-12-31",
        "年数": len(block),
        "剔除年份": [int(y) for y in per_year.index if int(y) not in block],
        "策略年化": annualise(strat)["annual"],
        "基准年化": annualise(b)["annual"],
    }


# 第 9 条门从第 3 轮起只判"参数邻域"：P1～P3 问的是"参数挪一格，结论还在不在"。
# P4～P6 是设计变体对比（4 只 vs 6 只、中性化开 vs 关、均线长度），16.5 已为它们
# 各自定了判据；塞进同一条门，这条门永远不会全绿（第 2 轮 P4 54%、P5 49% 即此）。
# 阈值 30% 没有动，动的是"哪些对比适用这个阈值"。原口径的结果仍在报告里并排给出。
STAB_NEIGHBOUR = config.STAB_NEIGHBOUR_PARAMS
STAB_VARIANT = config.STAB_VARIANT_PARAMS


def judge(
    synthetic: bool,
    quant_ann: pd.Series,
    mono: float,
    ls: float,
    fmetrics: pd.DataFrame,
    sim: dict,
    bench_ann: float | None,
    ew_ann: float,
    shuffle_p95: float,
    breakeven: float,
    stab: pd.DataFrame,
    mean_eligible: float = np.inf,
    bench_window: dict | None = None,
    bench_ref: dict | None = None,
) -> dict:
    """第十七章第零阶段的九条验收门，逐条给 True / False / None。"""
    gates = []

    def add(no: int, gate: str, need: str, got: str, ok: bool | None) -> None:
        # 必须显式转成 bool：门 3/4/8 的比较式两边是 np.float64，结果是 np.bool_，
        # 而下面的汇总结论用的是 `is True` / `is False`（要区分 None 与 False）。
        # np.True_ is True 为 False，于是九条门全绿也会落到"待补数据"那条分支。
        # 第 4 轮首次跑出 9 条门全通过、结论却写"待补数据"，就是这一处。
        gates.append({"编号": no, "验收门": gate, "阈值": need, "实测": got,
                      "结论": None if ok is None else bool(ok)})

    ok_mono = bool(np.isfinite(mono) and mono >= 0.8 and np.isfinite(ls) and ls > config.LONG_SHORT_MIN)
    add(1, "五分位单调 + 多空年化", "单调性≥0.8 且 多空>10%",
        f"单调性 {mono:.2f}，多空 {pct(ls)}", ok_mono)

    bad = fmetrics.loc[~fmetrics["IC 达标"], "因子"].tolist()
    bad_rank = fmetrics.loc[~fmetrics["RankIC 达标"], "因子"].tolist()
    add(2, f"{len(fmetrics)} 因子 IC / IC_IR（动量另加 RankIC）",
        f"IC>{config.IC_MIN}, IC_IR>{config.IC_IR_MIN}, 动量 RankIC>{config.RANK_IC_MIN}",
        "全部达标" if not bad and not bad_rank
        else f"IC 不达标：{', '.join(bad) or '无'}；RankIC 不达标：{', '.join(bad_rank) or '无'}",
        (not bad) and (not bad_rank))

    if bench_ann is None:
        if bench_window is None:
            add(3, f"策略净收益 > {bench_name(config.BENCHMARK_CODE)}", "> 基准年化", "缺基准数据", None)
        else:
            bw = bench_window
            lost = bw["策略年化"] <= bw["基准年化"]
            add(3, f"策略净收益 > {bench_name(config.BENCHMARK_CODE)}", "> 基准年化",
                f"全样本缺基准（源端无数据）；可比窗口 {bw['窗口']}："
                f"策略 {pct(bw['策略年化'])} vs 基准 {pct(bw['基准年化'])}，"
                + ("该窗口剔除了策略亏损的年份（对策略有利）仍然跑输，判定不通过"
                   if lost else "该窗口对策略有利，赢了也不足以判定通过"),
                False if lost else None)
    else:
        bname = bench_name(config.BENCHMARK_CODE)
        got3 = f"策略 {pct(sim['annual'])} vs {bname} {pct(bench_ann)}"
        if bench_ref is not None:
            # 参考基准并排印，且明写不参与判定：中证1000 是策略风格的原生尺子，
            # 缺 2011 不等于它不重要，但"它能不能判"与"它是不是更严"是两件事。
            dropped = "、".join(str(y) for y in bench_ref["剔除年份"])
            got3 += (f"；参考 {bench_name(bench_ref['代码'])} 共同窗口 {bench_ref['窗口']}"
                     + (f"（剔除 {dropped}）" if dropped else "")
                     + f"：策略 {pct(bench_ref['策略年化'])} vs 基准 {pct(bench_ref['基准年化'])}"
                       f"，不参与本条判定")
        add(3, f"策略净收益 > {bname}（全样本）", "> 基准年化", got3, sim["annual"] > bench_ann)

    add(4, "策略净收益 > 全市场等权", "> 等权年化",
        f"策略 {pct(sim['annual'])} vs 等权 {pct(ew_ann)}", sim["annual"] > ew_ann)

    add(5, "策略净收益 > 因子打乱 95% 分位", f"> {pct(shuffle_p95)}",
        pct(sim["annual"]), bool(np.isfinite(shuffle_p95) and sim["annual"] > shuffle_p95))

    add(6, "盈亏平衡成本", f"> {pct(config.GATE_TARGET_BREAKEVEN_COST)}",
        breakeven_text(breakeven),
        bool(breakeven is not None and breakeven > config.GATE_TARGET_BREAKEVEN_COST))

    add(7, "回测期总成交笔数", f"≥ {config.GATE_MIN_TOTAL_TRADES}",
        f"{sim['trades']} 笔", sim["trades"] >= config.GATE_MIN_TOTAL_TRADES)

    ok_turnover = (sim["annual_trades"] <= config.GATE_MAX_ANNUAL_TRADES
                   and sim["annual_cost"] <= config.GATE_MAX_ANNUAL_COST)
    add(8, "年换手与年化成本", f"≤{config.GATE_MAX_ANNUAL_TRADES} 笔、≤{pct(config.GATE_MAX_ANNUAL_COST)}",
        f"{sim['annual_trades']:.1f} 笔、{pct(sim['annual_cost'])}", ok_turnover)

    legacy = None
    if stab.empty:
        add(9, "参数稳定性（仅 P1～P3 邻域）", "相邻取值差异<30%", "未扫描", None)
    else:
        nb = stab[stab["参数"].isin(STAB_NEIGHBOUR)]
        vr = stab[stab["参数"].isin(STAB_VARIANT)]
        if nb.empty:
            add(9, "参数稳定性（仅 P1～P3 邻域）", "相邻取值差异<30%", "参数邻域未扫描", None)
        else:
            wn = nb.loc[nb["最大相邻差"].idxmax()]
            got = f"邻域最差 {wn['参数']} {wn['最大相邻差'] * 100:.0f}%（{wn['发生位置']}）"
            if not vr.empty:
                wv = vr.loc[vr["最大相邻差"].idxmax()]
                got += (f"；设计变体最差 {wv['参数']} {wv['最大相邻差'] * 100:.0f}%"
                        f"（{wv['发生位置']}，不参与本条判定，判据见 16.5）")
            add(9, "参数稳定性（仅 P1～P3 邻域）", "相邻取值差异<30%", got,
                bool(wn["最大相邻差"] < config.GATE_PARAM_STABILITY))
        worst = stab.loc[stab["最大相邻差"].idxmax()]
        legacy = {"参数": worst["参数"], "最大相邻差": float(worst["最大相邻差"]),
                  "发生位置": worst["发生位置"],
                  "结论": bool(worst["最大相邻差"] < config.GATE_PARAM_STABILITY)}

    values = [g["结论"] for g in gates]
    if synthetic:
        verdict = "无结论（合成数据）"
    elif mean_eligible < config.MIN_UNIVERSE_FOR_RANKS:
        verdict = f"不可采信（平均每日可交易 {mean_eligible:.0f} 只，低于 {config.MIN_UNIVERSE_FOR_RANKS}）"
    elif any(v is False for v in values):
        verdict = "不通过"
    elif all(v is True for v in values):
        verdict = "通过"
    else:
        verdict = "待补数据（存在无法判定的门）"
    return {"gates": gates, "verdict": verdict,
            "universe_ok": mean_eligible >= config.MIN_UNIVERSE_FOR_RANKS,
            "门9原口径": legacy}


# ====================================================================== 主流程
def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for stream in (__import__("sys").stdout, __import__("sys").stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老终端不支持
            pass

    config.ensure_dirs()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    tag = args.tag or ("synthetic" if args.synthetic else "real")
    out_dir = config.OUT_DIR / f"phase0_{tag}_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    trials = args.trials or (200 if args.quick else config.RANDOM_TRIALS)
    sh_trials = args.shuffle_trials or (50 if args.quick else config.SHUFFLE_TRIALS)

    # 各步耗时记进报告：全量跑一次要几十分钟，"哪一步贵"必须能答，
    # 否则下次优化只能靠猜。
    timings: dict[str, float] = {}
    t_start = time.time()
    t_prev = t_start

    def mark(name: str) -> None:
        nonlocal t_prev
        now = time.time()
        timings[name] = now - t_prev
        t_prev = now

    print(f"[1/8] 载入数据（{'合成' if args.synthetic else '缓存'}）…")
    ds = data.load_dataset(synthetic=args.synthetic)
    print(f"      {len(ds.dates)} 个交易日 × {len(ds.codes)} 只股票，来源 {ds.source}")
    mark("1 载入数据")

    print("[2/8] 计算因子与综合得分 …")
    prep = factors.prepare(ds)
    feats = factors.build_all(ds, prep=prep)
    rank = evaluate.rank_matrix(feats["score"], feats["eligible"])
    mean_eligible = float(feats["eligible"].sum(axis=1).mean())
    funnel = feats.get("funnel", {})
    print(f"      平均每日可交易 {mean_eligible:.0f} 只")
    if funnel:
        print("      股票池漏斗（日均）：" + " → ".join(
            f"{k} {v:.0f}" for k, v in funnel.items()))
        if funnel.get("缺因子", 0.0) > max(funnel.get("7.2 过滤", 0.0) * 0.2, 50):
            print("      注意：缺因子剔除量偏大，多半是财务数据不全或窗口期不足，"
                  "先查数据再解读因子结论。")
    if mean_eligible < config.MIN_UNIVERSE_FOR_RANKS:
        print(f"      警告：股票池窄于 {config.MIN_UNIVERSE_FOR_RANKS} 只，"
              f"名次阈值（前 {config.BUY_RANK} / 前 {config.SELL_RANK}）会退化为近似全池持有，"
              "本次结果只用于验证流水线，不作验收结论。")
    mark("2 因子")

    print("[3/8] 因子层指标（IC / RankIC / 半衰期 / 相关性）…")
    fmetrics = factor_metrics(feats)
    corr = evaluate.factor_corr(feats["rank"], feats["eligible"])
    comp = composite_metrics(feats)
    mark("3 因子层指标")

    print("[4/8] 分位数组合（5 组、持有 15 日、非重叠）…")
    q_detail, q_ann = evaluate.quantile_portfolios(
        feats["score"].where(feats["eligible"]), feats["fwd"][config.HOLDING_DAYS], feats["eligible"])
    mono = evaluate.monotonicity(q_ann)
    ls = evaluate.long_short(q_ann)
    mark("4 分位数组合")

    print("[5/8] 策略回测与三组对照 …")
    sim = evaluate.simulate(rank, ds.close, record_trades=True)
    ew = evaluate.equal_weight_benchmark(ds.close, feats["eligible"])
    bench_close, bench_note = load_benchmark(ds)
    bench_stats = annualise(bench_close) if bench_close is not None else None
    # 判定基准若不完整，退回"共同窗口"的旧口径；参考基准（中证1000）无论如何都并排印一次——
    # 它缺 2011 整年，判不了，但它才是这套小盘策略真正该被摆在旁边比的那把尺子。
    bwin = None if bench_close is not None else benchmark_window(ds, sim["equity"])
    bref = benchmark_window(ds, sim["equity"], code=config.BENCHMARK_ALT_CODE)

    # 逐笔分布（16.2 收益类）与逐年结果（16.9 第 7 项）。两者都只用主回测，
    # 不对对照组重复计算：新增交易记录会让 1,000 次随机对照变成几万个多余字典。
    years_total = len(ds.dates) / config.ANNUAL_TRADING_DAYS
    tstats = evaluate.trade_stats(sim["trade_log"], sim["total"], years_total)
    yearly = evaluate.yearly_results(sim["equity"], bench_close, sim["trade_log"])
    ind_tilt = evaluate.industry_tilt(sim["trade_log"], feats["eligible"], ds.industry)
    # 市值暴露（16.8）：不复权价 × 总股本。总股本按公告日 as-of 对齐，
    # 不做前向填充；对不上的那部分直接不进截面，笔数里会体现为覆盖不足。
    # total_share 的单位是**股**（官方示例 sh.600000 = 28,103,763,899），不乘 1e4。
    shares = data.asof_column(ds.fundamentals, ds.dates, ds.codes, "total_share")
    mcap = ds.close_raw * shares
    mcap = mcap.where(mcap > 0)
    size_exp = evaluate.size_exposure(sim["trade_log"], mcap)
    xstats = evaluate.excess_stats(sim["equity"], bench_close)
    # 股票池宽度时序（16.9 第 1 项）。按年平均，宽度骤降的年份要能一眼看出。
    width_daily = feats["eligible"].sum(axis=1)
    width_yearly = width_daily.groupby(width_daily.index.year).mean()

    rand = random_control(feats["eligible"], ds.close, trials, config.RANDOM_SEED + 17)
    shuf = shuffle_control(feats["score"], feats["eligible"], ds.close,
                           sh_trials, config.RANDOM_SEED + 91)
    shuf_p95 = float(np.nanpercentile(shuf, 95)) if len(shuf) else np.nan
    rand_p95 = float(np.nanpercentile(rand, 95)) if len(rand) else np.nan
    mark("5 策略回测与对照")

    print("[6/8] 成本敏感性（0.15%～0.60%）…")
    curve = evaluate.cost_curve(rank, ds.close)
    breakeven = evaluate.breakeven_cost(curve)
    mark("6 成本敏感性")

    print("[7/8] 分段结果与参数扫描 …")
    seg = pd.DataFrame() if args.no_segments else evaluate.segment_results(
        rank, ds.close, benchmark=bench_close, eligible=feats["eligible"])
    bench_for_timing = bench_close if bench_close is not None else evaluate.proxy_benchmark(
        ds.close, feats["eligible"])
    sweep = pd.DataFrame() if args.no_sweep else sweep_params(ds, prep, feats, rank, bench_for_timing)
    stab = stability(sweep) if not sweep.empty else pd.DataFrame()
    mark("7 分段与扫描")

    print("[8/8] 财务时点泄漏自检（500 抽样）…")
    leak = data.pit_leak_test(ds, n=500)
    leak_ok = bool(leak.empty or leak["ok"].all())
    mark("8 泄漏自检")

    verdict = judge(
        synthetic=args.synthetic,
        quant_ann=q_ann,
        mono=mono,
        ls=ls,
        fmetrics=fmetrics,
        sim=sim,
        bench_ann=bench_stats["annual"] if bench_stats else None,
        ew_ann=ew["annual"],
        shuffle_p95=shuf_p95,
        breakeven=breakeven,
        stab=stab,
        mean_eligible=mean_eligible,
        bench_window=bwin,
        bench_ref=bref,
    )

    bundle = {
        "meta": {
            "时间": stamp,
            "数据来源": ds.source,
            "快照": ds.snapshot,
            "样本区间": f"{ds.dates[0].date()} ~ {ds.dates[-1].date()}",
            "交易日": len(ds.dates),
            "股票数": len(ds.codes),
            "平均每日可交易": mean_eligible,
            "股票池构成": funnel,
            "股票池够宽": bool(mean_eligible >= config.MIN_UNIVERSE_FOR_RANKS),
            "配置指纹": config_fingerprint(),
            "随机对照次数": trials,
            "打乱对照次数": sh_trials,
            "基准说明": bench_note,
            "基准代码": config.BENCHMARK_CODE,
            "参考基准": (f"{bench_name(bref['代码'])} 共同窗口 {bref['窗口']}："
                         f"策略 {pct(bref['策略年化'])} vs 基准 {pct(bref['基准年化'])}"
                         + (f"（剔除 {'、'.join(str(y) for y in bref['剔除年份'])}，"
                            f"源端缺该年，不参与门 3 判定）"
                            if bref["剔除年份"] else "（不参与门 3 判定）")) if bref else "",
            "耗时": timings,
            "合成数据": args.synthetic,
        },
        "fmetrics": fmetrics.drop(columns=["_decay"]),
        "corr": corr,
        "composite": comp,
        "quant_detail": q_detail,
        "quant_ann": q_ann,
        "mono": mono,
        "long_short": ls,
        "sim": sim,
        "tstats": tstats,
        "xstats": xstats,
        "yearly": yearly,
        "ind_tilt": ind_tilt,
        "size_exp": size_exp,
        "width_yearly": width_yearly,
        "ew": ew,
        "bench": bench_stats,
        "bench_window": bwin,
        "bench_ref": bref,
        "random": rand,
        "shuffle": shuf,
        "shuffle_p95": shuf_p95,
        "random_p95": rand_p95,
        "curve": curve,
        "breakeven": breakeven,
        "segments": seg,
        "sweep": sweep,
        "stability": stab,
        "leak": leak,
        "leak_ok": leak_ok,
        "verdict": verdict,
    }

    # ---- 落盘
    def dump(name: str, df: pd.DataFrame) -> None:
        if isinstance(df, pd.DataFrame) and not df.empty:
            df.to_csv(out_dir / f"{name}.csv", index=False, encoding="utf-8-sig")

    def dump_by_date(name: str, df: pd.DataFrame) -> None:
        """按交易日索引落盘。

        空表也要写出表头：股票池太窄时 quantile_portfolios 会返回空表
        （有效截面不足 MIN_CROSS_SECTION），此前这里直接 .assign(date=...) 会抛
        KeyError: 'date'——因为空表的索引没有名字。更糟的是，那个异常发生在
        报告生成之前，于是"因子没验出来"变成"脚本崩了"，两种状态必须能区分。
        """
        cols = ["date"]
        if df is None or df.empty:
            pd.DataFrame(columns=cols).to_csv(
                out_dir / f"{name}.csv", index=False, encoding="utf-8-sig")
            return
        out = df.copy()
        out.index = pd.to_datetime(out.index)
        out.index.name = "date"
        (out.reset_index().assign(date=lambda d: d["date"].dt.date)
         .to_csv(out_dir / f"{name}.csv", index=False, encoding="utf-8-sig"))

    dump("factors", bundle["fmetrics"])
    dump("factor_corr", bundle["corr"].reset_index().rename(columns={"index": "因子"}))
    dump_by_date("quantile", q_detail)
    dump("quantile_annual", q_ann.rename("年化").reset_index().rename(columns={"index": "分组"}))
    dump("segments", seg)
    dump("yearly", yearly)
    dump("industry_tilt", ind_tilt)
    if size_exp:
        dump("size_exposure", pd.DataFrame([size_exp]))
    dump("width_yearly", width_yearly.rename("日均可交易").reset_index().rename(columns={"index": "年份"}))
    if sim["trade_log"]:
        pd.DataFrame(sim["trade_log"]).to_csv(
            out_dir / "trades.csv", index=False, encoding="utf-8-sig")
    dump("cost_curve", curve)
    dump("sweep", sweep)
    dump("stability", stab)
    pd.DataFrame({"随机入场年化": rand}).to_csv(out_dir / "random_trials.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame({"打乱年化": shuf}).to_csv(out_dir / "shuffle_trials.csv", index=False, encoding="utf-8-sig")
    sim["equity"].rename("净值").to_csv(out_dir / "equity.csv", encoding="utf-8-sig")

    text = report.render(bundle, out_dir)
    md_path = out_dir / "summary.md"
    md_path.write_text(text, encoding="utf-8")
    print(f"\n报告：{md_path}")
    print(f"结论：{verdict['verdict']}")
    print("分步耗时：" + "、".join(f"{k} {v:.1f}s" for k, v in timings.items())
          + f"；合计 {time.time() - t_start:.0f}s")
    if args.synthetic:
        print("注意：本次用的是合成数据，结论无实证含义，只验证了代码路径。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
