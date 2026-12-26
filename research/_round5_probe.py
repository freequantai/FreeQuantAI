# Copyright https://aquantai.hongsu.top/

"""第 5 轮前的因子扩充研究：十二个候选能不能过 20.3.4 的四步阶梯。

预声明写在规格 20.3.4 的「第 5 轮预声明」里：候选定义、先验方向、判定阶梯、
权重分配，全部在跑之前定稿。本脚本只负责把数字算出来；采纳与否按那份声明判，
**不按这里的数字挑**——看到某个候选只在前段漂亮就加它，等于把声明当摆设。

十二个候选分两批：财报侧六项（EPSG/SUE/ROED/BPSG/ASSETG/SHARE）先算，全灭之后
才补行情侧六项（TURN20/MAX20/SKEW60/RANGE20/POS20/AMTG）。补第二批的理由与
"一次列全、此后不增删"的约束写在规格的补充声明里，不是看到结果临时挑。

数据边界：只用缓存里的 prices / fundamentals，不新增取数。

用法：
    python research/_round5_probe.py            # 十二个候选全跑
    python research/_round5_probe.py SUE MAX20  # 只看某几个

结论（跑完之后补）：十二个候选全部没过阶梯，因此 `config.py` 一个字符没改、
指纹仍是 d86e15734d00。最接近的是 AMTG——前段 IC 0.0366、IC_IR = 0.29998072，
比 `> 0.3` 差 0.00002。判定用的是未舍入的值：表里那行 `+0.3000` 只是打印格式，
不是判据；调打印精度不会让一个候选通过。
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


# ---------------------------------------------------------------------- 财务同比
def add_growth_columns(fund: pd.DataFrame) -> pd.DataFrame:
    """在财务长表内算同比，可见日取当期的 ann_date。

    为什么不在宽表上算：宽表已经把季频字段前向填充到每个交易日，两份财报之间
    的 60 天在宽表上看起来像"每天都在增长"，差分出来的东西没有意义。这里按
    code 排序、用 stat_date 间隔 330～400 天做守卫，跨过缺季就置 NaN。
    """
    f = fund.sort_values(["code", "stat_date"]).copy()
    # 总资产：净资产 ÷ (1 − 资产负债率)。debt_ratio 是分数口径（0.967 = 96.7%）
    net_asset = f["bps"] * f["total_share"]
    denom = (1.0 - f["debt_ratio"]).where((f["debt_ratio"] >= 0) & (f["debt_ratio"] < 1.0))
    f["assets"] = net_asset / denom

    g = f.groupby("code", sort=False)
    gap4 = (f["stat_date"] - g["stat_date"].shift(4)).dt.days
    ok4 = gap4.between(330, 400)          # 一年前后；跨过缺季就放弃这一期
    for col in ("eps_ttm", "bps", "roe_ttm", "total_share", "assets"):
        f[f"{col}_p4"] = g[col].shift(4).where(ok4)

    # SUE 的分母：过去 8 个季度 ΔEPS 的标准差（单季变化，缺季置 NaN 后再取 std）
    gap1 = (f["stat_date"] - g["stat_date"].shift(1)).dt.days
    d_eps = (f["eps_ttm"] - f["eps_ttm"].shift(1)).where(gap1.between(70, 110))
    f["d_eps"] = d_eps
    f["d_eps_std8"] = (d_eps.groupby(f["code"]).transform(
        lambda s: s.rolling(8, min_periods=6).std()))
    return f


def growth_panels(ds: data.Dataset, f: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """六个候选的原始面板（未排名、未统一方向）。"""
    p = {c: data.asof_column(f, ds.dates, ds.codes, c)
         for c in ("eps_ttm", "eps_ttm_p4", "roe_ttm", "roe_ttm_p4",
                   "bps", "bps_p4", "total_share", "total_share_p4",
                   "assets", "assets_p4", "d_eps_std8")}
    eps, eps4 = p["eps_ttm"], p["eps_ttm_p4"]
    bps, bps4 = p["bps"], p["bps_p4"]
    roe, roe4 = p["roe_ttm"], p["roe_ttm_p4"]
    ts, ts4 = p["total_share"], p["total_share_p4"]
    as_, as4 = p["assets"], p["assets_p4"]

    pos = lambda x: x.where(x > 0)                     # noqa: E731
    out = {
        "EPSG": pos(eps) / pos(eps4) - 1.0,            # 两期都必须为正
        "SUE": (eps - eps4).where(p["d_eps_std8"] > 0) / p["d_eps_std8"].where(lambda s: s > 0),
        "ROED": roe - roe4,
        "BPSG": pos(bps) / pos(bps4) - 1.0,
        "ASSETG": pos(as_) / pos(as4) - 1.0,
        "SHARE": pos(ts) / pos(ts4) - 1.0,
    }
    return out


# ---------------------------------------------------------------------- 评估
def _summ(ic: pd.Series) -> dict:
    s = evaluate.ic_summary(ic)
    return {"ic": s["mean"], "ir": s["ir"]}


def study(name: str, panel: pd.DataFrame, fwd: pd.DataFrame,
          mask: pd.DataFrame, refs: dict[str, pd.DataFrame]) -> dict:
    """一个候选的四步阶梯。方向由前段 IC 符号决定，后段只验证同号且不塌。"""
    r = factors.cross_section_rank(panel).where(mask)
    ic = evaluate.ic_series(r, fwd, method="pearson")
    ric = evaluate.ic_series(r, fwd, method="spearman")
    front = ic[ic.index < SPLIT]
    sign = -1.0 if front.mean() < 0 else 1.0
    out = {"候选": name, "方向": "反" if sign < 0 else "正"}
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


# ---------------------------------------------------------------------- 行情侧候选
def price_panels(ds: data.Dataset) -> dict[str, pd.DataFrame]:
    """六个行情侧候选（定义写在规格 20.3.4 的补充声明里，顺序即声明顺序）。

    全部只用 close/high/low/volume/amount 与 float_share，不加任何新取数。
    """
    if ds.high is None or ds.volume is None:
        print("缓存里没有 high / volume 宽表，行情侧候选跳过")
        return {}
    close, high, low, amount = ds.close, ds.high, ds.low, ds.amount
    ret = factors.daily_return(close)
    fs = data.asof_column(ds.fundamentals, ds.dates, ds.codes, "float_share")

    turn = (ds.volume / fs.where(fs > 0)).rolling(20, min_periods=10).mean()
    max20 = ret.rolling(20, min_periods=10).max()
    skew60 = ret.rolling(60, min_periods=30).skew()
    rng = ((high - low) / close.where(close > 0)).rolling(20, min_periods=10).mean()
    span = (high - low).where(lambda x: x > 0)
    pos = ((close - low) / span).clip(0.0, 1.0).rolling(20, min_periods=10).mean()
    amt20 = amount.rolling(20, min_periods=10).mean()
    amt120 = amount.rolling(120, min_periods=60).mean()
    amtg = np.log1p(amt20) - np.log1p(amt120)
    return {"TURN20": turn, "MAX20": max20, "SKEW60": skew60,
            "RANGE20": rng, "POS20": pos, "AMTG": amtg}


def main(argv: list[str]) -> int:
    only = {a.upper() for a in argv[1:]}

    ds = data.load_dataset()
    prep = factors.prepare(ds)
    close = ds.close
    fwd = factors.forward_return(close, H)
    mask = ds.eligible & ~(prep["debt"] > 0.70) & ~(prep["bps"] <= 0.0)

    f = add_growth_columns(ds.fundamentals)
    panels = growth_panels(ds, f)
    panels.update(price_panels(ds))

    refs = {
        "MOM": factors.cross_section_rank(factors.factor_mom(close)),
        "LIQ": factors.cross_section_rank(factors.factor_liq(ds.amount)),
    }

    print(f"样本 {len(ds.dates)} 天 × {len(ds.codes)} 只，日均可算 "
          f"{int(mask.sum(axis=1).mean())} 只；门槛 前段 IC>{TH_IC}＋IR>{TH_IR}、"
          f"后段 IC≥{TH_BACK}、相关 <{TH_CORR}\n")
    print("先验方向：EPSG/SUE/ROED/BPSG 正，ASSETG/SHARE 负；行情侧六项全负（见规格 20.3.4）\n")

    rows = []
    for name, panel in panels.items():
        if only and name not in only:
            continue
        rows.append(study(name, panel, fwd, mask, refs))

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 220, "display.max_columns", 40)
    fmt = df.copy()
    for c in df.columns:
        if c.endswith(("IC", "Rank")):
            fmt[c] = fmt[c].map(lambda x: f"{x:+.4f}")
        elif c.endswith("IR"):
            # 四位小数：门槛是 0.30，三位小数会让 0.2997 和 0.3001 印成同一个数，
            # 而这一位决定它进不进下一步。
            fmt[c] = fmt[c].map(lambda x: f"{x:+.4f}")
        elif c.startswith("ρ"):
            fmt[c] = fmt[c].map(lambda x: f"{x:+.3f}")
        elif c == "覆盖":
            fmt[c] = fmt[c].map(lambda x: f"{x:.0%}")
    print(fmt.to_string(index=False))
    print("\n读法：方向由前段符号定，所以前段 IC 必为正；决定生死的是后段是否 ≥0.02、"
          "相关是否 <0.6。只有『可进组合级检验』的才值得花一次全流程重跑——"
          "而全流程还要过夏普 +0.1 与单调性不降这两关，那两关在本脚本之外。")
    print("\n注意：财务因子是季频的，同一条财报在 60 个交易日内不变，IC 序列高度自相关，"
          "IC_IR 会被抬高。这不是本脚本的错，但意味着 IR 的绝对量级不能与日频因子直接比。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
