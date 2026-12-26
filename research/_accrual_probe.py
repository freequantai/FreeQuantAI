# Copyright https://aquantai.hongsu.top/

"""现金流的应计质量研究：`CFOOR` 与 `ACCR` 能不能过 20.3.4 的四步阶梯。

预声明写在规格 20.3.4 的「应计质量预声明（2026-11-10，写在取数之前）」里：
两个候选的定义、先验方向、`ACCR` 只在 `roe_ttm > 0` 时有定义、判定阶梯与
三条阈值（0.03 / 0.3 / 0.02）、以及"两项都过就采纳 CFOOR"的取舍，全部在取数
之前定稿。本脚本只把数字算出来；采纳与否按那份声明判，**不按这里的数字挑**。

与第 5 轮的关系：这**不是**第 6 轮。第 5 轮已经把同一份样本榨干，本脚本用的是
缓存里原本没有的第三张财务表（现金流量表），走的是 20.3.4「每年最多上线 1 个
新因子」的 2026 年度额度。阶梯与阈值一个字没改，就是为了让"换了数据源"这件事
不成为放宽标准的借口。

数据边界：只用缓存里新落盘的 `cashflow` 与已有的 `prices` / `fundamentals`，
不联网、不新增取数。

用法：
    python research/_accrual_probe.py            # 两个候选都跑
    python research/_accrual_probe.py CFOOR      # 只看一个

结论（跑完之后补）：见规格 20.3.4 的「结论」小节——本脚本不自己下结论。
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

import config
import data
import evaluate
import factors

SPLIT = pd.Timestamp("2018-01-01")
H = 15
TH_IC, TH_IR, TH_RANK = config.IC_MIN, config.IC_IR_MIN, config.RANK_IC_MIN
TH_BACK = 0.02          # 预声明第 2 步：后段 IC 不得低于 0.02
TH_CORR = config.MAX_FACTOR_CORR


# ---------------------------------------------------------------------- 长表
def load_cash(ds: data.Dataset) -> pd.DataFrame | None:
    """读现金流表，并把 `roe_ttm` 贴到同一期上（`ACCR` 的闸门要用它）。

    为什么按 (code, stat_date) 贴而不是按 ann_date：两个接口对同一条财报返回的
    是同一个 statDate，而 ann_date 可能因修订公告而不同；用 statDate 对齐才不会
    把"同一期财报的两个版本"配成两行。贴不上（现金流有、财务没有）的行 roe_ttm
    就是 NaN，`ACCR` 会被闸门置 NaN——这是保守方向，不是丢样本。
    """
    cash = data.read_table("cashflow")
    if cash is None or cash.empty:
        print("缓存里没有 cashflow 表。先跑：\n"
              "  python research/fetch.py --build --skip-prices --skip-fin --pool-only\n"
              "  python research/fetch.py --assemble")
        return None
    need = {"code", "ann_date", "stat_date", "cfo_or", "cfo_np"}
    missing = need - set(cash.columns)
    if missing:
        raise SystemExit(f"cashflow 表缺列：{sorted(missing)}（列名见设置 20.3.4）")

    cash = cash.dropna(subset=["ann_date"]).copy()
    cash["code"] = cash["code"].astype(str)
    fund = ds.fundamentals[["code", "stat_date", "roe_ttm"]].copy()
    fund["code"] = fund["code"].astype(str)
    fund = fund.dropna(subset=["stat_date"]).drop_duplicates(["code", "stat_date"], keep="last")
    return cash.merge(fund, on=["code", "stat_date"], how="left")


def panels(ds: data.Dataset, cash: pd.DataFrame) -> tuple[dict[str, pd.DataFrame], dict]:
    """两个候选的面板（未排名、未统一方向）＋ 一份口径统计。"""
    # CFOToNP 在分母趋零时无界，窗口外的值不是信号而是数值事故：先夹住再对齐，
    # 免得一个 ±1e4 的比值把整天的截面秩次抹平。夹的是极端值不是样本（那些行仍在）。
    cnp = cash["cfo_np"].clip(-20.0, 20.0)
    cash = cash.assign(cfo_np=cnp)
    cash["accr"] = 1.0 - cash["cfo_np"]
    # 亏损样本的 CFO/NP 符号翻转，1 − CFO/NP 就不再是"应计占比"（数学口径，不是挑样本）
    cash.loc[~(cash["roe_ttm"] > 0), "accr"] = np.nan

    p = {
        "CFOOR": data.asof_column(cash, ds.dates, ds.codes, "cfo_or"),
        "ACCR": data.asof_column(cash, ds.dates, ds.codes, "accr"),
    }
    stat = {
        "行数": len(cash),
        "股票": cash["code"].nunique(),
        "cfo_or 非空": float(cash["cfo_or"].notna().mean()) if len(cash) else np.nan,
        "cfo_np 非空": float(cash["cfo_np"].notna().mean()) if len(cash) else np.nan,
        "roe_ttm>0": float((cash["roe_ttm"] > 0).mean()) if len(cash) else np.nan,
        "accr 非空": float(cash["accr"].notna().mean()) if len(cash) else np.nan,
        "cfo_or p1": float(cash["cfo_or"].quantile(0.01)) if len(cash) else np.nan,
        "cfo_or p99": float(cash["cfo_or"].quantile(0.99)) if len(cash) else np.nan,
        "accr 中位": float(cash["accr"].median()) if len(cash) else np.nan,
    }
    return p, stat


# ---------------------------------------------------------------------- 评估（与第 5 轮逐字相同）
def _summ(ic: pd.Series) -> dict:
    s = evaluate.ic_summary(ic)
    return {"ic": s["mean"], "ir": s["ir"]}


def study(name: str, prior: str, panel: pd.DataFrame, fwd: pd.DataFrame,
          mask: pd.DataFrame, refs: dict[str, pd.DataFrame]) -> dict:
    """四步阶梯。方向由前段 IC 符号决定，后段只验证同号且不塌。

    这一段与 `_round5_probe.py` 的 `study()` 是同一套判定，故意重复而不是抽公共
    模块：两份脚本各自钉住自己那一轮的口径，任何一次"为了复用而重构"都可能让
    两个候选用上不同的掩码而没人发现。
    """
    r = factors.cross_section_rank(panel).where(mask)
    ic = evaluate.ic_series(r, fwd, method="pearson")
    ric = evaluate.ic_series(r, fwd, method="spearman")
    front = ic[ic.index < SPLIT]
    sign = -1.0 if front.mean() < 0 else 1.0
    out = {"候选": name, "先验": prior, "方向": "反" if sign < 0 else "正"}
    # 阶梯只认"前段符号"，所以一个信号反了的候选照样能过前两步。把先验单独列出，
    # 是为了在结果表里一眼看出"过的是反方向"——那种情况按预声明算先验写错了，
    # 不是候选通过了，不许拿它去改权重。
    if np.isfinite(front.mean()):
        out["先验符"] = "✓" if out["方向"] == prior else "✗"
    for tag, sel in (("前", ic.index < SPLIT), ("后", ic.index >= SPLIT), ("全", slice(None))):
        s, sr = _summ(sign * ic[sel]), _summ(sign * ric[sel])
        out[f"{tag}IC"], out[f"{tag}IR"], out[f"{tag}Rank"] = s["ic"], s["ir"], sr["ic"]

    cover = r.notna().sum(axis=1) / mask.sum(axis=1).replace(0, np.nan)
    out["覆盖"] = float(cover.mean())

    # 与现有两个因子的截面平均相关：每 10 个交易日取一行，秩相关（Spearman）
    rows = r.iloc[::10]
    for ref_name, ref_r in refs.items():
        b = ref_r.where(mask).iloc[::10]
        a = rows.rank(axis=1)
        c = b.rank(axis=1)
        both = a.notna() & c.notna()
        n = both.sum(axis=1)
        num = ((a - a.where(both).mean(axis=1).values[:, None]) *
               (c - c.where(both).mean(axis=1).values[:, None])).where(both).sum(axis=1)
        den = np.sqrt(((a - a.where(both).mean(axis=1).values[:, None]) ** 2).where(both).sum(axis=1)
                      * ((c - c.where(both).mean(axis=1).values[:, None]) ** 2).where(both).sum(axis=1))
        corr = (num / den).where(n > 100)
        out[f"ρ{ref_name}"] = float(corr.mean())

    ok1 = out["前IC"] > TH_IC and out["前IR"] > TH_IR
    ok2 = out["后IC"] >= TH_BACK
    ok3 = all(abs(out[f"ρ{k}"]) < TH_CORR for k in refs)
    out["阶梯"] = ("过前段" if ok1 else "前段不过") + \
                  ("／后段达标" if ok2 else "／后段塌") + \
                  ("／相关达标" if ok3 else "／相关超标")
    out["结论"] = "可进组合级检验" if (ok1 and ok2 and ok3) else "淘汰"
    return out


def main(argv: list[str]) -> int:
    only = {a.upper() for a in argv[1:]}

    ds = data.load_dataset()
    cash = load_cash(ds)
    if cash is None:
        return 1
    prep = factors.prepare(ds)
    close = ds.close
    fwd = factors.forward_return(close, H)
    mask = ds.eligible & ~(prep["debt"] > 0.70) & ~(prep["bps"] <= 0.0)

    panels_, stat = panels(ds, cash)
    refs = {
        "MOM": factors.cross_section_rank(factors.factor_mom(close)),
        "LIQ": factors.cross_section_rank(factors.factor_liq(ds.amount)),
    }

    print(f"样本 {len(ds.dates)} 天 × {len(ds.codes)} 只，日均可算 "
          f"{int(mask.sum(axis=1).mean())} 只；门槛 前段 IC>{TH_IC}＋IR>{TH_IR}、"
          f"后段 IC≥{TH_BACK}、相关 <{TH_CORR}")
    print(f"现金流长表 {stat['行数']:,} 行 / {stat['股票']} 只；"
          f"cfo_or 非空 {stat['cfo_or 非空']:.1%}、cfo_np 非空 {stat['cfo_np 非空']:.1%}、"
          f"roe_ttm>0 {stat['roe_ttm>0']:.1%}、accr 非空 {stat['accr 非空']:.1%}")
    print(f"cfo_or 1%/99% 分位 {stat['cfo_or p1']:+.3f} / {stat['cfo_or p99']:+.3f}；"
          f"accr 中位 {stat['accr 中位']:+.3f}")
    print("先验方向：CFOOR 正、ACCR 负（见规格 20.3.4）；方向列若与先验相反，"
          "说明信号是反的，不算通过\n")

    rows = []
    for name, prior in (("CFOOR", "正"), ("ACCR", "负")):
        if only and name not in only:
            continue
        rows.append(study(name, prior, panels_[name], fwd, mask, refs))

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 240, "display.max_columns", 40)
    fmt = df.copy()
    for c in df.columns:
        if c.endswith(("IC", "Rank")) or c.endswith("IR"):
            # 四位小数：门槛是 0.30，三位小数会让 0.2997 与 0.3001 印成同一个数，
            # 而这一位决定它进不进下一步（第 5 轮 AMTG 就是这么卡住的）。
            fmt[c] = fmt[c].map(lambda x: f"{x:+.4f}")
        elif c.startswith("ρ"):
            fmt[c] = fmt[c].map(lambda x: f"{x:+.3f}")
        elif c == "覆盖":
            fmt[c] = fmt[c].map(lambda x: f"{x:.0%}")
    print(fmt.to_string(index=False))
    print("\n读法：方向由前段符号定，所以前段 IC 必为正；决定生死的是后段是否 ≥0.02、"
          "相关是否 <0.6。『方向』与『先验』相反时，说明先验错了而不是候选过了。")
    print("只有『可进组合级检验』的才值得花一次全流程重跑——而全流程还要过夏普 +0.1 "
          "与单调性不降这两关，那两关在本脚本之外。")
    print("\n注意：现金流是季频的，同一条财报在三个月内不变，IC 序列高度自相关，"
          "IC_IR 会被抬高；绝对量级不能与日频因子直接比。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
