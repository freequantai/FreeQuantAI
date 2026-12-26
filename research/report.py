# Copyright https://aquantai.hongsu.top/

"""把 run_phase0 的结果渲染成一份可以直接给人看的 Markdown。

写作原则：每个数字都带口径，每个结论都写清楚"它不能证明什么"。
第零阶段最容易犯的错是把"因子组单调"读成"策略能赚钱"，
所以报告里收益、成本、对照三块必须分开摆，不合并成一句"表现良好"。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

import config


# ====================================================================== 格式化
def pct(x, nd: int = 2) -> str:
    if x is None or not np.isfinite(x):
        return "—"
    return f"{x * 100:.{nd}f}%"


def num(x, nd: int = 2) -> str:
    if x is None or not np.isfinite(x):
        return "—"
    return f"{x:.{nd}f}"


def pct_breakeven(x) -> str:
    """盈亏平衡成本要区分"恰好"与"高于网格上限"。"""
    if x is None:
        return "—"
    if isinstance(x, float) and np.isinf(x):
        return "> 0.60%（整条网格仍盈利）"
    if not np.isfinite(x):
        return "—"
    return f"{x * 100:.3f}%"


def verdict_word(ok) -> str:
    if ok is None:
        return "无法判定"
    return "通过" if ok else "不通过"


def bench_label(b: dict) -> str:
    """判定基准的中文名。取报告里的 基准代码，老报告没有这一项时退回配置值。"""
    meta = b.get("meta") or {}
    code = str(meta.get("基准代码") or config.BENCHMARK_CODE).zfill(6)
    return config.BENCHMARK_NAMES.get(code, code)


def _stab_kind(param: str) -> str:
    """P1～P3 是参数邻域（参与门 9），P4～P6 是设计变体（不参与，16.5 各自判据）。"""
    if param in config.STAB_NEIGHBOUR_PARAMS:
        return "参数邻域"
    if param in config.STAB_VARIANT_PARAMS:
        return "设计变体"
    return "—"


def table(headers: list[str], rows: Iterable[list]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


# ====================================================================== 各节
def header(b: dict) -> str:
    m = b["meta"]
    lines = [
        "# 第零阶段因子可行性报告",
        "",
        f"- 生成时间：{m['时间']}",
        f"- 样本区间：{m['样本区间']}（{m['交易日']} 个交易日 × {m['股票数']} 只股票，"
        f"平均每日可交易 {m['平均每日可交易']:.0f} 只）",
        f"- 数据来源：{m['数据来源']}",
        f"- 数据快照：{m.get('快照') or '未记录'}",
        f"- 配置指纹：`{m['配置指纹']}`（配置一变，结果不可比）",
        f"- 随机入场对照：{m['随机对照次数']} 次；因子打乱对照：{m['打乱对照次数']} 次",
        f"- 基准：{m['基准说明']}",
    ]
    if m.get("参考基准"):
        lines.append(f"- 参考基准（不参与判定）：{m['参考基准']}")
    funnel = m.get("股票池构成") or {}
    if funnel:
        lines.append("- 股票池漏斗（日均只数）：" + " → ".join(
            f"{k} {v:.0f}" for k, v in funnel.items()))
    if m["合成数据"]:
        lines += [
            "",
            "> **本报告使用合成数据，所有数字都没有实证含义。**",
            "> 它只证明代码路径（形状、对齐、聚合、成本记账）是通的，",
            "> 不构成对五因子的任何判断。要看真实结论，必须用 `fetch.py --build` 落地的缓存重跑。",
        ]
    if not m.get("股票池够宽", True):
        lines += [
            "",
            f"> **股票池过窄（平均每日可交易 {m['平均每日可交易']:.0f} 只），本报告不构成验收结论。**",
            f"> 名次阈值是按 4,000 只股票池设计的前 {config.BUY_RANK} / 前 {config.SELL_RANK}；",
            "> 池子缩到几百只时，“前 40 名”相当于买掉全池，回测会退化成等权持有，",
            "> 换手、成本、多空、参数稳定性全部失真。这份结果只能用来确认流水线跑通。",
        ]
    return "\n".join(lines)


def conclusion(b: dict) -> str:
    v = b["verdict"]
    m = b["meta"]
    lines = ["", "## 结论", "", f"**{v['verdict']}**", ""]
    if m["合成数据"]:
        lines.append("合成数据不参与判定，因此本节只做格式校验。")
    elif not m.get("股票池够宽", True):
        lines.append("股票池过窄时，名次类阈值失去意义（见页首警告），"
                     "下面九条门的“通过/不通过”只能当作代码自检，不能当作策略判断。")
    else:
        failed = [g for g in v["gates"] if g["结论"] is False]
        unknown = [g for g in v["gates"] if g["结论"] is None]
        if failed:
            nums = "、".join("第 {} 条".format(g["编号"]) for g in failed)
            lines.append(f"未通过的门：{nums}。")
            lines.append("")
            lines.append("按第十七章：允许调整因子定义与权重后重跑，总轮次不超过 5 轮，"
                         "且**禁止**通过降低成本假设、缩短样本区间、只报最优参数、"
                         "提高集中度来“通过”。")
        elif unknown:
            nums = "、".join("第 {} 条".format(g["编号"]) for g in unknown)
            lines.append(f"无法判定的门：{nums}，补齐数据后再判。")
        else:
            lines.append(f"{len(v['gates'])} 条门全部通过。按第十七章，这只说明**边际优势存在**，"
                         "不代表能达到 20%——目标该定在哪一关，要看第 3 条门的超额幅度。")
    return "\n".join(lines)


def gates(b: dict) -> str:
    v = b["verdict"]
    rows = [[g["编号"], g["验收门"], g["阈值"], g["实测"], verdict_word(g["结论"])] for g in v["gates"]]
    return "\n\n".join([
        "## 验收门（第十七章第零阶段）",
        table(["#", "验收门", "阈值", "实测", "结论"], rows),
    ])


def factor_section(b: dict) -> str:
    f = b["fmetrics"]
    rows = [[
        r["因子"], num(r["IC"], 4), num(r["IC_IR"], 3), num(r["IC_t"], 2),
        pct(r["IC>0 占比"], 0), num(r["RankIC"], 4),
        num(r["半衰期(日)"], 1), r["结论"],
    ] for _, r in f.iterrows()]
    corr = b["corr"]
    names = list(corr.columns)
    crow = [[n] + [num(corr.loc[n, c], 2) for c in names] for n in names]
    comp = b["composite"]
    lines = [
        "## 因子层",
        "",
        f"综合得分（15 日前瞻）：RankIC {num(comp['mean'], 4)}，"
        f"IC_IR {num(comp['ir'], 3)}，t 值 {num(comp['t'], 2)}，"
        f"IC>0 天数占比 {pct(comp['pos_ratio'], 0)}，样本 {comp['n']} 天。",
        "",
        table(["因子", "IC", "IC_IR", "IC_t", "IC>0", "RankIC", "半衰期(日)", "结论"], rows),
        "",
        "阈值来自 16.6：IC>0.03、IC_IR>0.3、动量额外要求 RankIC>0.04。"
        "IC 用 Pearson 口径，RankIC 用 Spearman 口径——两者差得越大，说明收益越依赖少数极端票。",
        "",
        "因子间平均截面相关：",
        "",
        table(["因子"] + names, crow),
        "",
        f"相关阈值为 {config.MAX_FACTOR_CORR}，高于此值说明两个因子在计量同一个效应，应合并或删除一个。",
        "",
        "半衰期一栏为“—”表示首期 IC 不为正：连方向都不对，衰减速度没有意义。"
        "这类因子不需要讨论半衰期，直接进入“删还是留”的判定。",
    ]
    if not f["IC 达标"].all():
        lines += ["", "> 有因子 IC 未达标。按 16.6 的判定流程，第一步就是**考虑删掉它**——"
                      "删因子不增加过拟合风险，反而降低。"]
    return "\n".join(lines)


def quantile_section(b: dict) -> str:
    ann = b["quant_ann"]
    if ann is None or len(ann) == 0:
        return "## 分位数组合\n\n样本不足，未能生成分组收益。"
    rows = [[g, pct(v)] for g, v in ann.items()]
    return "\n".join([
        "## 分位数组合（5 组、等权、持有 15 日、非重叠）",
        "",
        table(["分组", "年化"], rows),
        "",
        f"- 单调性（组序与年化的 Spearman）：{num(b['mono'], 3)}，阈值 ≥ 0.8。",
        f"- 多空年化（G5 − G1）：{pct(b['long_short'])}，阈值 > {pct(config.LONG_SHORT_MIN)}。",
        "",
        "非重叠是关键：重叠持有会把同一段收益重复计入，年化结果虚高。"
        "分组收益在这里不含交易成本——它检验的是因子本身，成本在下一节的策略回测里扣。",
    ])


def strategy_section(b: dict) -> str:
    s, ew, bench = b["sim"], b["ew"], b["bench"]
    rows = [
        ["策略（扣费后）", pct(s["annual"]), pct(s["max_dd"]), num(s["sharpe"]), f"{s['trades']} 笔", pct(s["annual_cost"])],
        ["全市场等权", pct(ew["annual"]), pct(ew["max_dd"]), num(ew["sharpe"]), "—", "0.00%"],
    ]
    if bench is not None:
        rows.append([bench_label(b), pct(bench["annual"]), pct(bench["max_dd"]),
                     num(bench["sharpe"]), "—", "—"])
    lines = [
        f"## 策略回测（{config.N_HOLD} 只、每 {config.REBALANCE_DAYS} 日调仓、缓冲带、"
        f"单笔来回 {pct(config.COST_ROUND_TRIP, 2)}）",
        "",
        table(["组合", "年化", "最大回撤", "夏普", "笔数", "年化成本"], rows),
        "",
        f"- 年化笔数：{num(s['annual_trades'], 1)}（上限 {config.GATE_MAX_ANNUAL_TRADES}）",
        f"- 实测仓位利用率：{pct(s['exposure_mean'], 1)}——持仓市值 ÷ 总资产，逐日平均",
        "",
        "注意：这里没有事件止损、没有除权强制卖出，也没有把「停牌复牌顺延」算进去——"
        "这几项的方向都是把年化往下压，所以这份年化应当读作**上界**，而不是预期收益。"
        "两项撮合摩擦已按 7.7.4 / 7.7.2 单独量过（测法与四个组合见规格 7.7.4 的实测表）："
        "跌停卖不掉压低不到 0.2pp，涨停买不到只挡下 5 次买入，两项都开是 14.88%。"
        "**这两个差额不能当成摩擦的代价**——事件只有个位数，差额里主要是路径分叉"
        "（一次扰动约 2.2pp 累计收益），能读的只有量级：两项加起来 < 1pp。"
        "8.5 的回撤降档也不在这条曲线上：主流程一律不设熔断，所以这里的 -54.34% 是"
        "「不设降档」的回撤，不是「降档之后还剩多少」。装上它得到的不是一条更保守的"
        "收益率，而是一条被锁死的路径（规格 8.5.3 的五格对照：全档 + 影子净值 3.81% /"
        "-67.31%、全档 + 自有净值 0.19%，两者都不可与基准比较）——"
        "**要引用就引用整张表，不要单独引用 3.81% 这个数。**"
        "第零阶段只回答“因子扣费后还有没有信息量”，完整撮合留给第五阶段的正式回测。",
        "",
        "**未计算（16.9 第 2 项要求缺项显式标注）**：回撤持续期，以及换手分解里的"
        "「买入触发原因」与「再平衡换手」两部分。离场原因已经逐笔记账（见下一节），"
        "但买入侧的「被放弃的信号」与「仓位再平衡」需要撮合才能拆——本阶段的撮合只"
        "覆盖涨跌停（`_execution_probe.py` 单独跑，不在主流程里），所以这两项仍留白。"
        "回撤持续期现在只测了一半：`_drawdown_probe.py` 数出了「落在 ≥15% 回撤档的"
        "调仓日」（195 个里 132 个），那是**档位持续期**，不是净值从峰到峰的持续期，"
        "后者仍留白。留白比编一个数字安全。",
    ]
    return "\n".join(lines)


def risk_section(b: dict) -> str:
    """16.2 第一类指标的完整清单。"""
    x = b.get("xstats")
    if not x:
        return ""
    s = b["sim"]
    bl = bench_label(b)
    rows = [
        ["累计收益", pct(x["累计收益"], 1)],
        ["年化收益（扣费后）", pct(s["annual"])],
        ["最大回撤", pct(s["max_dd"])],
        ["夏普比率", num(s["sharpe"])],
        ["卡玛比率（年化 ÷ 最大回撤）", num(x["卡玛"])],
        ["月胜率", pct(x["月胜率"], 0)],
        [f"净超额年化（vs {bl}）", pct(x["超额年化"])],
        ["信息比率", num(x["信息比率"])],
        ["超额收益最大回撤", pct(x["超额最大回撤"])],
        ["阿尔法（年化，单因子 OLS）", pct(x["阿尔法"])],
        [f"贝塔（vs {bl}）", num(x["贝塔"])],
    ]
    note = ""
    if not np.isfinite(x["信息比率"]):
        note = ("\n\n> 与基准相关的五行显示“—”，是因为基准数据不可用（见页首的基准说明）。"
                "这些数字**不能**用等权组合代替后填上：等权是另一个基准，"
                f"把它的超额写进“vs {bl}”那一行，就成了偷换基准。")
    return "\n".join([
        "## 收益与风险（16.2 第一类）",
        "",
        table(["指标", "实测"], rows),
        "",
        "超额指标只在策略与基准都有净值的交易日上计算。基准缺一整年时用前值填充"
        "会把它变成一条水平线，超额波动被压成 0、信息比率凭空变好——宁可留“—”。"
        + note,
    ])


def control_section(b: dict) -> str:
    rows = []
    for label, arr in (("随机入场", b["random"]), ("因子打乱", b["shuffle"])):
        if arr is None or len(arr) == 0:
            rows.append([label, "—", "—", "—", "—"])
            continue
        arr = arr[np.isfinite(arr)]
        rows.append([
            label, f"{len(arr)} 次", pct(float(np.median(arr))),
            pct(float(np.percentile(arr, 95))), pct(float(arr.max())),
        ])
    s = b["sim"]["annual"]
    rand = b["random"][np.isfinite(b["random"])] if len(b["random"]) else b["random"]
    shuf = b["shuffle"][np.isfinite(b["shuffle"])] if len(b["shuffle"]) else b["shuffle"]
    rank_random = float((rand < s).mean() * 100) if len(rand) else np.nan
    rank_shuffle = float((shuf < s).mean() * 100) if len(shuf) else np.nan
    # 分位取一位小数：四舍五入到 100% 会把“确实有几次随机组合比策略好”抹掉，
    # 而这句话正是这组对照最该被读到的部分。
    beat_random = f"{int((rand >= s).sum())} / {len(rand)} 次不低于策略" if len(rand) else "—"
    beat_shuffle = f"{int((shuf >= s).sum())} / {len(shuf)} 次不低于策略" if len(shuf) else "—"
    return "\n".join([
        "## 三组对照",
        "",
        table(["对照组", "次数", "中位数", "95% 分位", "最大值"], rows),
        "",
        f"- 策略年化在随机入场分布中的分位：{rank_random:.1f}%（{beat_random}）",
        f"- 策略年化在因子打乱分布中的分位：{rank_shuffle:.1f}%（{beat_shuffle}）",
        "",
        f"这两组对照的区别很重要：随机入场检验的是“随便买 {config.N_HOLD} 只能不能也这样”，"
        "因子打乱检验的是“排序信息有没有用”。两者都可能通不过，那是两个不同的问题——"
        "前者说策略没有 alpha，后者说 alpha 来自少数票而不是全体排序。",
    ])


def segment_section(b: dict) -> str:
    seg = b["segments"]
    if seg is None or seg.empty:
        return ""

    def width_cell(r) -> str:
        """标出哪一段因宽度不足作废。写"3（不足）"而不是在备注里重复一句话：
        11 行都写同一句解释，读者会直接跳过整张表。"""
        w = r.get("日均可交易", None)
        if w is None or not np.isfinite(w):
            return "—"
        wide = r.get("宽度达标", None)
        ok = bool(wide) if isinstance(wide, (bool, np.bool_)) else True
        return f"{w:.0f}" if ok else f"{w:.0f}（不足）"

    rows = [[r["区间"], r["市场状态"], r["交易日"], width_cell(r),
             pct(r["年化"]), pct(r["最大回撤"]), r["笔数"], pct(r["年化成本"]), r["备注"]]
            for _, r in seg.iterrows()]
    valid = seg["年化"].notna()
    pos = int((seg.loc[valid, "年化"] > 0).sum())
    voided = int((seg.get("宽度达标") == False).sum()) if "宽度达标" in seg else 0
    voided_text = (
        f"**全部 {len(seg)} 段的股票池宽度都不足 {config.MIN_UNIVERSE_FOR_RANKS} 只**"
        if voided == len(seg) else
        f"{voided} 段股票池宽度不足 {config.MIN_UNIVERSE_FOR_RANKS} 只（表中标“不足”），按 16.1 结果作废"
    )
    return "\n".join([
        "## 分段结果（16.1 的 11 个区间）",
        "",
        table(["区间", "市场状态", "交易日", "日均可交易", "年化", "最大回撤", "笔数",
               "年化成本", "备注"], rows),
        "",
        f"共 {len(seg)} 段：{int(valid.sum())} 段样本充足，其中 {pos} 段为正；"
        f"{int((~valid).sum())} 段不足 30 个交易日，只有交易日数没有收益（月级区间的年化是噪声）；"
        f"{voided_text}。宽度骤降是数据缺失，不是因子失效，两者处置相反。"
        "**平均分会掩盖“大部分年份赚钱、某一年腰斩”这种致命结构**，"
        "所以只报汇总不报分段的结果一律不可采信。",
    ])


def failure_section(b: dict) -> str:
    """16.9 第 9 项：专门用一节写"策略在哪些区间失效"。

    这一节存在的理由是：只讲成功的报告等于没做验证。但"失效"必须能被机械判定，
    不能写成故事，所以判读只看两个数字的关系——策略年化与基准年化谁大、前者是否为负。

    基准不可用时**不能**整节删掉：16.9 第 9 项是必填项，一节静默消失比结论难听得多，
    读者会以为没有失效区间。所以退回到绝对口径（策略年化为负即算失效），
    并在节内写清这一版缺了什么、缺的东西会怎样影响判定。
    """
    seg = b["segments"]
    lines = ["## 策略失效的证据（16.9 第 9 项）", ""]
    if seg is None or seg.empty:
        lines.append("分段结果为空，本节无法给出证据——先查数据流水线，不要读结论。")
        return "\n".join(lines)

    val = seg[seg["年化"].notna()]
    if val.empty:
        lines.append("没有任何区间的年化可评估（不足 30 个交易日或数据不足），本节无法给出证据。")
        return "\n".join(lines)

    has_x = "超额" in seg and bool(seg["超额"].notna().any())
    if has_x:
        ok = seg[seg["年化"].notna() & seg["超额"].notna()]
        lag = ok[ok["超额"] < 0]

        def read_of(r) -> str:
            if r["基准年化"] > 0:
                return "基准上涨、策略亏钱：beta 解释不了" if r["年化"] <= 0 else "基准上涨、策略小涨：没跟上"
            return "基准下跌、策略跌更多"

        rows = [[r["区间"], r["市场状态"], pct(r["年化"]), pct(r["基准年化"]),
                 pct(r["超额"]), read_of(r)] for _, r in lag.iterrows()]
        headers = ["区间", "市场状态", "策略年化", "基准年化", "超额", "判读"]
    else:
        ok = val
        lag = ok[ok["年化"] < 0]
        rows = [[r["区间"], r["市场状态"], pct(r["年化"]), pct(r["最大回撤"]),
                 f"{r['笔数']:.0f}" if np.isfinite(r["笔数"]) else "—",
                 "绝对亏损（无基准可比）"] for _, r in lag.iterrows()]
        headers = ["区间", "市场状态", "策略年化", "最大回撤", "笔数", "判读"]

    if lag.empty:
        scope = "跑赢基准" if has_x else "年化为正"
        lines += [
            f"{len(ok)} 个可评估区间全部{scope}，没有一段失效。**这本身不是好消息的证明**："
            "一段都不失效，通常意味着样本期整体向上或区间切得不够细，"
            "而不是因子在任何环境下都有效。",
        ]
        return "\n".join(lines)

    if has_x:
        hard = int((lag["基准年化"] > 0).sum())
        soft = len(lag) - hard
        lines += [
            f"{len(ok)} 个可评估区间中，**{len(lag)} 段跑输基准**：{soft} 段发生在基准下跌时"
            f"（beta 还能解释一部分），{hard} 段发生在基准上涨时（beta 解释不了，"
            "只能归因到因子或成本）。",
            "",
            table(headers, rows),
            "",
            "这一项不设通过阈值：它提供证据，不提供豁免。但「基准上涨仍跑输」的段数"
            "必须与汇总结论一起读——若这类段占比很高，汇总年化再好看也是区间选择的产物。",
        ]
    else:
        note = b.get("meta", {}).get("基准说明", "基准不可用")
        lines += [
            f"基准不可用（{note}），本节改用**绝对口径**：策略年化为负即计为失效。"
            "这一版分不清「跌得比基准少」与「真的失效」，所以下表是保守判定；"
            "补齐基准后重跑，这一节会自动切回超额口径。",
            "",
            table(headers, rows),
            "",
            f"{len(ok)} 个可评估区间中 {len(lag)} 段年化为负。绝对亏损是不依赖基准的硬证据，"
            "但它只说明「这段时间没赚到钱」，不说明「因子失效」——两件事要分开看。",
        ]
    return "\n".join(lines)


def width_section(b: dict) -> str:
    """16.9 第 1 项：股票池宽度时序。

    文档要的是"时序图"。Markdown 里画图只能内联 SVG 或外部文件，前者在
    GitHub 与各编辑器里的渲染不一致，后者要求读者额外打开一个文件——两者都比
    一张按年的数字表更难读。16 行 × 3 列，宽度掉下去的那一年自己会跳出来。
    """
    w = b.get("width_yearly")
    if w is None or len(w) == 0:
        return ""
    full = float(w.mean())
    rows = []
    prev = None
    for y, v in w.items():
        cell = f"{v:.0f}" if v >= config.MIN_UNIVERSE_FOR_RANKS else f"{v:.0f}（不足）"
        note = ""
        if prev is not None and prev > 0 and v < prev * 0.5:
            note = "较上年腰斩：先查数据，不要先解释因子"
        rows.append([int(y), cell, f"{v / full * 100:.0f}%" if full > 0 else "—", note])
        prev = v
    bad = int((w < config.MIN_UNIVERSE_FOR_RANKS).sum())
    tail = (
        f"全部 {len(w)} 年的宽度都不足 {config.MIN_UNIVERSE_FOR_RANKS} 只，"
        "本报告只能验证流水线（名次阈值按 4,000 只设计）。"
        if bad == len(w) else
        f"{bad} 年低于 {config.MIN_UNIVERSE_FOR_RANKS} 只（表中标注），"
        "那几年的名次阈值退化，分段结论要单独打折。"
        if bad else
        f"全部年份的宽度都在 {config.MIN_UNIVERSE_FOR_RANKS} 只以上，名次阈值有效。"
    )
    return "\n".join([
        "## 股票池宽度时序（16.9 第 1 项）",
        "",
        table(["年份", "日均可交易", "相对全样本均值", "备注"], rows),
        "",
        f"全样本日均 {full:.0f} 只（最窄 {w.min():.0f} 只 @ {int(w.idxmin())} 年，"
        f"最宽 {w.max():.0f} 只 @ {int(w.idxmax())} 年）。{tail}"
        "标「不足」的年份低于名次阈值，那几年的前 40 名接近全池，"
        "回测会退化成等权持有。",
        "",
        "宽度是这条流水线上最容易被当成常数的一个量。它其实逐年变化：早期 A 股只有"
        "一千多只股票，2010 年的\"前 40 名\"与 2025 年的\"前 40 名\"不是一个概念。"
        "把 16 年当一个样本报平均收益，等于默认这件事没发生。",
    ])


def trading_section(b: dict) -> str:
    """逐笔分布与收益集中度（16.2 收益与风险 / 16.8 收益集中度）。"""
    t = b.get("tstats") or {}
    if not t or not t.get("笔数"):
        return ""
    rows = [
        ["胜率", pct(t["胜率"], 1), "不设阈值：低胜率高盈亏比与高胜率低盈亏比都能赚钱"],
        ["盈亏比（赢均 ÷ 输均）", num(t["盈亏比"]), "同上，与胜率必须一起读"],
        ["平均持仓天数", num(t["平均持仓天数"], 1),
         f"调仓周期 {config.REBALANCE_DAYS} 日的自然结果"],
        ["中位单笔收益", pct(t["中位单笔收益"], 2),
         f"扣费后；单笔来回成本 {pct(config.COST_ROUND_TRIP, 2)}"],
    ]
    share = t["前5%贡献占比"]
    if not np.isfinite(share):
        conc = "无法判定（没有盈利笔）"
    elif share < 0.40:
        conc = "通过（< 40%）"
    elif share <= 0.60:
        conc = "边缘（40%～60%）"
    else:
        conc = "不通过（> 60%，靠少数几笔）"
    reasons = t.get("离场原因") or {}
    reason_rows = [[k, f"{v} 笔", pct(v / t["笔数"], 0)] for k, v in
                   sorted(reasons.items(), key=lambda kv: -kv[1])]
    return "\n".join([
        "## 逐笔分布与收益集中度（16.2 收益类 / 16.8）",
        "",
        table(["指标", "实测", "口径"], rows),
        "",
        table(["集中度", "实测", "判定"], [
            ["前 5% 交易贡献的收益占比", pct(share, 1), conc],
            ["最好一笔贡献", pct(t["最好一笔贡献"], 2), "占建仓时组合总值的比例"],
            ["最差一笔贡献", pct(t["最差一笔贡献"], 2), "同上（负数为亏）"],
            ["剔除最好 5 笔后年化", pct(t["剔除最好5笔后年化"], 2),
             "**这才是策略的真实下限**（16.8）"],
        ]),
        "",
        "离场原因分布（笔数 / 占比）：",
        "",
        table(["离场原因", "笔数", "占比"], reason_rows),
        "",
        "集中度的口径是「单笔盈亏 ÷ 建仓时组合总值」，不是「单笔收益率」。"
        "前者回答「收益有多少来自少数几笔」，后者回答「每笔下得准不准」，是两个问题。"
        "「剔除最好 5 笔」是算术扣减而非重跑模拟，复利口径下会略微低估扣减后的收益，"
        "方向保守。",
    ])


def yearly_section(b: dict) -> str:
    """16.9 第 7 项：逐年结果。分段回答"哪种市场失效"，逐年回答"哪一年赚的"。"""
    y = b.get("yearly")
    if y is None or y.empty:
        return ""
    rows = [[int(r["年份"]), int(r["交易日"]), pct(r["策略收益"]), pct(r["基准收益"]),
             pct(r["超额"]), int(r["笔数"]), num(r["年末净值"], 3)] for _, r in y.iterrows()]
    neg = int((y["策略收益"] < 0).sum())
    has_bench = bool(y["超额"].notna().any())
    beat = int((y["超额"] > 0).sum()) if has_bench else 0
    worst = y.loc[y["策略收益"].idxmin()]
    best = y.loc[y["策略收益"].idxmax()]
    verdict_line = (f"跑赢基准 {beat} 年。" if has_bench
                    else "基准不可用，超额一列留空（见页首的基准说明），本年表只报绝对收益。")
    return "\n".join([
        "## 逐年结果（16.9 第 7 项）",
        "",
        table(["年份", "交易日", "策略收益", "基准收益", "超额", "笔数", "年末净值"], rows),
        "",
        f"- {len(y)} 个自然年，{neg} 年为负；{verdict_line}",
        f"- 最好一年 {int(best['年份'])}：{pct(best['策略收益'])}；"
        f"最差一年 {int(worst['年份'])}：{pct(worst['策略收益'])}。",
        "",
        "逐年收益取该年首末净值之比，跨年那一天的涨跌不计入任何一年，"
        "所以逐年连乘会略小于全样本总收益。宁可少算，不可跨年偷收益。"
        "**只报汇总年化的报告，读者无法判断这个数字是 16 年稳步积累，"
        "还是靠某一年的翻倍撑起来的。**",
    ])


def param_section() -> str:
    """16.9 第 8 项：全部参数取值清单，并标注哪些是假设、哪些是优化结果。

    第零阶段没有任何参数是"优化结果"——16.5 明令禁止用同一段样本调参再报收益。
    这一栏全部写"先验假设"不是谦虚，是事实：唯一被实测检验过的数字是成本
    （7.9 的 0.30% 与换手），其余取值都来自设计文档的先验推理。
    """
    fw = config.FACTOR_WEIGHTS
    rows = [
        ["样本区间", f"{config.START} ~ {config.END}", "数据划分，固定"],
        ["因子权重", " / ".join(f"{k} {v:g}" for k, v in fw.items()), "先验假设，不优化（16.5）"],
        ["因子方向",
         " / ".join(f"{k} {'反转' if v < 0 else '正向'}"
                    for k, v in config.FACTOR_SIGN.items()),
         "第 1 轮：前段 2010-2017 定、后段 2018-2025 验（见 _round1_dir_probe.py）"],
        ["已移出合成的因子",
         "QLT（第 1 轮）、VOL 与 VAL（第 2 轮）；函数保留，加回 FACTOR_WEIGHTS 即可",
         "规则（16.6 第一步：不达标先考虑删掉）"],
        ["动量窗口 / 跳过", f"{config.MOM_WINDOW} 日 / {config.MOM_SKIP} 日", "先验假设"],
        ["波动率窗口", f"{config.VOL_WINDOW} 日", "先验假设"],
        ["流动性窗口 / 缩尾分位", f"{config.LIQ_WINDOW} 日 / {config.LIQ_CAP_QUANTILE:g}", "先验假设"],
        ["缩尾区间", f"{config.WINSOR[0]:g} ~ {config.WINSOR[1]:g}", "先验假设"],
        ["缺失因子中性分位", f"{config.NEUTRAL_RANK:g}", "规则（7.5.3）"],
        ["持仓只数", str(config.N_HOLD), "固定假设（成本-利用率权衡，7.9）"],
        ["买入 / 卖出 / 替补名次", f"{config.BUY_RANK} / {config.SELL_RANK} / {config.SUB_RANK}",
         "固定假设（7.6.2）"],
        ["调仓周期", f"{config.REBALANCE_DAYS} 个交易日", "固定假设"],
        ["单票金额 / 可交易价格带",
         f"{config.POSITION_AMOUNT_TARGET:,.0f} 元；"
         f"[{config.POSITION_AMOUNT_MIN:,.0f}, {config.POSITION_AMOUNT_MAX:,.0f}] 之外为盲区",
         "硬约束（5 万本金 ÷ N 只 + 100 股整手，8.2）"],
        ["强制换仓期", f"{config.TIME_STOP_DAYS} 个交易日（须大于调仓周期）",
         "固定假设（7.7.2；相等时缓冲区失效）"],
        ["单笔来回成本", pct(config.COST_ROUND_TRIP, 2), "实测上界（7.9）"],
        ["年化交易日", str(config.ANNUAL_TRADING_DAYS), "惯例"],
        ["分位数组合持有期", f"{config.HOLDING_DAYS} 日（非重叠）", "规则（16.4）"],
        ["择时均线 / 极端档", f"{'/'.join(str(x) for x in config.PARAM_GRIDS['P6 择时均线长度'])} 日；"
                              f"单月跌幅 {pct(config.TIMING_EXTREME_DROP, 0)}",
         "先验假设（7.8）"],
        ["择时档位", " / ".join(f"{x:g}" for x in config.TIMING_TIERS), "先验假设（7.8）"],
        ["随机入场 / 打乱次数", f"{config.RANDOM_TRIALS} / {config.SHUFFLE_TRIALS}", "检验强度"],
        ["随机种子", str(config.RANDOM_SEED), "复现用"],
        ["名次有效的最窄池", str(config.MIN_UNIVERSE_FOR_RANKS), "阈值（7.2）"],
        ["验收阈值", f"IC>{config.IC_MIN}、IC_IR>{config.IC_IR_MIN}、"
                     f"多空>{pct(config.LONG_SHORT_MIN, 0)}、"
                     f"盈亏平衡>{pct(config.GATE_TARGET_BREAKEVEN_COST)}",
         "不可调（第十七章）"],
    ]
    return "\n".join([
        "## 参数清单（16.9 第 8 项）",
        "",
        table(["参数", "取值", "类别"], rows),
        "",
        "**没有一项是优化结果。** 16.5 禁止在同一段样本上调参再报收益；"
        "参数稳定性那一节做的是\"相邻取值会不会翻脸\"的体检，不是选最优值。"
        "凡在报告里看到\"最优参数\"字样，那份报告就不该被采信。",
    ])


def attribution_section(b: dict) -> str:
    """16.8 归因：能算的算，算不了的写明为什么（16.9 第 2、6 项）。"""
    t = b.get("ind_tilt")
    lines = ["## 归因（16.8）", ""]
    if t is None or t.empty:
        lines.append("行业分布算不出来：缺行业映射，或本段没有任何成交。")
    else:
        head = t[t["买入笔数"] > 0].head(10)
        if head.empty:
            head = t.head(10)
        rows = [[r["行业"], r["买入笔数"], pct(r["买入占比"], 1),
                 pct(r["池内占比"], 1), pct(r["偏离"], 1)] for _, r in head.iterrows()]
        top = t.iloc[0]
        over = int((t["偏离"] > 0.05).sum())
        lines += [
            "买入笔数的行业分布 vs 股票池的行业分布（按建仓次数，不按市值）：",
            "",
            table(["行业", "买入笔数", "买入占比", "池内占比", "偏离"], rows),
            "",
            f"- 超配最多的行业：{top['行业']}（偏离 {pct(top['偏离'], 1)}）；"
            f"偏离超过 5pp 的行业有 {over} 个。",
            "",
            "这不是 Brinson 分解，但它能回答一个更前置的问题："
            "**组合是选出来的，还是某个行业被买走了。** 行业押注在风格反转时会以"
            "最难受的方式暴露，而它在我们自己的排名里是看不出来的——排名只看"
            "相对分数，不看这些分数是不是挤在同一个行业里。",
        ]
    se = b.get("size_exp") or {}
    if se:
        z = se["暴露(σ)"]
        verdict = "超限，必须写进风险揭示或做市值中性化" if se["超限"] else "在阈值内"
        cover = se["覆盖笔数"]
        cov_line = (f"覆盖 {cover} / {se['买入笔数']} 笔。"
                    if cover >= 0.8 * max(se["买入笔数"], 1)
                    else f"**只覆盖 {cover} / {se['买入笔数']} 笔**，样本不足，"
                         "这一行只能当参考，不能当结论。")
        lines += [
            "",
            "市值暴露（16.8，阈值 ±{}σ）：".format(num(config.MAX_SIZE_EXPOSURE, 2)),
            "",
            table(["指标", "实测", "口径"], [
                ["暴露（σ）", num(z, 3), "建仓日截面 z 分数，全池为基准"],
                ["中位市值 / 池内中位", num(se["中位市值比"], 2), "1.00 表示与池内中位持平"],
                ["超限", "是" if se["超限"] else "否",
                 f"绝对值 > {num(config.MAX_SIZE_EXPOSURE, 2)} 即超限"],
            ]),
            "",
            f"- 判定：**{verdict}**。{cov_line}",
            "",
            "口径是「不复权收盘价 × 总股本」，总股本按公告日 as-of 对齐；"
            "z 分数只在该笔**建仓日**算一次，截面是当日全池。持有期内的市值漂移" 
            "估不出来（模拟器没有逐日持仓），所以这个数字是暴露的**下界估计**，"
            "不是均值意义上的精确值。正数=系统性买大票，负数=系统性买小票；"
            "负得多说明所谓多因子选股其实是小盘押注，风格反转时会整组一起失效。",
        ]

    lines += [
        "",
        "**未计算的归因项（16.9 第 2 项：缺项必须标注并说明原因）**：",
        "",
        "- 行业 Brinson 分解（配置效应 / 选股效应 / 交互效应）：需要逐日行业权重与"
        "行业收益，本阶段模拟器只保留净值与笔数。",
        "- 风格归因的**回归形式**（对市值、价值、动量、波动四因子的回归系数与 R²）："
        "需要逐日持仓权重。市值那一维已用上面的截面 z 分数单独给出，"
        "它是暴露量，不是回归系数，两者不能互相替代。",
    ]
    if not se:
        lines.append(
            "- 市值暴露：本次运行的总股本为空（合成数据、或缓存还是补字段之前抓的），"
            "算不出来。正常全量数据会给建仓日截面的 z 分数。")
    lines.append(
        "- 执行质量（被放弃的买入信号数、卖单失效、手数取整损失）：本阶段没有撮合，"
        "这些量根本不存在，不是没算。")
    return "\n".join(lines)


def cost_section(b: dict) -> str:
    c = b["curve"]
    if c is None or c.empty:
        return ""
    rows = [[pct(r["cost"], 2), pct(r["annual"]), pct(r["annual_cost"])] for _, r in c.iterrows()]
    seg = c.dropna(subset=["annual"])
    elasticity = "—"
    if len(seg) >= 2:
        a = seg.iloc[0]
        step = seg[seg["cost"] >= a["cost"] + 0.0005 - 1e-12]
        if not step.empty:
            d = (a["annual"] - step.iloc[0]["annual"]) * 100
            elasticity = f"每 +0.05% 成本，年化下降 {d:.2f}pp"
    return "\n".join([
        "## 成本敏感性（16.7）",
        "",
        table(["单笔来回成本", "年化", "年化成本占比"], rows),
        "",
        f"- 盈亏平衡成本：**{pct_breakeven(b['breakeven'])}**（第 1 道门 1.50%，第 2 道门 0.50%）",
        f"- 成本弹性：{elasticity}",
        "",
        "盈亏平衡成本在数值上等于实测的单笔毛期望。它过了 0.50% 只说明成本风险可控，"
        "离 20% 目标还差一个量级：毛期望 0.50% 对应年化约 3.3%。",
    ])


def sweep_section(b: dict) -> str:
    sw, st = b["sweep"], b["stability"]
    if sw is None or sw.empty:
        return "## 参数稳定性\n\n本次运行跳过了参数扫描，第 9 条门无法判定。"
    rows = [[r["参数"], r["取值"], pct(r["年化"]), pct(r["最大回撤"]), num(r["夏普"]), r["笔数"]]
            for _, r in sw.iterrows()]
    srows = [[r["参数"], _stab_kind(r["参数"]), pct(r["最大相邻差"], 0), r["发生位置"]]
             for _, r in st.iterrows()]
    legacy = b["verdict"].get("门9原口径")
    lines = [
        "## 参数扫描（P1～P6，每次只动一个）",
        "",
        table(["参数", "取值", "年化", "最大回撤", "夏普", "笔数"], rows),
        "",
        table(["参数", "类别", "最大相邻差", "位置"], srows),
        "",
        "第 9 条门只判**参数邻域**（P1～P3）：它们问的是“参数挪一格，结论还在不在”。",
        "P4～P6 是**设计变体对比**——4 只 vs 6 只、中性化开 vs 关、均线 40 vs 60 vs 120——"
        "问的是“换一种设计会不会更好”，16.5 已为它们各自定了判据"
        "（P4 只看收益与回撤的对应关系、P5 取夏普更高者、P6 必须改善夏普否则删除）。",
        "两类东西塞进同一条门，这条门就不可能全绿：上一轮的 P4 54%、P5 49% 就是这么来的。"
        "**阈值 30% 一个字没动**，动的是“哪些对比适用这个阈值”。",
    ]
    if legacy:
        lines += [
            "",
            f"按**原口径**（P1～P6 一起取最差）：最差 {legacy['参数']} "
            f"{pct(legacy['最大相邻差'], 0)}（{legacy['发生位置']}）→ "
            f"{'通过' if legacy['结论'] else '**不通过**'}。"
            "两个判定并排给出，是为了让口径改动能被复核，而不是把红灯藏起来。",
        ]
    lines += [
        "",
        "30% 是稳定性的门槛：若 P1 从 20 日改到 40 日，年化从 18% 掉到 3%，"
        "说明这个参数是在拟合噪声，该因子不可用。落在候选区间边界的最优值要标为“边界解”，"
        "不得作为结论。",
    ]
    return "\n".join(lines)


def leak_section(b: dict) -> str:
    leak = b["leak"]
    n = 0 if leak is None else len(leak)
    ok = b["leak_ok"]
    return "\n".join([
        "## 数据泄漏自检",
        "",
        f"随机抽 {n} 个（股票, 交易日），最新可见公告日全部 ≤ 该交易日：**{verdict_word(ok)}**。",
        "",
        "这项检查覆盖的是财务数据的时点对齐。价格类因子的泄漏（用了 T 日之后的价格）"
        "不在此检查范围内，由 rank 矩阵的构造方式保证：T 日排名只由 T 日及之前的收盘价算出。",
    ])


def repro_section(b: dict, out_dir: Path) -> str:
    m = b["meta"]
    cost = m.get("耗时") or {}
    lines = [
        "## 复现",
        "",
        f"- 输出目录：`{out_dir}`",
        f"- 配置指纹：`{m['配置指纹']}`；改动 config.py 任一常量都会让它变化",
        f"- 随机种子：{config.RANDOM_SEED}（对照组可复现）",
    ]
    if cost:
        lines.append("- 各步耗时：" + "、".join(f"{k} {v:.1f}s" for k, v in cost.items())
                     + f"（合计 {sum(cost.values()):.0f}s）")
    lines += [
        "",
        "重跑命令：",
        "",
        "```",
        "python research/run_phase0.py" + (" --synthetic" if m["合成数据"] else ""),
        "```",
        "",
        "本报告不写“建议加仓”“建议上线”这类结论。第零阶段的输出只有两种用途："
        "继续，或者终止。",
    ]
    return "\n".join(lines)


# ====================================================================== 入口
def render(bundle: dict, out_dir: Path) -> str:
    parts = [
        header(bundle),
        conclusion(bundle),
        gates(bundle),
        width_section(bundle),
        factor_section(bundle),
        quantile_section(bundle),
        strategy_section(bundle),
        risk_section(bundle),
        trading_section(bundle),
        control_section(bundle),
        segment_section(bundle),
        failure_section(bundle),
        yearly_section(bundle),
        attribution_section(bundle),
        cost_section(bundle),
        sweep_section(bundle),
        param_section(),
        leak_section(bundle),
        repro_section(bundle, out_dir),
    ]
    return "\n\n".join(p for p in parts if p) + "\n"
