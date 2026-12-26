# Copyright https://aquantai.hongsu.top/

"""AQuantAI 2.0 启动入口。

第一阶段验收的第一条是"程序能够启动"。这句话听起来像废话，但它对应一串**真实会
失败**的检查：配置缺一项、目录不可写、库结构版本比代码新、缓存文件缺列、
时区数据没装、AI 层没关。这些错误如果在盘前 9:25 第一次暴露，代价是一整天。

所以 `python main.py` 什么都不交易，只把这几项全部查一遍并打印，任何一项失败就
以非零码退出——这样 `main.py && 定时任务` 这种串联才有意义，而不是"脚本跑完了
但什么都没准备好"。

其中"股票池""财务""因子"三项不是启动条件，状态写作"待建"：库结构早就绪，但没跑过
`--build-universe` / `--load-fundamentals` / `--factors` 时它们就是空的。让它们出现在
报告里，是为了让第一阶段剩下的两条验收与第二阶段整条验收**能被一条命令查出来**，
而不是靠记忆。

交易主循环在第四阶段（回测）与第五阶段（实盘）接进来，届时 `--mode backtest`
会复用同一个 RunContext（2.2：回测与实盘用同一套链路，只有时钟和数据源不同）。

用法：
    python main.py                 启动自检（默认）
    python main.py --check         同上，写明意图更好读
    python main.py --deep          额外把行情读进内存，核对最新交易日与滞后天数
    python main.py --json          输出 JSON，便于脚本判断
    python main.py --config x.yaml 指定配置文件

    python main.py --build-universe                     重建最近 250 个交易日的股票池
    python main.py --build-universe --days 60           只重建最近 60 个交易日
    python main.py --build-universe --start 2025-01-01 --end 2025-12-31   指定区间
    python main.py --load-fundamentals                  财务快照写进 fundamental_pit

    python main.py --factors                            按日算因子与候选名单（11.11）
    python main.py --factors --start 2010-01-01 --end 2025-12-31          全量回填
    python main.py --leak-check                         因子泄漏自检（7.4.3 第 5 条）

    python main.py --trade                              推进最近 1 个交易日的模拟交易
    python main.py --trade --start 2025-12-30 --end 2025-12-31  连续推进两天（T 日下单、T+1 开盘成交）
    python main.py --trade --days 5                     推进最近 5 个交易日
    python main.py --trade --dry-run                    只算不写库
    python main.py --reconcile                          账户/持仓与成交流水对账

    python main.py --tasks                              今天的任务表（第十三章）
    python main.py --schedule --once                    跑最近一天然后退出
    python main.py --schedule --start 2025-12-01 --end 2025-12-31   按表回放一个月
    python main.py --schedule                           常驻：每天 08:30 起按表执行
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import time
import unicodedata
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from core.clock import Clock
from core.data_portal import DataPortal, DataPortalError
from core.scheduler import TASKS, Scheduler, SchedulerLocked
from core.settings import Settings, SettingsError, load_settings
from data.cache import TABLE_FILES, CacheError, ParquetStore, caliber_report
from database.db import Database, DatabaseError
from database.repository import Repository
from strategy import engine
from strategy.universe import ScreenRules, build_universe_history
from trading import account as trading_account
from trading import engine as trading_engine

APP_NAME = "AQuantAI 2.0"
# 第一阶段缺了这三张表就什么都做不了：行情、股票池、基准。
REQUIRED_FOR_START = ("prices", "universe", "index")
# 实盘行情滞后超过这个自然日数就提示——A 股一周 5 个交易日，10 天已跨两个周末。
STALE_DAYS = 10
# 重建股票池时每段的交易日数。段内一次读入行情，段间互不影响。
CHUNK_DAYS = 250


@dataclass
class Check:
    name: str
    status: str          # 通过 / 失败 / 关闭
    detail: str

    @property
    def failed(self) -> bool:
        return self.status == "失败"


# ---------------------------------------------------------------- 单项检查
def _config(settings_path) -> tuple[str, Settings]:
    settings = load_settings(settings_path)
    detail = f"{settings.source.name} 版本 {settings.version}（{settings.source.parent}）"
    return detail, settings


def _dirs(settings: Settings) -> tuple[str, None]:
    settings.paths.ensure_dirs()
    # 只有"建得出来"不够，还得"写得进去"——被只读挂载或权限策略挡住时，
    # mkdir(exist_ok=True) 会安静地成功。
    probe = settings.paths.logs / ".write_probe"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink()
    return f"{settings.paths.root} 下 4 个目录就绪且可写", None


def _database(settings: Settings) -> tuple[str, Database]:
    db = Database.open(settings.paths.database)
    try:
        counts = db.summary()
        detail = (
            f"{db.path.name} 结构 v{db.schema_version}，{len(counts)} 张表"
            f"（账户 {counts.get('account', 0)} 条 / 订单 {counts.get('orders', 0)} 条）"
        )
    except BaseException:
        db.close()
        raise
    return detail, db


def _cache(settings: Settings) -> tuple[str, ParquetStore]:
    store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
    rows = store.scan()
    if not rows:
        raise CacheError(f"{store.dir} 下没有任何表；先跑数据入库（6.1）")

    absent = [name for name in REQUIRED_FOR_START if not store.has(name)]
    if absent:
        raise CacheError(f"缺必需的缓存表 {absent}；目录 {store.dir}")

    broken = [f"{r['table']} 缺列 {r['missing']}" for r in rows if r["missing"]]
    if broken:
        # 缺列要在**读之前**报错，否则 KeyError 会出现在一个完全无关的模块里。
        raise CacheError("；".join(broken))

    total_rows = sum(int(r["rows"]) for r in rows)
    total_mb = sum(float(r["mb"]) for r in rows)
    detail = f"{len(rows)} 张表 / {total_rows:,} 行 / {total_mb:,.1f} MB（{store.dir.name}）"
    optional = [name for name in TABLE_FILES if not store.has(name)]
    if optional:
        detail += f"；未取到 {optional}"
    return detail, store


def _caliber_check(store: ParquetStore | None) -> Check:
    """行情四列是不是一个口径（6.1.1 第 5 条）。

    这一项是 2026-11-14 加上的，起因不是洁癖：2026 段的 `open` 停在复权价、`prev_close_raw`
    是原始价，执行层把 **228 张买单（86%）判成"开盘涨停"**，208 天回放照常收尾，现金常年 30%，
    没有一项检查说过话。判据必须是"同一根 bar 里 high ≥ max(open, close)、low ≤ min(open, close)"，
    因为这种错会让 high 落在大面积低于 close 的位置——而"看着像"的判据（比如因子中位数）在两段
    各自自洽时是看不出来的。
    """
    if store is None or not store.has("prices"):
        return Check("行情口径", "待建", "缓存不可用，无法体检 prices（6.1.1）")
    try:
        stats = caliber_report(store.table_path("prices"))
    except CacheError as exc:
        return Check("行情口径", "失败", str(exc))
    detail = (f"最近 {stats['days']} 个交易日 {stats['rows']:,} 行："
              f"open/close 中位 {stats['ratio']:.4f}，"
              f"high/low 越界 {stats['bad']:,} 行（{stats['bad_share']:.3%}）；"
              f"历史 {stats['years']} 年抽 {stats['probe_rows']:,} 行，"
              f"越界 {stats['probe_bad_share']:.3%}")
    if stats["bad_share"] > 0.005 or stats["probe_bad_share"] > 0.005 \
            or not 0.75 <= stats["ratio"] <= 1.33:
        return Check("行情口径", "失败",
                     detail + "；四列不同口径。修法："
                     "python tools/repair_price_caliber.py --source backup --apply")
    return Check("行情口径", "通过", detail)


def _clock(settings: Settings) -> tuple[str, Clock]:
    clock = Clock.live(
        tz=settings.clock.timezone,
        close_time=settings.clock.close_time,
        open_time=settings.clock.open_time,
    )
    now = clock.now()
    state = "已收盘" if clock.is_after_close() else "盘前/盘中"
    return f"{now:%Y-%m-%d %H:%M:%S %z} {settings.clock.timezone}，{state}", clock


def _portal(
    settings: Settings,
    store: ParquetStore | None,
    db: Database | None,
    clock: Clock | None,
    deep: bool,
) -> tuple[str, DataPortal]:
    store = store or ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
    portal = DataPortal(
        store,
        con=db.conn if db is not None else None,
        benchmark_code=settings.benchmark.code,
        tz=settings.clock.timezone,
    )
    now = clock.now() if clock is not None else datetime.now(ZoneInfo(settings.clock.timezone))

    # 只读股票池：六张表里它最小（几千行），又恰好把"as-of 能走通"这件事走完整。
    pool = portal.universe(as_of=now)
    if pool.empty:
        raise DataPortalError(
            f"as-of={now:%Y-%m-%d} 的股票池为空：universe 表的 list_date 可能全在未来"
        )
    detail = f"as_of={now:%Y-%m-%d} 股票池 {len(pool):,} 只（含已退市，6.6）"

    if deep:
        # 把 308 MB 的 prices 读进来，只为回答"数据到哪天"。--check 默认不做。
        days = portal.trading_days(as_of=now)
        if not days:
            raise DataPortalError("行情与指数都没有可用交易日")
        latest = days[-1]
        lag = (now.date() - latest).days
        detail += f"；行情 {days[0]} ~ {latest}，{len(days):,} 个交易日"
        if lag > STALE_DAYS:
            # 不判失败：第一阶段用的是第零阶段的存量缓存，本来就截止到 2025 年底。
            # 但必须印出来，否则"用三年前的行情算今天的信号"是无声的。
            detail += f"（滞后 {lag} 天，实盘前必须更新）"
    return detail, portal


def _ai(settings: Settings) -> str:
    if not settings.ai.enabled:
        return "ai.enabled=false，整层不参与任何流程（5.0）"
    return f"ai.enabled=true，provider={settings.ai.provider}，Key 已从环境变量读到"


# ---------------------------------------------------------------- 阶段产物
# 这两项不是"能不能启动"的一部分：股票池没建，程序照样启动，只是选不出票。
# 所以它们是"待建"而不是"失败"——但必须出现，否则验收清单里这两条永远是口头承诺。
def _pool_check(db: Database | None) -> Check:
    if db is None:
        return Check("股票池", "待建", "数据库不可用，无法确认 universe_history（11.9）")
    try:
        row = db.conn.execute(
            "SELECT COUNT(DISTINCT trade_date) AS days, COUNT(*) AS rows_,"
            " MIN(trade_date) AS first, MAX(trade_date) AS last FROM universe_history"
        ).fetchone()
    except (DatabaseError, sqlite3.Error) as exc:
        return Check("股票池", "待建", f"universe_history 不可查：{exc}")
    if not row["days"]:
        return Check("股票池", "待建", "universe_history 为空；运行 python main.py --build-universe")
    return Check(
        "股票池",
        "通过",
        f"universe_history {row['days']:,} 个交易日 / {row['rows_']:,} 行"
        f"（{row['first']} ~ {row['last']}）",
    )


def _fundamental_check(db: Database | None) -> Check:
    if db is None:
        return Check("财务", "待建", "数据库不可用，无法确认 fundamental_pit（11.13）")
    try:
        row = db.conn.execute(
            "SELECT COUNT(*) AS rows_, COUNT(DISTINCT code) AS codes,"
            " MAX(ann_date) AS last FROM fundamental_pit"
        ).fetchone()
    except (DatabaseError, sqlite3.Error) as exc:
        return Check("财务", "待建", f"fundamental_pit 不可查：{exc}")
    if not row["rows_"]:
        return Check("财务", "待建", "fundamental_pit 为空；运行 python main.py --load-fundamentals")
    return Check(
        "财务",
        "通过",
        f"fundamental_pit {row['rows_']:,} 行 / {row['codes']:,} 只，最新公告日 {row['last']}",
    )


def _factor_check(db: Database | None) -> Check:
    if db is None:
        return Check("因子", "待建", "数据库不可用，无法确认 daily_universe（11.11）")
    try:
        row = db.conn.execute(
            "SELECT COUNT(DISTINCT trade_date) AS days, COUNT(*) AS rows_,"
            " SUM(CASE WHEN rank IS NULL THEN 1 ELSE 0 END) AS unranked,"
            " MIN(trade_date) AS first, MAX(trade_date) AS last FROM daily_universe"
        ).fetchone()
    except (DatabaseError, sqlite3.Error) as exc:
        return Check("因子", "待建", f"daily_universe 不可查：{exc}")
    if not row["days"]:
        return Check("因子", "待建", "daily_universe 为空；运行 python main.py --factors")
    unranked = int(row["unranked"] or 0)
    return Check(
        "因子",
        "通过",
        f"daily_universe {row['days']:,} 个交易日 / {row['rows_']:,} 行"
        f"（{row['first']} ~ {row['last']}，{unranked:,} 行无名次）",
    )


# ---------------------------------------------------------------- 股票池（11.9）
def _pick_days(portal: DataPortal, clock: Clock, args) -> list:
    """要重建哪几天。`--start/--end` 优先，否则取最近 `--days` 个交易日。"""
    as_of = args.end or clock.now()
    if args.start or args.end:
        days = portal.trading_days(args.start, args.end, as_of=as_of)
    else:
        days = portal.trading_days(as_of=as_of)
        days = days[-max(1, args.days):]
    if not days:
        raise DataPortalError(
            f"{args.start or '最早'} ~ {args.end or '最新'} 之间没有交易日；先确认行情已入库"
        )
    return days


def _pool_stats(db: Database, first, last) -> list[dict]:
    return [
        dict(r)
        for r in db.conn.execute(
            "SELECT trade_date, COUNT(*) AS rows_, SUM(in_universe) AS in_pool,"
            " SUM(is_listed) AS listed_, SUM(is_suspended) AS suspended_"
            " FROM universe_history WHERE trade_date BETWEEN ? AND ?"
            " GROUP BY trade_date ORDER BY trade_date",
            (str(first), str(last)),
        ).fetchall()
    ]


def build_universe(args) -> int:
    """`--build-universe`：按日生成股票池并落库（11.9）。

    这是第一阶段验收里"`universe_history` 能按日生成股票池"那条的落地方式。
    它写库，所以只能在 `main.py` 这一侧跑（2.3 两进程模型），`app.py` 永远是只读的。
    """
    settings = load_settings(args.config)
    settings.paths.ensure_dirs()
    db = Database.open(settings.paths.database)
    try:
        repo = Repository(db)
        store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
        clock = Clock.live(
            tz=settings.clock.timezone,
            close_time=settings.clock.close_time,
            open_time=settings.clock.open_time,
        )
        portal = DataPortal(
            store,
            con=db.conn,
            benchmark_code=settings.benchmark.code,
            tz=settings.clock.timezone,
        )
        rules = ScreenRules.from_settings(settings)
        days = _pick_days(portal, clock, args)

        print(f"重建股票池 {days[0]} ~ {days[-1]}，{len(days)} 个交易日")
        print(
            f"  规则：板块 {'/'.join(rules.boards)}，上市 ≥{rules.min_listed_days} 天，"
            f"{rules.amount_window} 日均额 ≥{rules.min_amount_20d:,.0f} 万，"
            f"价格 {rules.price_min}~{rules.price_max}"
        )

        # 分段重建：一次读一整段窗口的行情。十年 1,294 万行全塞进内存要 1 GB 以上，
        # 分段后每段只有十几万行，段与段之间互不影响（滚动窗口只看前 120 天）。
        chunks = [days[i:i + CHUNK_DAYS] for i in range(0, len(days), CHUNK_DAYS)]
        started = time.perf_counter()
        written = 0
        for index, chunk in enumerate(chunks, start=1):
            if len(chunks) > 1:
                print(f"[{index}/{len(chunks)}] {chunk[0]} ~ {chunk[-1]}")

            def tick(done: int, total: int, day) -> None:
                if done % 20 == 0 or done == total:
                    elapsed = time.perf_counter() - started
                    print(f"  {done:>5}/{total}  {day:%Y-%m-%d}  {elapsed:>6.1f}s")

            written += build_universe_history(portal, repo, chunk, rules, progress=tick)
    finally:
        db.close()

    elapsed = time.perf_counter() - started
    return _report_pool(settings, written, days[0], days[-1], elapsed)


def _report_pool(settings: Settings, written: int, first, last, elapsed: float) -> int:
    """把刚写进去的结果读回来核对——写进去不等于写对了。"""
    db = Database.open(settings.paths.database)
    try:
        rows = _pool_stats(db, first, last)
        null_sw1 = db.conn.execute(
            "SELECT COUNT(*) AS n FROM universe_history WHERE trade_date BETWEEN ? AND ?"
            " AND sw1 IS NULL",
            (str(first), str(last)),
        ).fetchone()["n"]
        recent = db.conn.execute(
            "SELECT code, in_universe, is_suspended FROM universe_history"
            " WHERE trade_date = ? AND in_universe = 1 ORDER BY code LIMIT 8",
            (str(last),),
        ).fetchall()
        first_active = db.conn.execute(
            "SELECT MIN(trade_date) AS d FROM universe_history"
            " WHERE in_universe = 1 AND trade_date BETWEEN ? AND ?",
            (str(first), str(last)),
        ).fetchone()["d"]
    finally:
        db.close()

    print("-" * 72)
    print(f"完成：写入 {written:,} 行 / {len(rows)} 个交易日，用时 {elapsed:.1f}s")
    if rows:
        sizes = [int(r["in_pool"] or 0) for r in rows]
        print(
            f"每日入选：平均 {sum(sizes) / len(sizes):,.0f} 只，"
            f"最少 {min(sizes):,}，最多 {max(sizes):,}（{last} 为 {sizes[-1]:,}）"
        )
        print(f"每日登记：{int(rows[-1]['rows_'] or 0):,} 行（含已退市与停牌）")
    if null_sw1:
        print(
            f"提醒：{null_sw1:,} 行 sw1 为空——行业快照（11.10）还没导入，"
            "集中度约束在第二阶段才会真正生效"
        )
    if first_active and str(first_active) > str(first):
        # 20 日均额是滚动窗口，数据开头那 19 个交易日凑不满，入选必然为 0。
        # 这是冷启动，不是 bug；但回测起点落在这一段会得到"全市场空仓"。
        print(
            f"提醒：{first} ~ {first_active} 之间入选为 0——20 日均额窗口需要 20 个交易日"
            "的历史。回测起点不要落在这一段"
        )
    if recent:
        print(f"{last} 入选前几只：{'、'.join(r['code'] for r in recent)}")
    print("-" * 72)
    return 0


# ---------------------------------------------------------------- 财务时点（11.13）
def load_fundamentals(args) -> int:
    """`--load-fundamentals`：把 `fundamentals.parquet` 写进 `fundamental_pit`。

    这张表是 11.13 的审计副本：主键含 `ann_date`，同一报告期的首发与更正并存，
    所以"当时能看到哪一版"可以复现。**它不是**数据入口——`DataPortal.fundamentals()`
    才是；这里只负责把快照落进库，供第二阶段因子引擎按 as-of 取数。
    """
    settings = load_settings(args.config)
    settings.paths.ensure_dirs()
    store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
    if not store.has("fundamentals"):
        raise CacheError(f"{store.dir} 下没有 fundamentals.parquet")

    frame = store.frame("fundamentals")
    db = Database.open(settings.paths.database)
    try:
        repo = Repository(db)
        source = store.table_path("fundamentals").name
        written = repo.load_fundamental_pit(frame, source=source)
        total = db.row_count("fundamental_pit")
        restated = db.conn.execute(
            "SELECT COUNT(*) AS n FROM fundamental_pit WHERE is_restated = 1"
        ).fetchone()["n"]
        codes = db.conn.execute(
            "SELECT COUNT(DISTINCT code) AS n, COUNT(DISTINCT stat_date) AS periods,"
            " MIN(ann_date) AS first, MAX(ann_date) AS last FROM fundamental_pit"
        ).fetchone()
        # 用最近一次公告日做一次真查询——建表成功不等于查得对。
        sample_day = codes["last"]
        latest = db.conn.execute(
            "SELECT COUNT(*) AS n FROM fundamental_pit WHERE ann_date = ?", (sample_day,)
        ).fetchone()["n"]
    finally:
        db.close()

    print(f"写入 fundamental_pit：{written:,} 行（表内共 {total:,} 行），来源 {source}")
    print(
        f"  覆盖 {codes['n']:,} 只股票 / {codes['periods']:,} 个报告期，"
        f"公告日 {codes['first']} ~ {codes['last']}"
    )
    print(f"  其中重述（is_restated=1）{restated:,} 行")
    if restated == 0:
        # 这条必须印出来：库结构支持多版本，但当前数据源只给了一版。
        print(
            "  提醒：源端每个报告期只有一条公告记录，所以重述机制没有被真正用到。"
            "11.13 的 as-of 对齐逻辑是对的，但换数据源之前拿不到\"更正前后\"的实证"
        )
    print(f"  抽查 ann_date={sample_day}：{latest:,} 条")
    return 0


# ---------------------------------------------------------------- 因子引擎（7.4 / 11.11）
def build_factors(args) -> int:
    """`--factors`：按日算因子、排名、候选名单并落库。

    第二阶段验收里"单日因子计算耗时 < 60 秒"说的是**日常任务**那条路
    （`engine.compute_day`，每天 15:20 只算一天），不是回填。所以这里先用
    `compute_day` 抽三天各量一次，再跑批量回填——两个数都必须印出来，
    否则"回填速度"会被当成"日常速度"。
    """
    settings = load_settings(args.config)
    settings.paths.ensure_dirs()
    db = Database.open(settings.paths.database)
    timings: list[tuple[str, float, int]] = []
    try:
        repo = Repository(db)
        store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
        clock = Clock.live(
            tz=settings.clock.timezone,
            close_time=settings.clock.close_time,
            open_time=settings.clock.open_time,
        )
        portal = DataPortal(
            store,
            con=db.conn,
            benchmark_code=settings.benchmark.code,
            tz=settings.clock.timezone,
        )
        days = _pick_days(portal, clock, args)

        print(f"计算因子 {days[0]} ~ {days[-1]}，{len(days)} 个交易日")
        print(
            f"  合成：{' + '.join(f'{k}:{v:g}' for k, v in settings.strategy.factor_weights.items())}"
            f"（方向 {settings.strategy.factor_sign}），"
            f"winsor {settings.strategy.winsor}，"
            f"MOM {settings.strategy.mom_window}日/跳过{settings.strategy.mom_skip}"
        )

        # 抽三天量单日耗时。首、中、尾各一天：首日在冷启动附近，尾日股票最多。
        probe = sorted({days[0], days[len(days) // 2], days[-1]})
        for day in probe:
            started_probe = time.perf_counter()
            result = engine.compute_day(portal, day, settings)
            timings.append((str(day), time.perf_counter() - started_probe, len(result.frame)))
        for day, seconds, rows in timings:
            print(f"  单日 {day}：{seconds:>5.2f}s，{rows:,} 只入排名")

        started = time.perf_counter()
        last_tick = [0.0]

        def tick(done: int, total: int, result) -> None:
            if done % 20 == 0 or done == total:
                elapsed = time.perf_counter() - started
                last_tick[0] = elapsed
                print(f"  {done:>5}/{total}  {result.trade_date:%Y-%m-%d}  {elapsed:>6.1f}s")

        summary = engine.build_daily_universe(portal, repo, days, settings, progress=tick)
    finally:
        db.close()

    elapsed = time.perf_counter() - started
    return _report_factors(settings, summary, days[0], days[-1], elapsed, timings)


def _report_factors(settings: Settings, summary: dict, first, last, elapsed: float,
                    timings: list[tuple[str, float, int]]) -> int:
    """把刚写进去的结果读回来核对。写进去不等于写对了（第一阶段就吃过一次亏）。"""
    db = Database.open(settings.paths.database)
    try:
        span = db.conn.execute(
            "SELECT COUNT(DISTINCT trade_date) AS days, COUNT(*) AS rows_,"
            " SUM(CASE WHEN rank IS NULL THEN 1 ELSE 0 END) AS unranked,"
            " SUM(in_candidates) AS candidates,"
            " MIN(rank) AS best, MAX(rank) AS worst"
            " FROM daily_universe WHERE trade_date BETWEEN ? AND ?",
            (str(first), str(last)),
        ).fetchone()
        top = db.conn.execute(
            "SELECT code, score, mom_pct, liq_pct, rank FROM daily_universe"
            " WHERE trade_date = ? AND rank IS NOT NULL ORDER BY rank LIMIT 8",
            (str(last),),
        ).fetchall()
        # 名次覆盖率的低点：哪一天能排名的股票最少。它比均值有用——均值被 2015 年
        # 那种四千只的月份拉高，低点才说明"哪一段数据其实不够用"。
        worst_day = db.conn.execute(
            "SELECT trade_date, COUNT(*) AS n FROM daily_universe"
            " WHERE trade_date BETWEEN ? AND ? AND rank IS NOT NULL"
            " GROUP BY trade_date ORDER BY n LIMIT 1",
            (str(first), str(last)),
        ).fetchone()
    finally:
        db.close()

    days = int(span["days"] or 0)
    rows = int(span["rows_"] or 0)
    computed = int(summary.get("days") or days)        # 算过的天数
    # 算过但没写出行的天数 = 那天池子是空的（2010 年初 20 日均额凑不满）。它不是失败，
    # 但必须和"行丢了"分开数，否则真正的丢失会被当成冷启动。
    written_days = summary.get("rows_written_days")
    filled = int(written_days) if written_days is not None else days
    empty = computed - filled
    print("-" * 72)
    print(f"完成：写入 {summary['written']:,} 行 / {days:,} 个交易日，用时 {elapsed:.1f}s"
          f"（{elapsed / max(computed, 1):.2f}s/日，回填速度，不是日常速度）")
    if filled != days:
        # 有行可写的天数 ≠ 库里的天数：行在未提交事务里随连接关闭一起回滚了。
        # 这种错在日志里只表现为"行数少一点"，必须显式报。
        print(f"  异常：{filled:,} 天算出了行，库里只有 {days:,} 天——"
              f"{filled - days:,} 天没落盘（查 build_daily_universe 的提交点）")
    if empty:
        print(f"  池子为空 {empty:,} 天（没有一行可写；20 日均额窗口凑不满的冷启动）")
    if days:
        print(f"  日均：入池 {summary['pool'] / computed:,.0f} 只"
              f"，负债率剔除 {summary['dropped_debt'] / computed:,.1f}"
              f"，净资产剔除 {summary['dropped_bps'] / computed:,.1f}"
              f"，财报缺字段剔除 {summary.get('dropped_unknown', 0) / computed:,.1f}"
              f"，有名次 {summary['ranked'] / computed:,.0f}"
              f"，候选 {summary['candidates'] / computed:,.1f}")
        print(f"  全区间候选 {int(span['candidates'] or 0):,} 行，"
              f"名次 {int(span['best'] or 0)} ~ {int(span['worst'] or 0)}，"
              f"无名次 {int(span['unranked'] or 0):,} 行"
              f"（{int(span['unranked'] or 0) / max(rows, 1):.2%}）")
        # 财报覆盖率单独报一行。`dropped_debt = 0` 有两种可能：真的没人超标，
        # 或者一份财报都没读到——2026 年那次整年回放就是后者，日志里一个字都没提。
        cover = float(summary.get("fund_cover", 1.0))
        if cover < 0.999:
            print(f"  财报覆盖 {cover:.1%}：7.4.3 / 7.4.4 只对这部分标的生效过"
                  + ("（一份都没读到，已按天跳过，不出名单）" if cover == 0 else "，缺席的那些是没筛过就放行的"))
    if worst_day is not None:
        print(f"  名次最薄的一天：{worst_day['trade_date']}，仅 {int(worst_day['n']):,} 只有名次")
    if summary["skipped"]:
        reasons = {}
        for _, reason in summary["skipped"]:
            reasons[reason] = reasons.get(reason, 0) + 1
        print(f"  跳过 {len(summary['skipped'])} 天：" +
              "；".join(f"{k} {v} 天" for k, v in reasons.items()))
        for day, reason in summary["skipped"][:3]:
            print(f"    {day:%Y-%m-%d}  {reason}")
    if summary["width_warned"]:
        warned = summary["width_warned"]
        print(f"提醒：{len(warned)} 天的入池数低于前 20 日均值的 90%（13.4 判定为数据缺失）")
        for day, count, base in warned[:5]:
            print(f"    {day:%Y-%m-%d}  入池 {count:,} 只，20 日均值 {base:,.0f}")
    if top:
        print(f"{last} 候选名单前 {len(top)} 名：")
        for row in top:
            print(f"    #{int(row['rank']):<4} {row['code']}  得分 {row['score']:.4f}"
                  f"  MOM 分位 {row['mom_pct']:.3f}  LIQ 分位 {row['liq_pct']:.3f}")
    if timings:
        slowest = max(timings, key=lambda t: t[1])
        verdict = "达标" if slowest[1] < 60 else "不达标"
        print(f"  单日耗时（compute_day，日常任务口径）：最慢 {slowest[0]} {slowest[1]:.2f}s，"
              f"验收线 60s → {verdict}")
    print("-" * 72)
    return 0


def leak_check(args) -> int:
    """7.4.3 第 5 条：随机抽 N 个 (股票, 交易日)，确认取到的财报公告日全部 ≤ 该日。

    这条检查不是可选项。质量因子一旦泄漏，回测收益会凭空多出 3～5 个百分点，
    而这个错误在代码 review 里几乎看不出来——只能靠把当时看到的那份财报的
    `ann_date` 打印出来，人对一遍。

    抽样方式：先随机取 N 个交易日，再在每个交易日里随机取一个有排名的股票。
    不用 `ORDER BY RANDOM()`——那要扫一千多万行，而且它给出的样本会让同一天的
    股票挤成一堆，测不出"跨时间"的泄漏。
    """
    settings = load_settings(args.config)
    db = Database.open(settings.paths.database)
    samples: list[tuple[str, str]] = []
    evidence = []
    try:
        all_days = [r[0] for r in db.conn.execute(
            "SELECT DISTINCT trade_date FROM daily_universe ORDER BY trade_date"
        ).fetchall()]
        if not all_days:
            print("daily_universe 为空，先跑 python main.py --factors")
            return 1
        rng = random.Random(args.seed)
        picked = rng.sample(all_days, min(args.samples, len(all_days)))
        for day in picked:
            total = db.conn.execute(
                "SELECT COUNT(*) FROM daily_universe WHERE trade_date = ? AND rank IS NOT NULL",
                (day,),
            ).fetchone()[0]
            if not total:
                continue
            offset = rng.randrange(int(total))
            row = db.conn.execute(
                "SELECT code FROM daily_universe WHERE trade_date = ? AND rank IS NOT NULL"
                " ORDER BY rank LIMIT 1 OFFSET ?", (day, offset)
            ).fetchone()
            samples.append((row[0], day))

        # 取数走 DataPortal 的 as-of 通道，而不是直接查库：泄漏要能在"程序实际走的
        # 那条路上"被证明没有发生，查库查得再对也不能替它作证。财务要走
        # `fundamental_pit`，所以这里必须把库连接交给门户——没有连接时
        # `fundamental_versions()` 抛 AsOfUnavailable，不会悄悄退回收敛后的视图。
        portal = DataPortal(
            ParquetStore(settings.paths.raw_cache or settings.paths.data_store),
            con=db.conn,
            benchmark_code=settings.benchmark.code,
            tz=settings.clock.timezone,
        )
        for code, day in samples:
            versions = portal.fundamental_versions(codes=[code], as_of=day)
            latest = engine.latest_version(versions, day)
            if latest.empty or code not in latest.index:
                evidence.append((code, day, None, None, "无可用财报"))
                continue
            ann = latest.loc[code, "ann_date"]
            lag = (datetime.strptime(day, "%Y-%m-%d").date() - ann.date()).days
            evidence.append((code, day, ann, lag, None))
    finally:
        db.close()

    used = [e for e in evidence if e[2] is not None]
    violation = [e for e in used if e[3] < 0]
    print("-" * 72)
    print(f"因子泄漏自检（7.4.3 第 5 条）：抽样 {len(evidence)} 个 (股票, 交易日)，"
          f"种子 {args.seed}")
    print(f"  取到可用财报 {len(used)} 个，无财报 {len(evidence) - len(used)} 个"
          f"（新上市或缺数据，不是泄漏）")
    if used:
        lags = sorted(e[3] for e in used)
        median = lags[len(lags) // 2]
        print(f"  公告日滞后：中位 {median} 天，最短 {lags[0]} 天，最长 {lags[-1]} 天")
        print(f"  最近 5 个样例：")
        for code, day, ann, lag, _ in used[-5:]:
            print(f"    {day}  {code}  最新可见财报公告日 {ann.date()}（滞后 {lag} 天）")
    if violation:
        print(f"失败：{len(violation)} 个样本取到了未来公告的财报（ann_date > 交易日）")
        for code, day, ann, lag, _ in violation[:5]:
            print(f"    {day}  {code}  ann_date={ann.date()}，超前 {-lag} 天")
        print("-" * 72)
        return 1
    print(f"通过：{len(used)} 个样本的财报公告日全部 ≤ 交易日")
    print("-" * 72)
    return 0


# ---------------------------------------------------------------- 第三阶段：模拟交易
def _trade_days(portal: DataPortal, clock: Clock, args) -> list:
    """`--trade` 要推进哪几天。默认**只跑最近一个交易日**：跑多天要把每天的
    开盘、收盘都走一遍，而日常任务一天只推进一天（10.3 收盘后出信号）。"""
    if args.start or args.end:
        days = portal.trading_days(args.start, args.end, as_of=args.end or clock.now())
    else:
        days = portal.trading_days(as_of=clock.now())
        days = days[-max(1, args.days):]
    if not days:
        raise DataPortalError("取不到交易日；先确认行情已入库")
    return days


def trade(args) -> int:
    """`--trade`：按交易日推进模拟交易引擎（第三阶段的五条验收）。"""
    settings = load_settings(args.config)
    settings.paths.ensure_dirs()
    db = Database.open(settings.paths.database)
    account_id = 0
    try:
        repo = Repository(db)
        store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
        clock = Clock.live(
            tz=settings.clock.timezone,
            close_time=settings.clock.close_time,
            open_time=settings.clock.open_time,
        )
        portal = DataPortal(
            store,
            con=db.conn,
            benchmark_code=settings.benchmark.code,
            tz=settings.clock.timezone,
        )
        days = _trade_days(portal, clock, args)
        account_id = repo.ensure_account(settings.account.initial_cash, days[0])
        print(f"模拟交易 {days[0]} ~ {days[-1]}，{len(days)} 个交易日"
              f"{'（dry-run，不写库）' if args.dry_run else ''}")
        # 口径必须出现在每一次写账的抬头里：这三个键各有缺省值，不写就悄悄退回基线，
        # 而混进口径的账本从净值上看不出来（§20.8 的 2025-12-24~29 那 4 天）。
        print(f"  口径：{settings.caliber_line()}")
        print(f"  账本：{settings.paths.database}")
        for day in days:
            result = trading_engine.run_session(portal, repo, day, settings, dry_run=args.dry_run)
            _print_session(result)
    finally:
        db.close()
    return _report_trade(settings, account_id, days)


def _print_session(result) -> None:
    tags = []
    if result.rebalance:
        tags.append("调仓日")
    if result.killed:
        tags.append("Kill Switch")
    head = f"[{result.day}]" + (f" {'/'.join(tags)}" if tags else "")
    print(f"\n{head}")
    for item in result.executed:
        flag = "（滑点越界，按板价成交）" if item["limited"] else ""
        print(f"  成交 {item['side']:<4} {item['code']} {item['qty']:>6} 股 "
              f"@{item['price']:.2f} 费 {item['fee']:.2f}{flag}")
    for plan in result.planned:
        print(f"  下单 {plan.side:<4} {plan.code} {plan.qty:>6} 股 @{plan.price:.2f}"
              f"  {plan.reason}")
    for item in result.cancelled:
        print(f"  撤单 {item['side']:<4} {item['code']}  {item['reason']}")
    for item in result.deferred:
        print(f"  顺延 {item['side']:<4} {item['code']}  {item['reason']}")
    for item in result.rejected[:6]:
        print(f"  拒绝 {item['code']}  由「{item['by']}」拦下：{item['note']}")
    if len(result.rejected) > 6:
        print(f"  …另有 {len(result.rejected) - 6} 条拒绝，见 order_attempts")
    for note in result.notes[:6]:
        print(f"  备注 {note}")
    equity = result.equity
    print(f"  净值 总资产 {equity['total_value']:,.2f}  现金 {equity['cash']:,.2f}"
          f"  市值 {equity['market_value']:,.2f}"
          f"  收益 {equity['cumulative_return']:+.4%}")


def _report_trade(settings: Settings, account_id: int, days: list) -> int:
    """把刚写进去的东西读回来核对。写进去不等于写对了（第一阶段吃过一次亏）。"""
    db = Database.open(settings.paths.database)
    try:
        repo = Repository(db)
        account = repo.account(account_id)
        positions = repo.positions(account_id)
        orders = db.conn.execute(
            "SELECT status, COUNT(*) FROM orders GROUP BY status ORDER BY status"
        ).fetchall()
        trades = db.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(qty * price), 0) AS amount,"
            " COALESCE(SUM(fee), 0) AS fee FROM trades"
        ).fetchone()
        equity = db.conn.execute(
            "SELECT trade_date, total_value, cumulative_return FROM daily_equity"
            " ORDER BY trade_date"
        ).fetchall()
        rejected = db.conn.execute(
            "SELECT rejected_by, COUNT(*) AS n FROM order_attempts"
            " GROUP BY rejected_by ORDER BY n DESC LIMIT 6"
        ).fetchall()
        events = db.conn.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
        market = sum(float(p["qty"]) * float(p["last_price"] or 0.0) for p in positions)
    finally:
        db.close()

    print("\n" + "-" * 72)
    print("第三阶段验收（10.1 / 10.3 / 10.4）")
    print("-" * 72)
    print(f"  订单    {sum(r[1] for r in orders)} 张：" +
          " / ".join(f"{r[0]} {r[1]}" for r in orders))
    print(f"  成交    {trades['n']} 笔，成交额 {trades['amount']:,.2f}，费用 {trades['fee']:,.2f}")
    print(f"  持仓    {len(positions)} 只，市值 {market:,.2f}")
    print(f"  账户    现金 {float(account['cash']):,.2f}"
          f"（冻结 {float(account['frozen_cash'] or 0):,.2f}）"
          f"  总资产 {float(account['cash']) + market:,.2f}")
    if equity:
        first, last = equity[0], equity[-1]
        print(f"  净值    {first['trade_date']} {float(first['total_value']):,.2f}"
              f" → {last['trade_date']} {float(last['total_value']):,.2f}"
              f"（{float(last['cumulative_return']):+.4%}，{len(equity)} 个交易日）")
    if rejected:
        print("  拒绝   " + "、".join(f"{r[0]} {r[1]}" for r in rejected))
    print(f"  事件   风控事件 {events} 条（卖单失效 / Kill Switch / 降档）")
    if not orders and not trades["n"]:
        print("  注意   一张单都没有：若这些天不是调仓日、又没有强制离场事件，这是正常的")
    print("-" * 72)
    print()
    return 0


# ---------------------------------------------------------------- 第五阶段：调度
# 控制台标记只用 ASCII：Windows 的默认代码页是 GBK，✓/✗ 会直接抛 UnicodeEncodeError，
# 把一次跑到一半的调度整死。文件里的报告仍是 UTF-8，可以随便用符号。
_MARK = {"DONE": "OK", "FAILED": "NG", "BLOCKED": "!!", "SKIPPED": "--"}


def _today(args) -> date:
    """今天指哪一天。给了 `--start` 就以它为准，否则用本机日期。"""
    if getattr(args, "start", None):
        return date.fromisoformat(str(args.start)[:10])
    return datetime.now().date()


def tasks(args) -> int:
    """`--tasks`：打印某一天的任务表（第十三章）。只读，不写库。

    这张表存在的意义是：**在出问题之前**看得见"哪一步还没跑"。所以没记录的任务
    显示"未运行"而不是空白——空白会被读成"不需要跑"。

    日期默认今天，但**不会自动换到别的日子去凑一张有内容的表**：那等于给人看一张
    不是今天的表。今天没有记录时，把最近一个有记录的交易日报出来并给出命令——
    回放和演练结束后，这一条是唯一能找到结果的路。
    """
    settings = load_settings(args.config)
    explicit = getattr(args, "date", None) or getattr(args, "start", None)
    day = date.fromisoformat(str(explicit)[:10]) if explicit else datetime.now().date()
    db = Database.open(settings.paths.database)
    try:
        records = {r["task"]: r for r in Repository(db).task_runs(day)}
        version = db.schema_version          # 是属性，不是方法
        row = db.conn.execute("SELECT MAX(trade_date) AS d FROM task_runs").fetchone()
        latest = row["d"] if row else None
    finally:
        db.close()

    name_width = max(_width(t.title) for t in TASKS) + 2
    print(f"\n{APP_NAME} 任务表  {day}  库结构 v{version}")
    print("-" * 78)
    print(f" {'时间':<6}{_pad('任务', name_width)}{_pad('状态', 9)}{'尝试':<6}说明")
    counts: dict[str, int] = {}
    for task in TASKS:
        record = records.get(task.name)
        status = str(record["status"]) if record else "未运行"
        counts[status] = counts.get(status, 0) + 1
        attempts = int(record["attempts"]) if record else 0
        detail = (record["detail"] if record else "") or ""
        if _width(detail) > 46:
            detail = detail[:44] + "…"
        mark = _MARK.get(status, "  ")
        print(f" {task.at:<6}{_pad(task.title, name_width)}{mark} {_pad(status, 8)}"
              f"{attempts:<6}{detail}")
    print("-" * 78)
    summary = "、".join(f"{k} {v}" for k, v in sorted(counts.items()))
    print(f" 共 {len(TASKS)} 项：{summary}")
    if not records and latest and str(latest) != str(day):
        print(f" 本机今天（{day}）没有任何任务记录；最近一次有记录的是 {latest}。")
        print(f" 看那一天：python main.py --tasks --date {latest}")
    if counts.get("FAILED"):
        print(" 有任务失败：修掉再补跑（python main.py --schedule --start "
              f"{day} --force），下游依赖不会自己恢复。")
    print()
    return 1 if counts.get("FAILED") else 0


def _print_steps(results: list) -> None:
    for item in results:
        mark = _MARK.get(item.status, "  ")
        print(f"  {mark} {item.status:<8}{_pad(item.title, 26)}{item.detail}")


def schedule(args) -> int:
    """`--schedule`：把第十三章的任务表跑起来。**只有这个进程写库**（2.3）。

    三种模式：
    - `--start/--end`：按交易日回放一段（补跑、演练）；
    - `--once`：跑最近一天就退出（cron / 手工验证都会用）；
    - 都不给：常驻，每天按表跑到 18:20 备份完，然后睡到明天 08:30。
    """
    settings = load_settings(args.config)
    settings.paths.ensure_dirs()
    only = [s.strip() for s in args.only.split(",")] if args.only else None
    log = lambda message: print(message, flush=True)      # noqa: E731
    # 调度器是**每天真正写账**的那条路，口径必须印在第一天之前：`--config` 缺省时
    # 它读 config.yaml（基线口径），于是同一本账会从某一天起悄悄换一套口径。
    log(f"口径：{settings.caliber_line()}｜配置 {settings.source.name}"
        f"｜账本 {settings.paths.database}")

    try:
        scheduler = Scheduler.from_settings(settings, log=log, fetch=args.fetch)
    except (SettingsError, DatabaseError, DataPortalError) as exc:
        print(f"调度器起不来：{exc}")
        return 1

    code = 0
    try:
        with scheduler.lock:                               # 抢不到就抛 SchedulerLocked
            if args.start or args.end:
                start = args.start or args.end
                end = args.end or args.start
                print(f"按表回放 {start} ~ {end}"
                      f"{'（force）' if args.force else ''}")
                code = _finish(scheduler.run_range(start, end, force=args.force,
                                                   wait=args.wait, only=only))
            elif args.once:
                day = _today(args)
                print(f"跑一天：{day}{'（force）' if args.force else ''}")
                code = _finish(scheduler.run_day(day, force=args.force, only=only,
                                                 wait=args.wait))
            else:
                print("常驻模式：每天 08:30 起按表执行，Ctrl+C 退出")
                while True:
                    day = scheduler.clock.today()
                    _finish(scheduler.run_day(day, force=args.force, only=only,
                                              wait=True))
                    _sleep_until_tomorrow(scheduler)
    except SchedulerLocked as exc:
        # 锁是"这一本账有没有写者"，不专属于调度器：被纸面盘挡下也是这句。
        print(f"另一个写进程正在跑（调度器或 tools/paper_day.py）：{exc}")
        return 1
    except KeyboardInterrupt:
        print("\n收到中断，调度器退出。已完成的步骤留在 task_runs 里，"
              "重启后是接着跑而不是从头跑。")
        return 0
    finally:
        scheduler.close()
    return code


def _finish(results: list) -> int:
    """打印一天的执行结果，返回退出码：有失败/阻塞就是 1。"""
    _print_steps(results)
    failed = [r for r in results if r.status == "FAILED"]
    blocked = [r for r in results if r.status == "BLOCKED"]
    done = [r for r in results if r.status == "DONE"]
    skipped = [r for r in results if r.status == "SKIPPED"]
    print(f"  合计 成功 {len(done)}／失败 {len(failed)}／阻塞 {len(blocked)}／"
          f"跳过 {len(skipped)}")
    for item in failed:
        print(f"  失败原因：{item.title} → {item.detail}")
    return 1 if (failed or blocked) else 0


def _sleep_until_tomorrow(scheduler) -> None:
    """跑完当天的表就睡到明天 08:30（第一项任务的时间）。"""
    now = scheduler.clock.now()
    target = datetime.combine(now.date() + timedelta(days=1),
                              datetime.fromisoformat(TASKS[0].at).time())
    seconds = (target - now.replace(tzinfo=None)).total_seconds()
    if seconds > 0:
        print(f"  今日完成，睡到 {target:%Y-%m-%d %H:%M}")
        time.sleep(seconds)


def reconcile(args) -> int:
    """`--reconcile`：核对"库里的账户与持仓"和"成交流水推出来的账户与持仓"。

    三方对账：现金、持仓、费用。任何一项不等都只有三种可能——有一次成交没过账、
    持仓被人手动改过、或者某次撤单没把冻结退回。三种都必须当场发现，而不是等到
    某天下单才发现账上有一只看不见的股票。
    """
    settings = load_settings(args.config)
    db = Database.open(settings.paths.database)
    try:
        repo = Repository(db)
        account = repo.account()
        account_id = int(account["id"])
        positions = {str(p["code"]): p for p in repo.positions(account_id)}
        trades = repo.trades()
        summary = trading_account.replay(trades)
        open_orders = repo.open_orders(account_id)
    finally:
        db.close()

    initial = float(account["initial_cash"])
    cash = float(account["cash"])
    buy_out = sum(float(t["qty"]) * float(t["price"]) + float(t["fee"] or 0)
                  for t in trades if str(t["side"]) == "BUY")
    sell_in = sum(float(t["qty"]) * float(t["price"]) - float(t["fee"] or 0)
                  for t in trades if str(t["side"]) == "SELL")
    expected_cash = round(initial - buy_out + sell_in, 2)

    issues: list[str] = []
    if abs(expected_cash - cash) > 0.01:
        issues.append(f"现金对不上：库里 {cash:,.2f}，流水推出 {expected_cash:,.2f}"
                      f"（差 {cash - expected_cash:+,.2f}）")
    for code, (qty, cost) in summary.positions.items():
        row = positions.get(code)
        if row is None:
            issues.append(f"{code}：流水里有 {qty} 股，持仓表里没有")
            continue
        if int(row["qty"]) != int(qty):
            issues.append(f"{code}：持仓 {row['qty']} 股，流水推出 {qty} 股")
        elif abs(float(row["avg_cost"]) - cost) > 0.01:
            issues.append(f"{code}：成本 {row['avg_cost']:.4f}，流水推出 {cost:.4f}")
    for code in positions:
        if code not in summary.positions:
            issues.append(f"{code}：持仓表里有 {positions[code]['qty']} 股，流水里一股没有")

    print("-" * 72)
    print(f"账户核对（10.1）：初始 {initial:,.2f}")
    print(f"  现金   库里 {cash:,.2f}  流水 {expected_cash:,.2f}  "
          f"冻结 {float(account['frozen_cash'] or 0):,.2f}")
    print(f"  成交   {len(trades)} 笔（买入 {buy_out:,.2f}，卖出 {sell_in:,.2f}，"
          f"费用 {summary.fees_paid:,.2f}）")
    print(f"  持仓   库里 {len(positions)} 只 / 流水 {len(summary.positions)} 只")
    if open_orders:
        print(f"  挂单   {len(open_orders)} 张未了结（{', '.join(o['code'] for o in open_orders)}）")
    if issues:
        print("-" * 72)
        print(f"失败：{len(issues)} 处对不上")
        for issue in issues:
            print(f"  · {issue}")
        print("-" * 72)
        return 1
    print("通过：现金、持仓数量、持仓成本、费用四项与成交流水一致")
    print("-" * 72)
    return 0


# ---------------------------------------------------------------- 编排
def _run(checks: list[Check], name: str, fn: Callable) -> tuple[bool, object]:
    """跑一项并记录。异常一律转成"失败"，不让它中断后面几项——
    一次跑完看到全部问题，比修一个重启一次快得多。"""
    try:
        detail, value = fn()
    except (SettingsError, CacheError, DatabaseError, DataPortalError) as exc:
        checks.append(Check(name, "失败", str(exc)))
        return False, None
    except Exception as exc:  # noqa: BLE001 - 未知错误也要落进报告，不能吞
        checks.append(Check(name, "失败", f"{type(exc).__name__}: {exc}"))
        return False, None
    checks.append(Check(name, "通过", detail))
    return True, value


def _width(text: str) -> int:
    """显示宽度：中文与全角字符占两列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    """按**显示宽度**补齐。中文占两列，直接用 str.ljust 会让整张表错位。"""
    return text + " " * max(0, width - _width(text))


def _emit(checks: list[Check], as_json: bool) -> int:
    failed = [c for c in checks if c.failed]
    code = 1 if failed else 0

    if as_json:
        payload = {"app": APP_NAME, "ok": not failed, "checks": [asdict(c) for c in checks]}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code

    name_width = max(_width(c.name) for c in checks) + 4
    print()
    print(f"{APP_NAME} 启动自检  {datetime.now():%Y-%m-%d %H:%M:%S}")
    print("-" * 72)
    for check in checks:
        print(f" {_pad(check.name, name_width)}{_pad(check.status, 6)}{check.detail}")
    print("-" * 72)
    if failed:
        names = "、".join(c.name for c in failed)
        print(f"结论：{len(failed)} 项失败（{names}）。修完再启动，别带着它开机。")
    else:
        # "待建"不是失败（11.x：库结构就绪但没跑过数据），但也**不是就绪**。
        # 原先这里只看 failed，于是"股票池 待建 / 因子 待建"会被总结成
        # "10 项全部就绪"——一行总结把上面两条待建盖掉，正是 2026 年整年回放
        # 带着 0 行财报跑完 208 天那种事故的同一个形状。
        pending = [c for c in checks if c.status == "待建"]
        if pending:
            names = "、".join(c.name for c in pending)
            print(f"结论：{len(checks) - len(pending)} 项就绪，{len(pending)} 项待建（{names}）。"
                  "待建不等于失败，但那几环确实还没有数据。")
        else:
            print(f"结论：{len(checks)} 项全部就绪。当前只做自检，交易主循环在第四、五阶段接入。")
    print()
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="AQuantAI 2.0 启动入口（第一阶段：只做启动自检，不做交易）",
    )
    parser.add_argument("--check", action="store_true", help="启动自检（默认行为）")
    parser.add_argument("--deep", action="store_true", help="额外读入行情，核对最新交易日与滞后天数")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    parser.add_argument("--build-universe", action="store_true",
                        help="按日生成股票池并落库（11.9）")
    parser.add_argument("--load-fundamentals", action="store_true",
                        help="把财务快照写进 fundamental_pit（11.13）")
    parser.add_argument("--factors", action="store_true",
                        help="按日算因子与候选名单并落库（7.4 / 11.11）")
    parser.add_argument("--leak-check", action="store_true",
                        help="因子泄漏自检：抽样确认财报公告日 ≤ 交易日（7.4.3 第 5 条）")
    parser.add_argument("--trade", action="store_true",
                        help="推进模拟交易引擎（第三阶段：撮合 → 更新账户 → 生成订单）")
    parser.add_argument("--reconcile", action="store_true",
                        help="核对账户/持仓与成交流水是否一致（10.1）")
    parser.add_argument("--schedule", action="store_true",
                        help="按第十三章任务表执行（默认常驻，每天 08:30 起）")
    parser.add_argument("--tasks", action="store_true",
                        help="打印某一天的任务表（--date 指定日期，默认今天）")
    parser.add_argument("--date", default=None,
                        help="--tasks 看哪一天 YYYY-MM-DD；回放/演练结束后用它看结果")
    parser.add_argument("--once", action="store_true",
                        help="--schedule 只跑一天就退出")
    parser.add_argument("--wait", action="store_true",
                        help="--schedule 到点才执行（不睡到点只排序；回放时不要加）")
    parser.add_argument("--force", action="store_true",
                        help="--schedule 忽略已完成的记录重跑（补数据后用）")
    parser.add_argument("--only", default=None,
                        help="--schedule 只跑这几项，逗号分隔，如 close_data,screen")
    parser.add_argument("--fetch", action="store_true",
                        help="--schedule 发现行情缺今天时自动增量更新（默认只报错）")
    parser.add_argument("--dry-run", action="store_true",
                        help="--trade 只算不写库（预览用）")
    parser.add_argument("--samples", type=int, default=500,
                        help="--leak-check 的抽样个数，默认 500（验收口径）")
    parser.add_argument("--seed", type=int, default=7,
                        help="--leak-check 的随机种子，默认 7；换个种子能换个样本重查一次")
    parser.add_argument("--days", type=int, default=250,
                        help="--build-universe / --factors 重建最近多少个交易日，默认 250")
    parser.add_argument("--start", default=None, help="--build-universe / --factors 的起始交易日 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="--build-universe / --factors 的结束交易日 YYYY-MM-DD")
    parser.add_argument("--config", default=None, help="配置文件路径，默认项目根的 config.yaml")
    args = parser.parse_args(argv)

    if args.build_universe:
        return build_universe(args)
    if args.load_fundamentals:
        return load_fundamentals(args)
    if args.factors:
        return build_factors(args)
    if args.leak_check:
        return leak_check(args)
    if args.trade:
        return trade(args)
    if args.reconcile:
        return reconcile(args)
    if args.tasks:
        return tasks(args)
    if args.schedule:
        return schedule(args)

    checks: list[Check] = []
    db: Database | None = None

    try:
        ok, settings = _run(checks, "配置", lambda: _config(args.config))
        if not ok:
            # 配置是后面所有检查的前提，缺了就别继续猜。
            return _emit(checks, args.json)

        _run(checks, "目录", lambda: _dirs(settings))
        # 库与缓存的对象后面还要用（行业表走库、股票池走缓存），所以把返回值留下来；
        # 失败时 `_run` 返回 None，下游自己退回"不带这一项"的模式。
        _, db = _run(checks, "数据库", lambda: _database(settings))
        _, store = _run(checks, "缓存", lambda: _cache(settings))
        checks.append(_caliber_check(store))
        _, clock = _run(checks, "时钟", lambda: _clock(settings))
        _run(checks, "数据门户", lambda: _portal(settings, store, db, clock, args.deep))
        checks.append(_pool_check(db))
        checks.append(_fundamental_check(db))
        checks.append(_factor_check(db))
        checks.append(
            Check("AI", "关闭" if not settings.ai.enabled else "启用", _ai(settings))
        )
    finally:
        if db is not None:
            db.close()

    return _emit(checks, args.json)


if __name__ == "__main__":
    raise SystemExit(main())
