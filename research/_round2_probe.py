# Copyright https://aquantai.hongsu.top/

"""第 2 轮前的因子定义研究：不达标的因子，是删掉还是换定义？

第 1 轮之后失败的门只剩两条：门 2（逐因子 IC/IC_IR）与门 9（参数稳定性）。门 2 的
实测是 MOM IC_IR 0.285（差 5%）、VOL IC 0.0264、VAL IC 0.0163。16.6 的第一步写的是
"考虑删掉它"，但删之前应该先回答一个更便宜的问题：**换一个定义能不能过**。

本脚本只做一件事：把每个候选定义在 **前段 2010-2017 / 后段 2018-2025 / 全样本** 上的
15 日 IC、IC_IR、RankIC 算出来。方向按 7.4.1 的协议定——方向由**前段**的符号决定，
后段只负责验证，不拿全样本 IC 反推（否则等于看着答案选方向）。

用法：
    python research/_round2_probe.py            # 全部候选
    python research/_round2_probe.py MOM        # 只看某一族

注意：这是研究脚本，不改 config，也不写 out/。看完表再决定第 2 轮动什么。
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


def _summ(ic: pd.Series) -> dict:
    s = evaluate.ic_summary(ic)
    return {"ic": s["mean"], "ir": s["ir"], "t": s["t"]}


def study(name: str, panel: pd.DataFrame, fwd: pd.DataFrame, mask: pd.DataFrame) -> dict:
    """一个定义的三段 IC。方向由前段符号决定，后段只看是否同向。"""
    r = factors.cross_section_rank(panel).where(mask)
    ic = evaluate.ic_series(r, fwd, method="pearson")
    ric = evaluate.ic_series(r, fwd, method="spearman")
    front = ic[ic.index < SPLIT]
    sign = -1.0 if front.mean() < 0 else 1.0
    out = {"定义": name, "方向": "反" if sign < 0 else "正"}
    for tag, sel in (("前", ic.index < SPLIT), ("后", ic.index >= SPLIT), ("全", slice(None))):
        s = _summ(sign * ic[sel])
        sr = _summ(sign * ric[sel])
        out[f"{tag}IC"] = s["ic"]
        out[f"{tag}IR"] = s["ir"]
        out[f"{tag}Rank"] = sr["ic"]
    ok_front = out["前IC"] > TH_IC and out["前IR"] > TH_IR
    ok_back = out["后IC"] > TH_IC and out["后IR"] > TH_IR
    out["两段同向"] = out["前IC"] > 0 and out["后IC"] > 0
    out["过门"] = "是" if (ok_front and ok_back and out["两段同向"]) else \
                  ("仅前段" if ok_front else ("仅后段" if ok_back else "否"))
    return out


def vol_window(close: pd.DataFrame, window: int) -> pd.DataFrame:
    ret = factors.daily_return(close)
    return -ret.rolling(window, min_periods=max(2, int(window * config.VOL_MIN_PERIODS_RATIO))).std()


def liq_window(amount: pd.DataFrame, window: int, cap: bool = True) -> pd.DataFrame:
    amt = amount.rolling(window, min_periods=max(2, window // 2)).mean()
    log_amt = np.log1p(amt)
    if not cap:
        return log_amt
    top = log_amt.quantile(config.LIQ_CAP_QUANTILE, axis=1)
    return log_amt.clip(upper=top, axis=0)


def main(argv: list[str]) -> int:
    only = {a.upper() for a in argv[1:]}

    ds = data.load_dataset()
    prep = factors.prepare(ds)
    close, amount = ds.close, ds.amount
    fwd = factors.forward_return(close, H)

    # 与 build_all 同口径的股票池（去高杠杆、去净资产为负），只差"综合分是否缺失"这一层
    mask = ds.eligible & ~(prep["debt"] > 0.70) & ~(prep["bps"] <= 0.0)
    print(f"样本 {len(ds.dates)} 天 × {len(ds.codes)} 只，日均可算 "
          f"{int(mask.sum(axis=1).mean())} 只；门槛 IC>{TH_IC}、IC_IR>{TH_IR}\n")

    rows: list[dict] = []

    if not only or "MOM" in only:
        for w, sk in [(20, 3), (20, 0), (20, 1), (20, 5), (10, 0), (40, 3), (60, 3), (120, 20)]:
            rows.append(study(f"MOM 窗口{w} 跳过{sk}", factors.factor_mom(close, window=w, skip=sk), fwd, mask))

    if not only or "VOL" in only:
        for w in (20, 60, 120):
            rows.append(study(f"VOL 窗口{w}", vol_window(close, w), fwd, mask))

    if not only or "VAL" in only:
        val, ep = factors.factor_val(prep["eps"], prep["bps"], ds.close_raw)
        px = ds.close_raw.where(ds.close_raw > 0)
        bp = prep["bps"] / px
        rows.append(study("VAL 现状 EP+BP 均值", val, fwd, mask))
        rows.append(study("VAL 仅 EP", ep, fwd, mask))
        rows.append(study("VAL 仅 BP", bp, fwd, mask))

    if not only or "LIQ" in only:
        rows.append(study("LIQ 现状 20 日封顶", factors.factor_liq(amount), fwd, mask))
        rows.append(study("LIQ 60 日封顶", liq_window(amount, 60), fwd, mask))
        rows.append(study("LIQ 20 日不封顶", liq_window(amount, 20, cap=False), fwd, mask))

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 200, "display.max_columns", 40)
    fmt = df.copy()
    for c in [c for c in df.columns if c.endswith(("IC", "IR", "Rank"))]:
        fmt[c] = fmt[c].map(lambda x: f"{x:+.4f}" if c.endswith("IC") or c.endswith("Rank") else f"{x:+.3f}")
    print(fmt.to_string(index=False))
    print("\n读法：方向由前段定（前段 IC 为负就翻），所以前段的 IC 一定为正；"
          "关键是**后段是否同号且同样过门**。只有两段都过门才算可用定义——"
          "只有一段过门，说明这个定义是在某一半样本里拟合出来的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
