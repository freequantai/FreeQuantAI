# Copyright https://aquantai.hongsu.top/

"""AQuantAI 2.0 中文监控界面（Streamlit）。

2.3 的两进程模型：`main.py` 是交易进程（唯一写库的进程），`app.py` 是展示进程，
**只读**。这里的连接用 `mode=ro` 打开，再叠一层 `PRAGMA query_only`——
从物理上保证界面上点不出一个订单。能下单的界面，第一次误触就是真实亏损。

第一阶段的界面只展示"已经确定存在的东西"：配置里的风控阈值、库的结构、
缓存表的覆盖、账户与净值的当前状态。凡是还没有数据的页面一律显示"未接入"，
并列出**届时会显示什么**，不摆零、不摆假曲线——一个显示 0.00 的盈亏和
一个显示"—"的盈亏，在盘后复盘时是完全不同的两件事。

启动：
    python -m streamlit run app.py
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from core.alerts import (ANNUAL_COST_CEILING, ANNUAL_COST_LINE, ANNUAL_COST_TARGET,
                         MIN_ANNUALISE_DAYS, TURNOVER_CAP, TURNOVER_TARGET, collect_alerts)
from core.daily_report import cost_block, exit_mix, fifo_lots
from core.holding_advice import SELL_TOMORROW
from core.rebalance_plan import (build as build_plan, calendar_from_cache,
                                 calendar_gap, next_day_estimate,
                                 DISCLAIMER_HEAD, DISCLAIMER_TAIL)
from core.settings import Settings, SettingsError, load_settings
from data.cache import TABLE_FILES, ParquetStore
from data.realtime import QuoteError, fetch, fresh_note, latest_stamp
from tools.order_ticket import latest_closes

STALE_DAYS = 10          # 行情滞后超过这个自然日数就挂横幅（A 股一周 5 个交易日）
NAV = [
    "首页",
    "系统状态",
    "数据概览",
    "任务调度",
    "风控中心",
    "股票选股",
    "AI 分析",
    "模拟交易",
    "实时看盘",
    "交易复盘",
    "成本与执行看板",
    "策略健康度",
]


# ---------------------------------------------------------------- 加载器
@st.cache_resource(show_spinner=False)
def _boot() -> tuple[Settings | None, str | None]:
    """配置坏了界面也得说清坏在哪——直接白屏是最差的结果。

    `AQUANT_CONFIG` 可以换一份配置：演练库（`data_store/sched_demo.yaml`）与正式库
    是两份文件，界面必须能看其中任何一份，否则"演示跑出来的报告"只能靠读 markdown。
    """
    try:
        return load_settings(os.environ.get("AQUANT_CONFIG") or None), None
    except SettingsError as exc:
        return None, str(exc)


@st.cache_resource(show_spinner=False)
def _connect(path_str: str) -> tuple[sqlite3.Connection | None, str | None]:
    path = Path(path_str)
    if not path.exists():
        return None, f"数据库不存在：{path}（先运行一次 `python main.py`）"
    try:
        con = sqlite3.connect(
            f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False
        )
    except sqlite3.Error as exc:
        return None, f"无法以只读方式打开 {path}：{exc}"
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    return con, None


@st.cache_resource(show_spinner=False)
def _store(path_str: str) -> ParquetStore:
    return ParquetStore(path_str)


def _rows(con: sqlite3.Connection | None, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    if con is None:
        return []
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        # 表还不存在（旧库、空库）不是致命的：界面上那一格显示"—"比整页报错有用。
        return []


def _scalar(con, sql: str, params: tuple = (), default=None):
    rows = _rows(con, sql, params)
    if not rows:
        return default
    value = rows[0][0]
    return default if value is None else value


def _tables(con: sqlite3.Connection | None) -> list[str]:
    """业务表清单。过滤掉 SQLite 自己的 `sqlite_sequence`（AUTOINCREMENT 建出来的），
    否则"13 张表"会在首页显示成 14 张，和规格第十一章对不上。

    结构 v2 起是 **14 张**：第十三章落地的 `task_runs`（11.14）是第 14 张。"""
    return [
        r["name"]
        for r in _rows(
            con,
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
        )
    ]


def _last_trading_day(store: ParquetStore) -> date | None:
    """缓存里的最后一个交易日。取指数表（7 千行）而不是行情表（1,294 万行）。"""
    if not store.has("index"):
        return None
    days = store.frame("index")["date"].dropna()
    return days.max().date() if len(days) else None


def _lag_days(store: ParquetStore, tz: str) -> int | None:
    last = _last_trading_day(store)
    if last is None:
        return None
    return (datetime.now(ZoneInfo(tz)).date() - last).days


# ---------------------------------------------------------------- 公用片段
def _stale_banner(settings: Settings, store: ParquetStore) -> None:
    last = _last_trading_day(store)
    if last is None:
        st.warning("缓存里没有指数数据，无法确认行情截止日——下面所有价格都不可信。")
        return
    lag = _lag_days(store, settings.clock.timezone)
    if lag is not None and lag > STALE_DAYS:
        st.warning(
            f"行情数据截止 **{last}**，距今 **{lag} 天**。界面上的价格、净值、盈亏都只代表那一天，"
            "不代表今天。要用于实盘判断，先更新行情（6.1）。"
        )


def _metric_row(items: list[tuple[str, str, str | None]]) -> None:
    """一行 KPI。值缺失时统一显示"—"，并且不显示 delta——0.00% 会被读成"今天没赚没亏"。"""
    cols = st.columns(len(items))
    for col, (label, value, delta) in zip(cols, items):
        col.metric(label, value, delta)


# ---------------------------------------------------------------- 12.1 首页
def page_home(settings: Settings, con, store: ParquetStore) -> None:
    _stale_banner(settings, store)

    initial = settings.account.initial_cash
    acc = _rows(con, "SELECT initial_cash, cash FROM account ORDER BY id LIMIT 1")
    equity = _rows(
        con,
        # 列名是 `pnl`，不是 `daily_pnl`——写错一次整条 SELECT 就会抛 sqlite3.OperationalError，
        # 被 `_rows` 吞成空列表，于是净值永远不显示，看起来"像还没跑"。
        "SELECT trade_date, cash, market_value, total_value, pnl "
        "FROM daily_equity ORDER BY trade_date DESC LIMIT 2",
    )
    held = _scalar(con, "SELECT COUNT(*) FROM positions WHERE qty > 0", default=0)

    if not acc:
        st.info(
            "账户尚未建立。数据库结构已经就绪，但还没有一笔运行记录——"
            "第一条账户与净值记录会在交易循环接入后（第四、五阶段）写入。"
        )
        _metric_row([
            ("总资产", "—", None),
            ("可用现金", "—", None),
            ("持仓市值", "—", None),
            ("持仓数量", "—", None),
        ])
    else:
        cash = float(acc[0]["cash"])
        mv = float(equity[0]["market_value"]) if equity else float(
            _scalar(con, "SELECT SUM(market_value) FROM positions WHERE qty > 0", default=0.0)
        )
        total = float(equity[0]["total_value"]) if equity else cash + mv
        pnl = total - float(acc[0]["initial_cash"])
        today = None
        if len(equity) >= 2:
            prev = float(equity[1]["total_value"])
            today = total - prev
        elif equity and equity[0]["pnl"] is not None:
            today = float(equity[0]["pnl"])

        _metric_row([
            ("总资产", f"{total:,.2f}", None),
            ("可用现金", f"{cash:,.2f}", None),
            ("持仓市值", f"{mv:,.2f}", None),
            ("持仓数量", f"{int(held or 0)} 只", None),
        ])
        _metric_row([
            ("今日盈亏", "—" if today is None else f"{today:+,.2f}", None),
            ("累计盈亏", f"{pnl:+,.2f}", None),
            ("累计收益率", f"{pnl / float(acc[0]['initial_cash']):+.2%}", None),
            ("净值日期", "—" if not equity else str(equity[0]["trade_date"]), None),
        ])
        if not equity:
            st.caption("还没有写 `daily_equity`：上面的总资产是按 现金 + 持仓市值 现算的，不是收盘净值。")

    # 首页只放一行日期，清单在「模拟交易」页首（12.4）。调仓日是这套策略里唯一
    # 能提前好多天知道的"未来事件"，藏在第三屏的表格里就没人看了。
    _rebalance_banner(settings, con, store)

    st.divider()
    st.markdown("**系统运行状态**")
    db_ok = con is not None
    tbl = len(_tables(con)) if db_ok else 0
    pairs = [
        ("配置", f"已加载 v{settings.version}", True),
        ("数据库", f"{Path(settings.paths.database).name}，{tbl} 张表" if db_ok else "不可读", db_ok),
        ("缓存", f"{len(store.names())} 张表", len(store.names()) > 0),
        ("AI", "关闭（不参与任何流程）" if not settings.ai.enabled else "启用", not settings.ai.enabled),
    ]
    cols = st.columns(len(pairs))
    for col, (name, detail, ok) in zip(cols, pairs):
        col.markdown(f"**{name}**  \n{'正常' if ok else '异常'} · {detail}")
    st.caption(f"完整的启动自检（含目录可写、建库幂等、列齐全）请运行 `python main.py --check`。")


# ---------------------------------------------------------------- 系统状态
def page_status(settings: Settings, con, store: ParquetStore) -> None:
    _stale_banner(settings, store)

    now = datetime.now(ZoneInfo(settings.clock.timezone))
    st.markdown(f"**当前时间**　{now:%Y-%m-%d %H:%M:%S} {settings.clock.timezone}"
                f"（{'已收盘' if now.time() >= settings.clock.close_time else '盘前/盘中'}，"
                f"收盘时点 {settings.clock.close_time:%H:%M}）")

    st.markdown("**路径**")
    st.table(pd.DataFrame([
        {"用途": name, "路径": str(path)}
        for name, path in (
            ("配置文件", settings.source),
            ("数据目录", settings.paths.data_store),
            ("数据库", settings.paths.database),
            ("行情缓存", settings.paths.raw_cache or "<未配置>"),
            ("日志", settings.paths.logs),
            ("报告", settings.paths.reports),
        )
    ]))

    st.markdown("**数据库**")
    if con is None:
        st.error("数据库不可读；先运行 `python main.py`。")
    else:
        version = _scalar(con, "PRAGMA user_version")
        tables = _tables(con)
        counts = {name: _scalar(con, f"SELECT COUNT(*) FROM {name}", default=0) for name in tables}
        st.table(pd.DataFrame(
            [{"表": k, "行数": v} for k, v in counts.items()]
        ))
        st.caption(f"结构版本 v{version}，共 {len(tables)} 张表（第十一章 11.1～11.13）。")

    st.markdown("**AI 层（5.0）**")
    if settings.ai.enabled:
        st.warning(f"AI 已启用：provider={settings.ai.provider}，影子期要求 {settings.ai.shadow_days} 个交易日。")
    else:
        st.success("AI 未启用（可回测模式）：整层不参与任何流程，选股与风控全部由规则决定。")


# ---------------------------------------------------------------- 数据概览
def page_data(settings: Settings, con, store: ParquetStore) -> None:
    _stale_banner(settings, store)

    try:
        scan = store.scan()          # 只读 parquet 页脚，不把 308 MB 拉进内存
    except Exception as exc:  # noqa: BLE001 - 界面要把错误原样说出来
        st.error(f"读取缓存目录失败：{exc}")
        return

    if not scan:
        st.warning(f"缓存目录 {store.dir} 下没有任何表。")
        return

    st.table(pd.DataFrame([
        {
            "表": r["table"],
            "文件": Path(str(r["path"])).name,
            "行数": f"{int(r['rows']):,}",
            "列数": r["columns"],
            "大小(MB)": r["mb"],
            "必需列": "缺 " + "、".join(r["missing"]) if r["missing"] else "齐全",
        }
        for r in scan
    ]))
    total_mb = sum(float(r["mb"]) for r in scan)
    st.caption(f"{store.dir}　合计 {sum(int(r['rows']) for r in scan):,} 行 / {total_mb:,.1f} MB")

    missing = [n for n in TABLE_FILES if not store.has(n)]
    if missing:
        st.info(f"尚未取到：{'、'.join(missing)}（第十一章的启动补数会在第五阶段接上）")

    if store.has("universe"):
        uni = store.frame("universe")
        alive = uni["delist_date"].isna().sum()
        st.markdown("**股票池底表（6.6 幸存者偏差）**")
        cols = st.columns(3)
        cols[0].metric("在册股票", f"{len(uni):,}")
        cols[1].metric("其中未退市", f"{int(alive):,}")
        cols[2].metric("已退市", f"{len(uni) - int(alive):,}")
        st.caption("已退市的股票必须留在底表里，否则 2015 年买过、2020 年退市的那一批会被整体抹掉。")

    last = _last_trading_day(store)
    if last is not None:
        st.markdown(f"**行情覆盖**　截止 {last}（滞后 {_lag_days(store, settings.clock.timezone)} 天）")
        st.caption("完整区间与交易日数请运行 `python main.py --deep`：那一步会把行情读进来，慢 3～5 秒。")

    _universe_panel(con)


def _universe_panel(con) -> None:
    """11.9 的产出：按日生成的股票池。

    这一块存在的理由是"能不能选到票"必须能当场被质疑：某天池子突然少了两百只，
    要么是规则算错了，要么是真有一批停牌——只有把逐日入选数和停牌数摆在一起，
    才分得清是哪一种。
    """
    st.markdown("**股票池历史（11.9，`universe_history`）**")
    span = _rows(con, "SELECT COUNT(DISTINCT trade_date) AS days, COUNT(*) AS rows_,"
                      " MIN(trade_date) AS first, MAX(trade_date) AS last FROM universe_history")
    if not span or not span[0]["days"]:
        st.info("还没有生成过股票池。在 `main.py` 一侧运行：`python main.py --build-universe`")
        return

    info = span[0]
    st.caption(f"{info['first']} ~ {info['last']}　{int(info['days']):,} 个交易日　"
               f"{int(info['rows_']):,} 行（含已退市与停牌）")

    daily = _rows(
        con,
        "SELECT trade_date, SUM(in_universe) AS picked, SUM(is_suspended) AS halted,"
        " COUNT(*) AS registry FROM universe_history"
        " GROUP BY trade_date ORDER BY trade_date DESC LIMIT 60",
    )
    if not daily:
        return
    today = daily[0]
    _metric_row([
        (f"入选（{today['trade_date']}）", f"{int(today['picked']):,} 只", None),
        ("停牌", f"{int(today['halted']):,} 只", None),
        ("在册", f"{int(today['registry']):,} 只", None),
        ("覆盖交易日", f"{int(info['days']):,} 天", None),
    ])

    frame = pd.DataFrame([dict(r) for r in reversed(daily)]).set_index("trade_date")
    st.line_chart(frame[["picked"]], height=180)
    st.caption(f"最近 {len(frame)} 个交易日的入选只数。曲线陡降先看停牌数——"
               "春节前后整段停牌不算异常，规则改动导致的下降才是。")

    null_sw1 = _scalar(con, "SELECT COUNT(*) FROM universe_history WHERE sw1 IS NULL", default=0)
    total = int(info["rows_"])
    if null_sw1 and total and null_sw1 >= total * 0.5:
        st.warning(
            f"{null_sw1:,} / {total:,} 行的行业为空：`industry_map`（11.10）还没有按 as-of 导入。"
            "行业集中度约束（8.3.2）在它到位之前只能看着，不能生效。"
        )


# ---------------------------------------------------------------- 12.5 风控中心（静态部分）
def page_risk(settings: Settings, con, store: ParquetStore) -> None:
    rk = settings.risk
    cash = settings.account.initial_cash

    st.markdown("**单票约束（8.1 / 8.2）**")
    _metric_row([
        ("权重下限", f"{rk.weight_min:.1%}", f"{rk.amount_min:,.0f} 元"),
        ("权重上限", f"{rk.weight_max:.1%}", f"{rk.amount_max:,.0f} 元"),
        ("持仓数", f"{rk.max_holdings} 只", None),
        ("本金", f"{cash:,.0f} 元", None),
    ])

    st.markdown("**集中度与相关性（8.3）**")
    st.table(pd.DataFrame([
        {"约束": "同一申万一级行业", "上限": f"{rk.max_per_industry_1} 只", "出处": "8.3.2"},
        {"约束": "同一申万二级行业", "上限": f"{rk.max_per_industry_2} 只", "出处": "8.3.2"},
        {"约束": "创业板 × 一级行业", "上限": f"{rk.max_chinext_per_industry_1} 只", "出处": "8.3.2"},
        {"约束": f"两两相关系数（{rk.corr_window} 日）", "上限": f"{rk.corr_max:.2f}", "出处": "8.3.3"},
        {"约束": "单日跌幅（主板）", "上限": f"{rk.event_drop_main:.0%}", "出处": "8.3 第 9 条"},
        {"约束": "单日跌幅（创业板）", "上限": f"{rk.event_drop_chinext:.0%}", "出处": "8.3 第 9 条"},
        {"约束": "当日新开且跌超", "上限": f"{rk.data_anomaly_drop:.0%}", "出处": "8.3.1"},
    ]))

    st.markdown("**波动率阈值（8.3.5，与预期波动 26% 成固定倍数）**")
    _metric_row([
        (f"告警（{rk.vol_warn / 0.26:.1f} × 26%）", f"{rk.vol_warn:.0%}", None),
        (f"强制降档（{rk.vol_force_cut / 0.26:.1f} × 26%）", f"{rk.vol_force_cut:.0%}", None),
        ("回落到此值以下才解除", f"{rk.vol_recover:.0%}", None),
        ("计算窗口", f"{rk.vol_window} 日", None),
    ])
    st.caption("回落后不自动恢复满仓，等下一个调仓日——否则会在阈值附近来回抖动（8.3.5）。")

    st.markdown("**回撤降档（8.5）**")
    st.dataframe(pd.DataFrame([
        {"档位": f"回撤 ≥ {tier:.0%}", "持仓上限": f"{cap} 只" if cap else "只卖不买"}
        for tier, cap in zip(rk.drawdown_tiers, rk.drawdown_name_caps)
    ]), hide_index=True, width="stretch")
    if rk.drawdown_enabled:
        st.error("回撤降档已启用——8.5.3 实测它会锁死路径（0.19% / 3.81% / -67.31%），确认是有意为之。")
    else:
        st.caption(
            "默认关闭（8.5.3）：它是一把暴露开关，不是回撤方案。四档阈值留在生成风控事件与"
            "人工确认流程里，不接进自动撮合。"
        )

    st.markdown("**费用模型（10.4，单笔 8,333 元来回）**")
    rt = settings.cost.round_trip(8_333.0)
    st.table(pd.DataFrame([
        {"项目": "佣金（万三，最低 5 元，双边）", "金额": f"{settings.cost.commission_min * 2:,.2f} 元"},
        {"项目": "印花税（0.05%，卖出）", "金额": f"8,333 × {settings.cost.stamp_tax_rate:.3%} = {8_333 * settings.cost.stamp_tax_rate:,.2f} 元"},
        {"项目": "过户费（0.001%，双边）", "金额": f"{8_333 * settings.cost.transfer_fee_rate * 2:,.2f} 元"},
        {"项目": "滑点（0.08% 单边）", "金额": f"{rt['slippage']:,.2f} 元"},
        {"项目": "合计", "金额": f"{rt['total']:,.2f} 元（{rt['ratio']:.3%}）"},
        {"项目": "7.9 预算口径", "金额": f"{settings.cost.round_trip_budget:.2%}（低 {rt['ratio'] - settings.cost.round_trip_budget:.2%}，记账不修正）"},
    ]))

    st.divider()
    st.markdown("**动态风控项（当前无持仓，等交易循环接入后显示）**")
    st.markdown(
        "- 仓位利用率与档位（100% / 50% / 25%）\n"
        "- 每只持仓的权重与 10.7%～18% 区间的关系条\n"
        "- 组合回撤与四档阈值的位置、当前熔断状态\n"
        "- 组合近 20 日实现波动率\n"
        "- 一级行业占比与 2 只上限\n"
        "- **持仓两两相关系数矩阵**（12.5 的必需元素：超过半数系数 > 0.6 时，名义 6 只实质 2～3 只）\n"
        "- 风控事件与拒绝记录（`risk_events` / `order_attempts`，表已建好）"
    )

    st.markdown("**20.4 明令禁止的两条（配置层已锁死）**")
    st.table(pd.DataFrame([
        {"开关": "allow_leverage", "状态": "禁止", "原因": "两融门槛 50 万不可达（19.5）"},
        {"开关": "allow_drawdown_relax", "状态": "禁止", "原因": "回撤后放宽门槛 = 把没赚钱换成亏钱"},
    ]))


# ---------------------------------------------------------------- 公用的取数片段
STATUS_TEXT = {
    "DONE": "完成", "FAILED": "失败", "BLOCKED": "阻塞",
    "SKIPPED": "跳过", "RUNNING": "运行中",
}


def _latest_day(con, store: ParquetStore) -> date | None:
    """库里最新的一天：任务记录 → 净值 → 候选表 → 行情缓存。

    不用 `date.today()`：周日打开界面时"今天没有记录"并不代表程序坏了，
    但把人领到一张全空的表上，就会真的让人以为程序坏了。
    """
    for sql in (
        "SELECT MAX(trade_date) AS d FROM task_runs",
        "SELECT MAX(trade_date) AS d FROM daily_equity",
        "SELECT MAX(trade_date) AS d FROM daily_universe",
    ):
        value = _scalar(con, sql)
        if value:
            return pd.Timestamp(value).date()
    return _last_trading_day(store)


def _name_map(store: ParquetStore) -> dict[str, str]:
    """代码 → 名称。整张表都是 6 位数字时，人分不清哪只是自己昨天卖掉的。"""
    if not store.has("universe"):
        return {}
    uni = store.frame("universe")
    if "code" not in uni.columns or "name" not in uni.columns:
        return {}
    return {str(c): str(n) for c, n in zip(uni["code"], uni["name"])}


# ---------------------------------------------------------------- 13 章 任务调度
def page_tasks(settings: Settings, con, store: ParquetStore) -> None:
    """第十三章的任务表。**这是"程序今天跑到哪一步"的唯一现场。**

    报告回答"赚没赚"，这一页回答"跑没跑"。两者缺一个，无人值守就是句空话。
    """
    from core.scheduler import MAX_ATTEMPTS, TASKS   # 延迟导入：界面只读，不必加载交易引擎

    day = _latest_day(con, store)
    if con is None or day is None:
        st.info("库里还没有任何一天的记录。先在交易进程一侧运行 `python main.py --schedule --once`。")
        return

    records = {str(r["task"]): r for r in _rows(
        con,
        "SELECT task, status, attempts, detail, started_at, finished_at"
        " FROM task_runs WHERE trade_date = ?",
        (str(day),),
    )}

    counts: dict[str, int] = {}
    table = []
    for task in TASKS:
        rec = records.get(task.name)
        status = str(rec["status"]) if rec else "未运行"
        counts[status] = counts.get(status, 0) + 1
        table.append({
            "时点": task.at,
            "任务": task.title,
            "状态": STATUS_TEXT.get(status, status),
            "尝试": f"{int(rec['attempts'])}/{MAX_ATTEMPTS}" if rec else "—",
            "完成于": (str(rec["finished_at"] or "")[11:19] or "—") if rec else "—",
            "说明": str(rec["detail"] or "") if rec else "",
        })

    _metric_row([
        ("交易日", str(day), None),
        ("完成", f"{counts.get('DONE', 0)} 项", None),
        ("失败 / 阻塞", f"{counts.get('FAILED', 0)} / {counts.get('BLOCKED', 0)}", None),
        ("跳过", f"{counts.get('SKIPPED', 0)} 项", None),
        ("未运行", f"{counts.get('未运行', 0)} 项", None),
    ])
    st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch")
    st.caption(
        "跳过（SKIPPED）＝今天不需要做（休市、非调仓日、AI 关闭），下游照常；"
        "阻塞（BLOCKED）＝上游挂了，下游一行都不许跑。把两者混成一个状态，"
        "「AI 关闭」就会把整条流程停掉。"
    )

    st.markdown("**最近 10 个交易日**")
    days = [str(r["trade_date"]) for r in _rows(
        con, "SELECT DISTINCT trade_date FROM task_runs ORDER BY trade_date DESC LIMIT 10")]
    if not days:
        st.caption("还没有任何任务记录。")
    else:
        marks = ",".join("?" * len(days))
        frame = pd.DataFrame([dict(r) for r in _rows(
            con,
            "SELECT trade_date, status, COUNT(*) AS n FROM task_runs"
            f" WHERE trade_date IN ({marks}) GROUP BY trade_date, status",
            tuple(days),
        )])
        if not frame.empty:
            pivot = frame.pivot(index="trade_date", columns="status", values="n")
            pivot = pivot.fillna(0).sort_index(ascending=False).astype(int)
            pivot.index.name = "交易日"
            st.dataframe(pivot, width="stretch")

    st.markdown("**风险告警**")
    st.caption("与每日报告同源（`core/alerts.py`）：报告里出现的红点，这里一定也在，反之亦然。")
    alerts = collect_alerts(con, day, settings=settings, cache_last=_last_trading_day(store))
    if not alerts:
        st.success("无告警：行情、任务、成本、换手、池宽五项都在阈值内。")
    for alert in alerts:
        text = f"**{alert.title}**　{alert.detail}　*（{alert.source}）*　→ {alert.action}"
        if alert.level == "红":
            st.error(text)
        else:
            st.warning(text)

    lock = Path(settings.paths.data_store) / "scheduler.lock"
    held = "存在——交易进程正在运行，或上次异常退出没清掉" if lock.exists() else "不存在（当前没有调度进程在跑）"
    st.caption(f"进程锁 `{lock.name}`：{held}。两个调度器同时跑比不跑更糟，所以抢不到锁就直接退出。")


# ---------------------------------------------------------------- 12.2 股票选股
def page_screen(settings: Settings, con, store: ParquetStore) -> None:
    """12.2。选股结果必须能当场被质疑：排名、分位、状态、为什么没买。"""
    rule = settings.strategy
    day = _scalar(con, "SELECT MAX(trade_date) FROM daily_universe")
    if con is None or not day:
        st.info("还没有 `daily_universe` 记录。等 `screen` 任务跑过一天（13 章 15:20）再回来看。")
        return
    day = str(day)
    names = _name_map(store)

    ranked = _scalar(con, "SELECT COUNT(*) FROM daily_universe"
                          " WHERE trade_date = ? AND rank IS NOT NULL", (day,), default=0)
    cand = _scalar(con, "SELECT COUNT(*) FROM daily_universe"
                        " WHERE trade_date = ? AND rank <= ?", (day, rule.buy_rank), default=0)
    held = {str(r["code"]): int(r["qty"]) for r in
            _rows(con, "SELECT code, qty FROM positions WHERE qty > 0")}

    _metric_row([
        ("交易日", day, None),
        ("有名次", f"{int(ranked):,} 只", None),
        ("候选（前 %d 名）" % rule.buy_rank, f"{int(cand)} 只", None),
        ("持仓", f"{len(held)} 只", None),
    ])

    rows = _rows(
        con,
        "SELECT rank, code, score, mom_pct, vol_pct, val_pct, liq_pct, qlt_pct, skip_reason"
        " FROM daily_universe WHERE trade_date = ? AND rank <= ? ORDER BY rank",
        (day, rule.sell_rank),
    )
    table = []
    for r in rows:
        rank = int(r["rank"])
        if rank <= rule.buy_rank:
            state = "候选内"
        elif rank <= rule.sub_rank:
            state = "替补区"
        else:
            state = "缓冲区"
        code = str(r["code"])
        table.append({
            "排名": rank,
            "代码": code,
            "名称": names.get(code, ""),
            "得分": None if r["score"] is None else round(float(r["score"]), 4),
            "MOM": None if r["mom_pct"] is None else round(float(r["mom_pct"]), 3),
            "VOL": None if r["vol_pct"] is None else round(float(r["vol_pct"]), 3),
            "VAL": None if r["val_pct"] is None else round(float(r["val_pct"]), 3),
            "LIQ": None if r["liq_pct"] is None else round(float(r["liq_pct"]), 3),
            "QLT": None if r["qlt_pct"] is None else round(float(r["qlt_pct"]), 3),
            "状态": state,
            "持仓": "是" if code in held else "",
            "未买原因": str(r["skip_reason"] or ""),
        })

    if not table:
        st.warning(f"{day} 的 `daily_universe` 没有任何名次记录：`screen` 写进去了吗？")
    else:
        frame = pd.DataFrame(table)
        # 替补区（41～60）与缓冲区（61～120）用不同底色：这三段在操作上是三件事，
        # 但打印出来全是一列数字，只靠"排名"这一列读，一定会读错（7.6.2）。
        tints = {
            "替补区": "background-color: rgba(255, 193, 7, 0.20)",
            "缓冲区": "background-color: rgba(158, 158, 158, 0.14)",
        }

        def _tint(row):
            style = tints.get(str(row["状态"]), "")
            return [style] * len(row)

        st.markdown(f"**{rule.buy_rank + 1}～{rule.sell_rank} 名的完整名单**")
        st.dataframe(frame.style.apply(_tint, axis=1), hide_index=True, width="stretch")
        st.caption(
            f"分位是**统一方向之后**的值（7.4.1 把 MOM 与 LIQ 翻了方向），0.99 表示在全市场最靠前。"
            f"候选内 ≤{rule.buy_rank}；替补区 {rule.buy_rank + 1}～{rule.sub_rank} 只在前者买不到时启用；"
            f"缓冲区 {rule.sub_rank + 1}～{rule.sell_rank} 是持仓的容忍带——跌出这里才卖（7.7）。"
        )

    st.markdown("**持仓诊断：近 20 日排名轨迹**")
    if not held:
        st.caption("当前无持仓。等 `orders` 任务撮合出第一笔买入后，这里会画出每条持仓的排名曲线。")
    else:
        codes = sorted(held)
        marks = ",".join("?" * len(codes))
        track = _rows(
            con,
            "SELECT trade_date, code, rank FROM daily_universe"
            f" WHERE code IN ({marks}) AND trade_date <= ?"
            " ORDER BY trade_date DESC LIMIT ?",
            (*codes, day, len(codes) * 20),
        )
        hist = pd.DataFrame([dict(r) for r in track])
        if hist.empty:
            st.caption("持仓股票在最近 20 个交易日里没有名次记录。")
        else:
            pivot = hist.pivot_table(index="trade_date", columns="code", values="rank", aggfunc="last")
            pivot = pivot.sort_index(ascending=False)
            pivot.index.name = "交易日"
            pivot.columns = [f"{c} {names.get(c, '')}".strip() for c in pivot.columns]
            st.line_chart(pivot, height=260)
            st.caption(
                f"纵轴是全市场排名，**越小越好**：曲线往上爬意味着这只正在掉队，"
                f"越过第 {rule.sell_rank} 名就会被卖出（7.7）。"
            )


# ---------------------------------------------------------------- 12.3 AI 分析
def page_ai(settings: Settings, con, store: ParquetStore) -> None:
    """12.3。AI 关闭时这一页必须**大声说关闭**，而不是摆一张空表。"""
    if not settings.ai.enabled:
        st.success("AI 未启用（可回测模式）：整层不参与任何流程，选股与风控全部由规则决定。")
        st.markdown(
            "启用后这一页显示（12.3）：新闻/公告正文与 `as_of_date`、千问给出的事件类型枚举与"
            "风险等级枚举、关键证据引文、是否触发替换、被跳过的股票与日期、复核状态。"
        )
        st.caption(
            f"5.0 的门：先在影子模式跑满 {settings.ai.shadow_days} 个交易日，"
            "且不得用同一段样本既调参又验收（20.4）。"
        )
    else:
        st.warning(f"AI 已启用：provider={settings.ai.provider}，影子期 {settings.ai.shadow_days} 个交易日。")

    count = int(_scalar(con, "SELECT COUNT(*) FROM ai_analysis", default=0) or 0)
    st.markdown(f"**`ai_analysis` 现有记录：{count} 条**")
    if not count:
        st.caption("0 条是正确的：没有启用就不该有任何 AI 结论落库（5.0）。")
        return
    rows = _rows(
        con,
        "SELECT analyzed_at, code, event_type, risk_level, model_name, model_version, as_of_date"
        " FROM ai_analysis ORDER BY analyzed_at DESC LIMIT 20",
    )
    st.dataframe(pd.DataFrame([dict(r) for r in rows]), hide_index=True, width="stretch")


# ---------------------------------------------------------------- 调仓计划（12.4 页首）
# 页首那张卡：**下一个调仓日会发生什么**。它自己不做任何判断——日历、卖出、候选、
# 预算全部来自 core/rebalance_plan.py，那里逐条指着 engine 的函数。界面只摆结果（2.3）。
PLAN_TTL = 600          # 交易日历与候选收盘价一天只有一个版本，十分钟刷一次足够


@st.cache_data(show_spinner=False, ttl=PLAN_TTL)
def _calendar(cache_dir: str, as_of: str) -> list[date]:
    """交易日历（行情与指数的日期并集）。必须缓存：`prices` 有一千三百万行，
    冷读约 0.3 秒（只读 `date` 一列并先去重），每页都读会把界面拖成秒级。"""
    return calendar_from_cache(cache_dir, as_of)


@st.cache_data(show_spinner=False, ttl=PLAN_TTL)
def _closes(cache_dir: str, day: str, codes: tuple[str, ...]) -> dict[str, float]:
    """候选股的净值日收盘价——与跟单核对表同一个函数（`order_ticket.latest_closes`）。"""
    return latest_closes(Path(cache_dir), day, list(codes))


def _anchor(store: ParquetStore, equity_day: str | None) -> date | None:
    """调仓日从哪一天往后数：净值日与行情末日里**较晚**的那一个。

    两者正常是同一格。落后的时候取晚的——行情已经到周五而账本停在周四，真实的
    "还有几天"要从周五数；按账本数会多算一天，而那一天正是要挂单的日子。
    """
    days = [pd.Timestamp(d).date() for d in (equity_day, _last_trading_day(store)) if d]
    return max(days) if days else None


def _pending_orders(con, account_id: int) -> dict[str, dict[str, dict]]:
    """账本里未了结的委托，按（代码, 方向）索引——`advise()` 和空位式子都要它。"""
    out: dict[str, dict[str, dict]] = {}
    for r in _rows(
        con,
        "SELECT code, side, qty, reason FROM orders"
        " WHERE account_id = ? AND status IN ('NEW', 'PENDING', 'PARTIALLY_FILLED')",
        (account_id,),
    ):
        out.setdefault(str(r["code"]), {})[str(r["side"])] = dict(r)
    return out


def _ranks(con) -> tuple[str | None, dict[str, int | None]]:
    """最近一次名次表：`(名次日, {代码: 名次})`。表空时返回 `(None, {})`。"""
    day = _scalar(con, "SELECT MAX(trade_date) FROM daily_universe")
    if not day:
        return None, {}
    rows = _rows(con, "SELECT code, rank FROM daily_universe WHERE trade_date = ?", (str(day),))
    return str(day), {str(r["code"]): (None if r["rank"] is None else int(r["rank"]))
                      for r in rows}


def _holdings(con, account_id: int, ranks: dict[str, int | None]) -> list[dict]:
    """持仓 + 每张建议要用的两样账本事实：持有几个交易日、最后一次有名次是哪天。"""
    out: list[dict] = []
    for r in _rows(
        con,
        "SELECT code, qty, sellable_qty, avg_cost, buy_date, last_price, market_value"
        " FROM positions WHERE account_id = ? AND qty > 0 ORDER BY code",
        (account_id,),
    ):
        code = str(r["code"])
        last_rank_day = _scalar(
            con, "SELECT MAX(trade_date) FROM daily_universe"
                 " WHERE code = ? AND rank IS NOT NULL", (code,))
        out.append({
            "code": code,
            "qty": int(r["qty"]),
            "sellable": int(r["sellable_qty"]),
            "cost": float(r["avg_cost"]),
            "buy_date": str(r["buy_date"]),
            "last_price": None if r["last_price"] is None else float(r["last_price"]),
            "market_value": None if r["market_value"] is None else float(r["market_value"]),
            "rank": ranks.get(code),
            # 持有天数按账本自己的净值日历数（不是自然日）：时间止损用的是交易日。
            "held_days": int(_scalar(
                con, "SELECT COUNT(*) FROM daily_equity WHERE account_id = ? AND trade_date > ?",
                (account_id, str(r["buy_date"])), default=0) or 0),
            "last_rank_day": None if last_rank_day is None else str(last_rank_day),
        })
    return out


def _draw_plan(settings: Settings, plan: dict) -> None:
    """把计划画成一张卡。表上的每一列都要能指出一条规则，不能出现"建议关注"。"""
    rule = settings.strategy
    left = plan["trading_days_left"]
    with st.container(border=True):
        st.markdown("#### 调仓计划")
        st.caption(
            f"下一个调仓日会发生什么。只复述规则——{rule.rebalance_days} 个交易日调一次仓 / "
            f"名次越过 {rule.sell_rank} 或持有满 {rule.time_stop_days} 日卖出 / "
            f"每只按 总资产 ÷ {rule.n_hold} 下单——不预测行情。")
        if left < 0:
            when = "算不出来"
        elif left == 0:
            when = f"就在 {plan['day']}"
        else:
            when = f"还有 {left} 个交易日"
        _metric_row([
            ("下一个调仓日", when, None),
            ("计划卖出", f"{len(plan['sells'])} 只", None),
            ("买入空位", f"{plan['slots']} 个", None),
            ("可动用资金", f"{plan['available']:,.0f}", None),
        ])
        if left > 0:
            est = plan["next_day"]
            st.caption(
                f"锚点 {plan['day']}（净值日与行情末日里较晚的那天），调仓日 = 它之后第 {left} 个交易日"
                + (f"，约 **{est}**——日期按工作日估的（未来交易日还没进缓存），"
                   "准确的是上面那个交易日数。" if est else "。"))
        elif left == 0:
            st.warning(
                f"**{plan['day']} 就是调仓日**：卖单与买单都在开盘时挂出。这天如果已经过去，"
                "那批委托在下面的订单状态里，看它成交了没有。")
        else:
            st.caption("交易日历读不出来（缓存里没有行情日期），\"还有几天\"说不准；"
                       "下面只剩账本上的事实。")

        st.markdown("**这天卖出**")
        if not plan["sells"]:
            st.caption("没有卖出：持仓全在候选内或替补区，也没有满时间止损的票。")
        else:
            st.dataframe(pd.DataFrame([{
                "何时": "明日开盘（已挂单）" if row["advice"] == SELL_TOMORROW else "调仓日开盘",
                "代码": row["code"],
                "名称": row["name"],
                "股数": row["sell_qty"],
                "参考价": "—" if row["price"] is None else f"{row['price']:,.3f}",
                "金额（估）": "—" if row["amount"] is None else f"{row['amount']:,.0f}",
                "为什么卖": row["reason"],
            } for row in plan["sells"]]), hide_index=True, width="stretch")

        st.markdown(f"**这天买入（空位 {plan['slots']} 个）**")
        if plan["slots"] <= 0:
            st.caption("没有空位：持仓加上已经挂出的买单，已经到持仓上限。")
        elif not plan["candidates"]:
            st.caption("没有候选：名次表是空的，或者候选里的票都已经持有/挂着买单。")
        else:
            st.dataframe(pd.DataFrame([{
                "轮次": row["round"],
                "名次": row["rank"],
                "代码": row["code"],
                "名称": row["name"],
                "参考价": "—" if row["price"] is None else f"{row['price']:,.3f}",
                "股数": row["qty"],
                "金额（估）": f"{row['amount']:,.0f}",
                "说明": row["why"] or "按 8.2 的整手预算",
            } for row in plan["candidates"]]), hide_index=True, width="stretch")

        for note in plan["notes"]:
            st.caption(f"· {note}")
        st.caption(f"**{DISCLAIMER_HEAD}** {DISCLAIMER_TAIL}")


def _rebalance_card(settings: Settings, con, store: ParquetStore, account_id: int,
                    names: dict[str, str], cash: float, total: float,
                    equity_day: str | None) -> tuple[dict, list[dict]]:
    """页首的卡。返回 `(plan, holdings)`：下面的持仓表复用同一份建议，两张表不会打架。"""
    pending = _pending_orders(con, account_id)
    rank_day, ranks = _ranks(con)
    book = _holdings(con, account_id, ranks)
    as_of = _anchor(store, equity_day)
    calendar = _calendar(str(store.dir), str(as_of)) if as_of else []
    # 只取可能被选中那一段（前 sub_rank 名）的收盘价：再远的名次不会被买。
    codes = tuple(code for code, rank in ranks.items()
                  if rank is not None and rank <= settings.strategy.sub_rank)
    closes = _closes(str(store.dir), str(rank_day), codes) if rank_day and codes else {}
    plan = build_plan(
        day=as_of, calendar=calendar, every=settings.strategy.rebalance_days,
        holdings=book, ranks=ranks, rank_day=rank_day, pending=pending,
        cash=cash, total_value=total, settings=settings, names=names, closes=closes)
    _draw_plan(settings, plan)
    return plan, book


def _rebalance_banner(settings: Settings, con, store: ParquetStore) -> None:
    """首页的一行：调仓日还有几天、大约哪天。明细在「模拟交易」页首。"""
    as_of = _anchor(store, _scalar(con, "SELECT MAX(trade_date) FROM daily_equity"))
    if as_of is None:
        return
    calendar = _calendar(str(store.dir), str(as_of))
    _, left = calendar_gap(calendar, as_of, settings.strategy.rebalance_days)
    if left < 0:
        return                       # 日历读不出来：不摆一个瞎猜的日子
    if left == 0:
        text = f"**{as_of} 就是调仓日**"
    else:
        est = next_day_estimate(as_of, left)
        text = (f"下一个调仓日 **还有 {left} 个交易日**"
                + (f"（约 {est}，日期是估的）" if est else ""))
    st.info(f"{text}。要卖什么、要买什么，在「模拟交易」页首的**调仓计划**里。")


# ---------------------------------------------------------------- 12.4 模拟交易
def page_sim(settings: Settings, con, store: ParquetStore) -> None:
    """12.4。订单、成交、持仓。**这一页永远只读**（2.3）。"""
    acc = _rows(con, "SELECT id, initial_cash, cash, frozen_cash FROM account ORDER BY id LIMIT 1")
    if not acc:
        st.info("账户尚未建立：还没有跑过 `orders` 任务（13 章 16:20）。")
        return
    account_id = int(acc[0]["id"])
    names = _name_map(store)

    equity = _rows(
        con,
        "SELECT trade_date, total_value, pnl FROM daily_equity"
        " WHERE account_id = ? ORDER BY trade_date DESC LIMIT 1",
        (account_id,),
    )
    cash = float(acc[0]["cash"])
    # 没有净值行时就现算（与首页同一个口径）：调仓预算要的是"现在一共有多少钱"。
    total = float(equity[0]["total_value"]) if equity else cash + float(_scalar(
        con, "SELECT COALESCE(SUM(market_value), 0) FROM positions"
             " WHERE account_id = ? AND qty > 0", (account_id,), default=0.0) or 0.0)

    # 调仓计划放页首：这一页只能看过去（持仓、成交），只有它说的是接下来会发生什么。
    # 顺手把 `book` 拿回来——下面的持仓表用同一份建议，两张表就不会互相矛盾。
    plan, book = _rebalance_card(
        settings, con, store, account_id, names, cash, total,
        None if not equity else str(equity[0]["trade_date"]))

    _metric_row([
        ("可用现金", f"{cash:,.2f}", None),
        ("冻结资金", f"{float(acc[0]['frozen_cash']):,.2f}", None),
        ("总资产", "—" if not equity else f"{total:,.2f}", None),
        ("净值日期", "—" if not equity else str(equity[0]["trade_date"]), None),
    ])

    st.markdown("**当前持仓（T+1：当日买入次日才可卖）**")
    rule = settings.strategy
    if not book:
        st.caption("空仓。")
    else:
        advice_of = {row["code"]: row for row in plan["rows"]}
        table = []
        for item in book:
            row = advice_of[item["code"]]
            last, value = item["last_price"], item["market_value"]
            pnl = None if last is None else (last - item["cost"]) * item["qty"]
            table.append({
                "代码": item["code"],
                "名称": names.get(item["code"], ""),
                "建议": row["advice"],
                "持仓": item["qty"],
                "可卖": item["sellable"],
                "成本": f"{item['cost']:,.3f}",
                "现价": "—" if last is None else f"{last:,.3f}",
                "市值": "—" if value is None else f"{value:,.2f}",
                "浮动盈亏": "—" if pnl is None else f"{pnl:+,.2f}",
                "买入日": item["buy_date"],
                "依据": row["reason"],
            })
        st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch")
        st.caption(
            "现价与市值取自最近一次收盘行情，不是实时价格。"
            f"**建议**只复述规则（7.6.2 缓冲区 / 7.7 时间止损 / 8.2 等额仓位），不判断行情："
            f"名次取 {plan['rank_day'] or '—'} 那一次；\"明日卖出\"= 账本里已有卖单，"
            f"\"待调仓日卖出\"= 名次越过 {rule.sell_rank} 或持有满 {rule.time_stop_days} 日且已出候选，"
            "这两种卖单只在调仓日挂出；\"持有·无行情\"= 当天不在股票池（停牌 / 跌破 2 元 /"
            " 流动性不足），缓冲区不适用，但持有满期后的调仓日照样按时间止损卖出。")

    st.markdown("**订单状态（10.2 的六个状态）**")
    counts = {str(r["status"]): int(r["n"]) for r in
              _rows(con, "SELECT status, COUNT(*) AS n FROM orders GROUP BY status")}
    labels = [("NEW", "新建"), ("PENDING", "待成交"), ("PARTIALLY_FILLED", "部分成交"),
              ("FILLED", "全部成交"), ("CANCELLED", "已撤销"), ("REJECTED", "已拒绝")]
    st.table(pd.DataFrame([
        {"状态": f"{code} {name}", "张数": counts.get(code, 0)} for code, name in labels
    ]))

    st.markdown("**成交明细（最近 20 笔）**")
    rows = _rows(
        con,
        "SELECT t.traded_at, t.code, t.side, t.qty, t.price, t.fee,"
        " COALESCE(o.reason, '') AS reason"
        " FROM trades t LEFT JOIN orders o ON o.id = t.order_id"
        " ORDER BY t.traded_at DESC, t.rowid DESC LIMIT 20",
    )
    if not rows:
        st.caption("还没有成交。")
    else:
        st.dataframe(pd.DataFrame([{
            "时间": str(r["traded_at"])[:19],
            "代码": str(r["code"]),
            "名称": names.get(str(r["code"]), ""),
            "方向": "买" if str(r["side"]) == "BUY" else "卖",
            "股数": int(r["qty"]),
            "价格": f"{float(r['price']):,.3f}",
            "费用": f"{float(r['fee'] or 0):,.2f}",
            "原因": str(r["reason"] or ""),
        } for r in rows]), hide_index=True, width="stretch")
        fee = _scalar(con, "SELECT COALESCE(SUM(fee), 0) FROM trades", default=0.0)
        st.caption(f"累计成交费用 {float(fee):,.2f} 元。费用是费用，滑点在账外单独估（10.4）。")


# ---------------------------------------------------------------- 12.9 实时看盘
# （挨着 12.4 放：它画的是同一批持仓，按章号应该在 12.8 之后）
LIVE_REFRESH = "3s"       # 腾讯快照的刷新节奏（12.9）。这是别人的公共服务，3 秒已够看盘
LIVE_TOP = 10             # 候选列前几名：看盘不是选股，多了反而看不出重点


def _live_frame(settings: Settings, con, top: int = LIVE_TOP) -> dict:
    """账本 + 快照拼成一帧。**读库与取数都在这里**，画图和它分开：

    暂停自动刷新时重新显示的正是上一帧，不必为了一张冻结的表再发一次请求。
    这一帧里的价格只活在内存里——不写库、不写 parquet（12.9 与 `data/realtime.py`）。
    """
    acc = _rows(con, "SELECT id, cash, frozen_cash FROM account ORDER BY id LIMIT 1")
    if not acc:
        return {"empty": "账户尚未建立：还没有跑过 `orders` 任务（13 章 16:20）。"}
    account_id = int(acc[0]["id"])
    cash = float(acc[0]["cash"])
    frozen = float(acc[0]["frozen_cash"] or 0.0)
    positions = _rows(
        con,
        "SELECT code, qty, sellable_qty, avg_cost, last_price FROM positions"
        " WHERE account_id = ? AND qty > 0 ORDER BY code",
        (account_id,),
    )
    orders = _rows(
        con,
        "SELECT code, side, qty, price, filled_qty, status FROM orders"
        " WHERE account_id = ? AND status IN ('NEW', 'PENDING', 'PARTIALLY_FILLED')"
        " ORDER BY id",
        (account_id,),
    )
    rank_day = _scalar(con, "SELECT MAX(trade_date) FROM daily_universe")
    cand = [] if not rank_day else _rows(
        con,
        "SELECT code, rank FROM daily_universe WHERE trade_date = ?"
        " AND rank IS NOT NULL ORDER BY rank LIMIT ?",
        (str(rank_day), int(top)),
    )
    codes = ([str(p["code"]) for p in positions] + [str(o["code"]) for o in orders]
             + [str(c["code"]) for c in cand])
    bench_code = str(settings.benchmark.code)
    quotes, errors = fetch(codes, index_codes=[bench_code])

    items = []
    for p in positions:
        code = str(p["code"])
        qty = int(p["qty"])
        cost = float(p["avg_cost"])
        q = quotes.get(code)
        # 拿不到快照就退回账本上次的收盘价：**不许当 0**，否则像是当天清仓了。
        mark = q.mark if q is not None else float(p["last_price"] or 0.0)
        value = mark * qty
        items.append((code, (q.name if q is not None else ""), mark,
                      (None if q is None else q.vs_prev_pct), qty,
                      int(p["sellable_qty"]), cost, value, (mark - cost) * qty))
    market = sum(i[7] for i in items)
    pnl = sum(i[8] for i in items)
    total = cash + market
    hold = [{
        "代码": code, "名称": name,
        "现价": "—" if mark <= 0 else f"{mark:,.3f}",
        "涨跌%": "—" if pct is None else f"{pct:+.2f}",
        "持仓": f"{qty:,}", "可卖": f"{sellable:,}",
        "成本": f"{cost:,.3f}",
        "实时市值": f"{value:,.2f}",
        "浮盈": f"{profit:+,.2f}",
        "盈亏%": "—" if cost <= 0 or mark <= 0 else f"{(mark - cost) / cost * 100:+.2f}",
        "权重": f"{value / total * 100:.2f}%" if total > 0 else "—",
    } for code, name, mark, pct, qty, sellable, cost, value, profit in items]

    deal = []
    for o in orders:
        code = str(o["code"])
        q = quotes.get(code)
        limit = float(o["price"]) if o["price"] is not None else 0.0
        now_px = (q.mark if q is not None else float(_scalar(
            con, "SELECT last_price FROM positions WHERE account_id = ? AND code = ?",
            (account_id, code), default=0.0) or 0.0))
        deal.append({
            "代码": code, "名称": (q.name if q is not None else ""),
            "方向": "买入" if str(o["side"]).upper() == "BUY" else "卖出",
            "委托": f"{int(o['qty']):,}", "已成交": f"{int(o['filled_qty'] or 0):,}",
            "限价": f"{limit:,.3f}",
            "现价": "—" if now_px <= 0 else f"{now_px:,.3f}",
            "现价-限价": ("—" if limit <= 0 or now_px <= 0
                          else f"{(now_px - limit) / limit * 100:+.2f}%"),
            "状态": str(o["status"]),
        })

    pool = []
    for c in cand:
        code = str(c["code"])
        q = quotes.get(code)
        pool.append({
            "名次": int(c["rank"]), "代码": code,
            "名称": (q.name if q is not None else ""),
            "现价": "—" if q is None or q.mark <= 0 else f"{q.mark:,.3f}",
            "涨跌%": "—" if q is None or q.vs_prev_pct is None else f"{q.vs_prev_pct:+.2f}",
            "换手%": "—" if q is None else f"{q.turnover:.2f}",
            "成交额(亿)": "—" if q is None else f"{q.amount / 10000:,.2f}",
            # 涨停/跌停价是**行情的**读数，仅供对照；账本用的是 10.3a 自己的限价。
            "距涨停%": "—" if q is None or q.limit_up is None or q.price <= 0
                        else f"{(q.limit_up - q.price) / q.price * 100:+.2f}",
        })

    bench = quotes.get("sh" + bench_code)      # 指数按 symbol 存（与个股同码时也分得开）
    return {
        "taken": datetime.now(ZoneInfo(settings.clock.timezone)),
        "stamp": latest_stamp(quotes), "cash": cash, "frozen": frozen,
        "market": market, "pnl": pnl, "total": total, "rank_day": rank_day,
        "bench": (settings.benchmark.names.get(bench_code, bench_code),
                  None if bench is None else bench.price,
                  None if bench is None else bench.vs_prev_pct),
        "hold": hold, "deal": deal, "pool": pool, "errors": errors,
    }


def _live_draw(settings: Settings, frame: dict) -> None:
    """一帧的画法。**只读 frame，不取数**，所以暂停时也能原样重画。"""
    if frame.get("empty"):
        st.info(frame["empty"])
        return
    bench_name, bench_price, bench_pct = frame["bench"]
    _metric_row([
        ("实时总资产", f"{frame['total']:,.2f}", None),
        ("持仓浮动盈亏", f"{frame['pnl']:+,.2f}", None),
        ("可用现金", f"{frame['cash']:,.2f}", None),
        (f"{bench_name}",
         "—" if bench_price is None else f"{bench_price:,.2f}",
         None if bench_pct is None else f"{bench_pct:+.2f}%"),
    ])
    stamp = frame["stamp"]
    note = fresh_note(stamp, frame["taken"])
    if note:
        st.warning(f"{note}　看盘时的价格与真实的下一笔成交通常还差一个跳。")
    st.caption(
        f"快照 {('—' if stamp is None else f'{stamp:%Y-%m-%d %H:%M:%S}')}"
        f"　于 {frame['taken']:%H:%M:%S} 取　·　腾讯 qt.gtimg.cn，每 {LIVE_REFRESH.rstrip('s')} 秒一次"
    )

    st.markdown("**当前持仓（实时市值 = 数量 × 现价；停牌按昨收计值）**")
    if not frame["hold"]:
        st.caption("空仓。")
    else:
        st.dataframe(pd.DataFrame(frame["hold"]), hide_index=True, width="stretch")

    st.markdown("**未成交委托（限价与现价的距离）**")
    if not frame["deal"]:
        st.caption("没有未成交的委托。")
    else:
        st.dataframe(pd.DataFrame(frame["deal"]), hide_index=True, width="stretch")

    st.markdown(f"**候选前 {len(frame['pool'])} 名（名次日 {frame['rank_day'] or '—'}）**")
    if not frame["pool"]:
        st.caption("还没有 `daily_universe` 记录（13 章 15:20 的 `screen` 任务）。")
    else:
        st.dataframe(pd.DataFrame(frame["pool"]), hide_index=True, width="stretch")

    for err in frame["errors"]:
        st.warning(err)
    st.caption(
        "**这一页只看不判。**价格与名次来自两条不同的路：这里的价来自腾讯快照，"
        "名次、成交、限价仍全部来自交易所日线（10.3a）。两条源的「前收」在除权日可能不同，"
        "拿实时价去算账本的限价，那一天就与回测对不上了——所以这里不写库、不落盘、不影响任何决策（12.9）。"
    )


@st.fragment(run_every=LIVE_REFRESH)
def _live_board(settings: Settings, con, paused: bool) -> None:
    """3 秒一帧的看板。**用 fragment，不用 `while True` + `st.rerun`**：

    后者会把整页（含侧栏）每 3 秒重算一次，而且停不下来；fragment 只重跑这一块，
    切到别的页面就自然停止（Streamlit 的既定机制，见 `developing-with-streamlit`）。
    """
    if paused:
        last = st.session_state.get("_live_last")
        if last is None:
            st.info("已暂停。取消勾选上面的「暂停自动刷新」即开始每 3 秒取一次快照。")
            return
        _live_draw(settings, last)
        st.caption(f"已暂停：上面是 {last['taken']:%H:%M:%S} 取的那一帧，不是此刻。")
        return
    try:
        frame = _live_frame(settings, con)
    except QuoteError as exc:
        st.error(f"行情通道不通：{exc}")
        st.caption(
            "这是通道问题，不是行情问题：网络或代理恢复后这一格会自己接上（每 3 秒重试一次）。"
            "账本、净值、名次都不受影响——它们本来就不读这个源（12.9）。"
        )
        return
    st.session_state["_live_last"] = frame
    _live_draw(settings, frame)


def page_live(settings: Settings, con, store: ParquetStore) -> None:
    """12.9 实时看盘。**不取数、不判断，只把 `数量 × 现价` 算给人看。**"""
    if con is None:
        return
    st.caption(
        "盘中每 3 秒一帧：持仓的实时市值、未成交委托离现价多远、候选前几名今天在涨还是在跌。"
        "这条通道**不进决策链**——名次、成交、限价仍是收盘后由日线算出来的。"
    )
    paused = st.checkbox("暂停自动刷新", value=False,
                         help="暂停后只显示上一帧，不再请求腾讯接口。收盘后没必要一直刷。")
    _live_board(settings, con, paused)


# ---------------------------------------------------------------- 12.6 交易复盘
def page_review(settings: Settings, con, store: ParquetStore) -> None:
    """12.6。换手分解是唯一能回答"持仓周期该是 20 日还是 30 日"的地方。"""
    if con is None:
        return
    lots = fifo_lots(con)
    if not lots:
        st.info(
            "还没有形成任何「买入 → 卖出」的完整来回。"
            "这里按 FIFO 配对成交流水，部分卖出会拆成多笔（12.6）。"
        )
        return
    names = _name_map(store)

    returns = [l["return"] for l in lots if l["return"] is not None]
    wins = [r for r in returns if r > 0]
    losses = [r for r in returns if r <= 0]
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = sum(losses) / len(losses) if losses else None
    ratio = abs(avg_win / avg_loss) if avg_win is not None and avg_loss else None
    net = sum(l["pnl"] for l in lots)

    _metric_row([
        ("完整来回", f"{len(lots)} 笔", None),
        ("胜率", f"{len(wins) / len(returns):.1%}" if returns else "—", None),
        ("平均盈利 / 亏损",
         "—" if avg_win is None or avg_loss is None else f"{avg_win:+.2%} / {avg_loss:+.2%}", None),
        ("盈亏比", "—" if ratio is None else f"{ratio:.2f}", None),
        ("净盈亏", f"{net:+,.2f} 元", None),
    ])

    st.markdown("**逐笔来回**")
    table = []
    for lot in lots:
        buy = str(lot.get("buy") or "")
        sell = str(lot["date"])
        days = None
        if buy:
            days = (pd.Timestamp(sell) - pd.Timestamp(buy)).days
        table.append({
            "代码": str(lot["code"]),
            "名称": names.get(str(lot["code"]), ""),
            "买入日": buy or "—",
            "卖出日": sell,
            "持有天数": "—" if days is None else days,
            "股数": int(lot["qty"]),
            "成本": f"{float(lot['cost']):,.2f}",
            "卖出所得": f"{float(lot['proceeds']):,.2f}",
            "盈亏": f"{float(lot['pnl']):+,.2f}",
            "收益率": "—" if lot["return"] is None else f"{float(lot['return']):+.2%}",
            "离场原因": str(lot["reason"] or ""),
        })
    st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch")

    st.markdown("**离场分解（按 `orders.reason` 归组）**")
    st.caption(
        "排名下跌 / 强制换仓 / 市场降档 / 除权日 各占多少，决定了下一个该动的参数（7.7.2）。"
        "不分解就只能猜。"
    )
    mix = exit_mix(con)
    st.dataframe(pd.DataFrame([{
        "离场原因": str(m["reason"]),
        "笔数": int(m["count"]),
        "占比": f"{float(m['share']):.0%}",
        "盈亏": f"{float(m['pnl']):+,.2f}",
        "平均收益": "—" if m["mean"] is None else f"{float(m['mean']):+.2%}",
        "胜率": "—" if m["win"] is None else f"{float(m['win']):.0%}",
    } for m in mix]), hide_index=True, width="stretch")

    st.markdown("**被放弃的信号**")
    attempts = _rows(
        con,
        "SELECT rejected_by, COUNT(*) AS n FROM order_attempts"
        " GROUP BY rejected_by ORDER BY n DESC LIMIT 12",
    )
    if not attempts:
        st.caption("没有被拒绝的下单尝试：要么每次都买得进去，要么还没到调仓日。")
    else:
        total = sum(int(r["n"]) for r in attempts)
        st.dataframe(pd.DataFrame([{
            "拒绝原因": str(r["rejected_by"]),
            "次数": int(r["n"]),
            "占比": f"{int(r['n']) / total:.0%}",
        } for r in attempts]), hide_index=True, width="stretch")
        st.caption("某个原因长期占大头，说明那条约束正卡着策略——但要先确认它挡住的是坏票还是好票。")


# ---------------------------------------------------------------- 12.7 成本与执行
def page_cost(settings: Settings, con, store: ParquetStore) -> None:
    """12.7。成本是第一约束，这一页要常驻可见。"""
    if con is None:
        return
    block = cost_block(con, settings)
    if not block.get("ready"):
        st.info("还没有成交流水（或还没有净值记录），成本无从算起。")
        return

    budget = float(settings.cost.round_trip_budget)
    per_trade = block["per_trade"]
    _metric_row([
        ("累计成交", f"{int(block['trades'])} 笔", None),
        ("费用", f"{float(block['fee']):,.2f} 元", None),
        ("滑点（按 %.2f%% 估）" % (float(settings.cost.slippage_rate) * 100),
         f"{float(block['slippage']):,.2f} 元", None),
        ("单笔往返成本率",
         "—" if per_trade is None else f"{float(per_trade):.3%}",
         f"7.9 预算 {budget:.2%}"),
    ])

    st.markdown("**换手（一笔买卖来回算 1 笔）**")
    used = int(block["sells"])
    month = str(pd.Timestamp(_latest_day(con, store) or date.today()))[:7]
    month_trades = int(_scalar(
        con, "SELECT COUNT(*) FROM trades WHERE substr(traded_at, 1, 7) = ?", (month,), default=0))
    cols = st.columns(2)
    cols[0].progress(min(used / TURNOVER_CAP, 1.0), text=f"累计 {used} 笔 / 上限 {TURNOVER_CAP} 笔")
    cols[1].progress(min((month_trades // 2) / TURNOVER_CAP, 1.0),
                     text=f"{month} 当月 {month_trades // 2} 笔 / 上限 {TURNOVER_CAP} 笔")
    st.caption(
        f"标称换手 {TURNOVER_TARGET} 笔，硬约束 {TURNOVER_CAP} 笔（7.9）。"
        "换手不是越低越好：低于标称说明信号没被用上，高于上限说明成本会吃掉全部超额。"
    )

    st.markdown("**年化成本率（三条线，互不相同）**")
    st.caption(
        f"预算目标 {ANNUAL_COST_TARGET:.1%}（50 笔 × 单笔 0.30% 的折算）、"
        f"预算硬线 {ANNUAL_COST_LINE:.1%}、门 8 申报阈值 {ANNUAL_COST_CEILING:.1%}（不可调，20.4）。"
        f"配置里的 `round_trip_budget` 是**单笔往返**的 {budget:.2%}，不是年化——两个口径别混。"
    )
    if not block["annualised"]:
        st.warning(
            f"样本只有 {int(block['days'])} 个自然日（不足 {MIN_ANNUALISE_DAYS} 天），"
            "年化三项一律不填。开张第三天的账户按 250/3 放大，能算出 9% 的成本率，"
            "然后一周之内所有人就学会忽略这个数。"
        )
    else:
        rate = float(block["cost_rate"])
        for label, line, note in (
            ("预算目标", ANNUAL_COST_TARGET, "50 笔 × 单笔 0.30% 的折算"),
            ("预算硬线", ANNUAL_COST_LINE, "越过就要压换手"),
            ("门 8 阈值", ANNUAL_COST_CEILING, "申报阈值，不可调（20.4）"),
        ):
            st.progress(min(rate / line, 1.0), text=f"{label} {line:.1%}　当前 {rate:.2%}　{note}")
        st.caption(
            f"年化换手 {float(block['per_year']):.0f} 笔，按每笔卖单 0.05pp 折算的保本门槛 "
            f"{float(block['breakeven']):.2%}——组合年化低于这个数就是白忙。"
        )

    st.markdown("**最低佣金打底**")
    rate_c = float(settings.cost.commission_rate)
    floor = _rows(
        con,
        "SELECT COUNT(*) AS n, COALESCE(SUM(qty * price), 0) AS amount FROM trades"
        " WHERE qty * price * ? < ?",
        (rate_c, float(settings.cost.commission_min)),
    )
    small = int(floor[0]["n"]) if floor else 0
    if small:
        st.caption(
            f"{small} 笔成交的金额低于 {float(settings.cost.commission_min) / rate_c:,.0f} 元，"
            f"佣金被 {float(settings.cost.commission_min):.0f} 元打底，实际费率高于万三。"
            "单笔金额下限（8.2）就是为了压住这一类。"
        )
    else:
        st.caption("没有触发最低佣金：每笔成交额都足够大。")

    st.markdown("**空仓归因：符合门槛却没买到**")
    since = str((pd.Timestamp(_latest_day(con, store) or date.today()).date()
                 - pd.Timedelta(days=7)))
    skipped = int(_scalar(
        con,
        "SELECT COUNT(*) FROM daily_universe"
        " WHERE trade_date >= ? AND buy_signal = 1 AND ordered = 0",
        (since,), default=0,
    ))
    st.markdown(f"近 7 个交易日（{since} 起）有 **{skipped}** 个买了会符合门槛、最后没买的信号。")
    reasons = _rows(
        con,
        "SELECT skip_reason, COUNT(*) AS n FROM daily_universe"
        " WHERE trade_date >= ? AND skip_reason IS NOT NULL AND skip_reason <> ''"
        " GROUP BY skip_reason ORDER BY n DESC",
        (since,),
    )
    if reasons:
        st.dataframe(pd.DataFrame([{"原因": str(r["skip_reason"]), "只数": int(r["n"])} for r in reasons]),
                     hide_index=True, width="stretch")
    else:
        st.caption("没有任何信号被跳过。")
    st.caption(
        "「若买入的事后 30 日收益」这一栏需要读全量行情（1,294 万行），界面不算——"
        "在每日报告的第八章里算，那里本来就要读价格。"
    )


# ---------------------------------------------------------------- 12.8 策略健康度
def page_health(settings: Settings, con, store: ParquetStore) -> None:
    """12.8。超额必须对着中证500 看（门 3）：只看绝对收益区分不了"策略有效"和"市场普涨"。"""
    if con is None:
        return
    equity = _rows(con, "SELECT trade_date, total_value FROM daily_equity ORDER BY trade_date")
    if len(equity) < 2:
        st.info("净值序列不足两天：算不出超额，也画不出曲线。等 `account` 任务多跑几天（13 章 17:00）。")
        return

    nav = pd.Series(
        [float(r["total_value"]) for r in equity],
        index=pd.Index([str(r["trade_date"]) for r in equity], name="交易日"),
    )

    bench = pd.Series(dtype=float)
    if store.has("index"):
        idx = store.frame("index")
        idx = idx[idx["code"].astype(str) == str(settings.benchmark.code)]
        if not idx.empty:
            bench = pd.Series(
                idx["close"].to_numpy(dtype=float),
                index=pd.Index([str(d)[:10] for d in idx["date"]]),
            )
            bench = bench[~bench.index.duplicated(keep="last")].sort_index()
    aligned = (bench.reindex(bench.index.union(nav.index)).ffill().reindex(nav.index)
               if not bench.empty else pd.Series(dtype=float))

    excess: dict[int, float | None] = {}
    for window in (20, 60, 120):
        if len(nav) <= window or aligned.isna().all():
            excess[window] = None
            continue
        b0 = aligned.iloc[-window - 1]
        b1 = aligned.iloc[-1]
        if pd.isna(b0) or pd.isna(b1) or float(b0) == 0:
            excess[window] = None
            continue
        excess[window] = (nav.iloc[-1] / nav.iloc[-window - 1] - 1) - (float(b1) / float(b0) - 1)

    returns = nav.pct_change().dropna()
    vol = float(returns.std(ddof=1) * (250 ** 0.5)) if len(returns) >= 2 else None
    peak = float(nav.cummax().iloc[-1])
    drawdown = (float(nav.iloc[-1]) / peak - 1) if peak else None

    _metric_row([
        (f"{w} 日超额", "—" if excess[w] is None else f"{excess[w]:+.2%}", None) for w in (20, 60, 120)
    ] + [
        ("实现波动率（年化）", "—" if vol is None else f"{vol:.1%}", None),
        ("当前回撤", "—" if drawdown is None else f"{drawdown:+.2%}", None),
    ])
    st.caption(
        f"超额 = 组合区间收益 − 中证500（{settings.benchmark.code}）区间收益。"
        "净值只有几天时，20/60/120 日超额全是「—」——那是天数不够，不是算错了。"
    )

    st.markdown("**净值与基准（同起点）**")
    frame = pd.DataFrame({"组合（元）": nav})
    if not aligned.isna().all():
        first = float(aligned.dropna().iloc[0])
        if first:
            frame[f"中证500（折算）"] = aligned / first * float(nav.iloc[0])
    st.line_chart(frame, height=280)

    st.markdown("**持仓排名质量与环境档位**")
    day = str(nav.index[-1])
    ranks = [int(r["rank"]) for r in _rows(
        con, "SELECT rank FROM daily_universe WHERE trade_date = ? AND rank IS NOT NULL", (day,))]
    pos_ranks = [int(r["rank"]) for r in _rows(
        con,
        "SELECT u.rank AS rank FROM positions p JOIN daily_universe u"
        " ON u.code = p.code AND u.trade_date = ? WHERE p.qty > 0 AND u.rank IS NOT NULL",
        (day,),
    )]
    median = sorted(pos_ranks)[len(pos_ranks) // 2] if pos_ranks else None
    regime = _scalar(con, "SELECT detail FROM task_runs WHERE task = 'regime'"
                          " ORDER BY trade_date DESC LIMIT 1")
    _metric_row([
        ("持仓中位排名", "—" if median is None else f"{median} 名", None),
        ("全市场有名次", f"{len(ranks):,} 只", None),
        ("回撤降档", "启用" if settings.risk.drawdown_enabled else "关闭（8.5.3）", None),
        ("AI 影子期", "启用" if settings.ai.enabled else "未启用", None),
    ])
    if regime:
        st.caption(f"最近一次环境判定：{regime}")
    st.caption(
        "回撤降档默认关闭：8.5.3 实测它会把路径锁死在 0.19% / 3.81% / −67.31%。"
        "它是暴露开关，不是回撤方案。"
    )

    st.markdown("**换手月度趋势**")
    months = _rows(
        con,
        "SELECT substr(traded_at, 1, 7) AS m, COUNT(*) AS n FROM trades GROUP BY m ORDER BY m",
    )
    if not months:
        st.caption("还没有成交。")
    else:
        series = pd.Series(
            [int(r["n"]) // 2 for r in months],
            index=pd.Index([str(r["m"]) for r in months], name="月份"),
            name="换手笔数",
        )
        st.bar_chart(series, height=200)
        st.caption(f"上限 {TURNOVER_CAP} 笔 / 年。月度看趋势，累计看余量——两者都要看。")


# ---------------------------------------------------------------- 兜底
def page_pending(name: str) -> None:
    """侧栏里出现了没有实现的页面名。**宁可说没有，也不要画一张空表。**"""
    st.subheader(name)
    st.info("这个页面还没有定义。")


# ---------------------------------------------------------------- 外壳
def main() -> None:
    # 必须是第一个 Streamlit 调用，所以放在这里而不是模块顶层：
    # 顶层先 import 再 set_page_config 在 st.cache_resource 装饰后可能已经晚了一步。
    st.set_page_config(page_title="AQuantAI 2.0", layout="wide")

    settings, error = _boot()

    st.markdown(
        '<style>html, body, [class*="st-"] {font-family: "Microsoft YaHei", "PingFang SC", '
        '"Noto Sans CJK SC", sans-serif;}</style>',
        unsafe_allow_html=True,
    )

    with st.sidebar:
        st.title("AQuantAI 2.0")
        st.caption("A 股多因子 · 5 万元 · 中文监控")
        page = st.radio("页面", NAV, label_visibility="collapsed")
        st.divider()
        if settings is not None:
            st.caption(
                f"配置 v{settings.version}　持仓 {settings.risk.max_holdings} 只\n\n"
                f"AI：{'启用' if settings.ai.enabled else '关闭'}\n\n"
                f"回撤降档：{'启用' if settings.risk.drawdown_enabled else '关闭'}"
            )
        st.caption("只读界面：只能看，不能下单（2.3 两进程模型）。")

    if settings is None:
        st.error("配置加载失败，界面无法继续。")
        st.code(error or "", language=None)
        st.stop()

    con, con_error = _connect(str(settings.paths.database))
    store = _store(str(settings.paths.raw_cache or settings.paths.data_store))

    if con_error:
        st.warning(con_error)

    st.title(page)
    if page == "首页":
        page_home(settings, con, store)
    elif page == "系统状态":
        page_status(settings, con, store)
    elif page == "数据概览":
        page_data(settings, con, store)
    elif page == "任务调度":
        page_tasks(settings, con, store)
    elif page == "风控中心":
        page_risk(settings, con, store)
    elif page == "股票选股":
        page_screen(settings, con, store)
    elif page == "AI 分析":
        page_ai(settings, con, store)
    elif page == "模拟交易":
        page_sim(settings, con, store)
    elif page == "实时看盘":
        page_live(settings, con, store)
    elif page == "交易复盘":
        page_review(settings, con, store)
    elif page == "成本与执行看板":
        page_cost(settings, con, store)
    elif page == "策略健康度":
        page_health(settings, con, store)
    else:
        page_pending(page)


main()
