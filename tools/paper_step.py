# Copyright https://aquantai.hongsu.top/

"""纸面盘推进一天：把"数据到了但还没跑"的交易日按 13 章的顺序走完，并留一行台账。

**这个脚本不实现任何策略，也不自己算池子、因子、撮合。** 它只按顺序调
`main.py --build-universe / --factors / --trade`（`--only` 那一套的同一批函数），
理由与 20.7.1 里那条"参照物与被执行代码取同一处"一致：如果这里另抄一份
"看起来对"的流程，纸面盘与回测就会从两条路上分叉，而分叉是查不出来的。

它回答三个问题：
1. **还差哪几天**（库里 `daily_equity` 的最后一天 → 行情缓存的最后一天）；
2. **这几种任务逐个过一遍是哪一步停的**（任何一步非零就停，不许带着半天的状态往下跑）；
3. **跑完之后账本长什么样**（每天追加一行到 `logs/paper_journal.md`，含净值、成交、现金）。

它还负责写日报：每次正常推进到行情末日，顺手用 `core.daily_report` 把当天的
`reports/daily/<那天>.md` 写掉，并把最近 5 个交易日里缺的补上——手机上的「报告」页
读的就是这个目录。**日报是附属品**：它在账本写完之后才写，失败只在台账那一行留一句
"日报失败"，绝不把已经跑完的那一天判成失败（那会让人去重跑一天，等于重做交易）。
补充：这个脚本此前**一条写日报的路都没有**，而 `core/scheduler.py` 里那个 18:00 的
`daily_report` 任务不在实际链路上——于是日报从 2025-12-31 起停了大半年，谁都没发现，
因为没人读那个目录，只有手机上那一页安静地显示着一个很旧的日期。

七条硬约束（都是前面踩过的坑）：
- **幂等**：已经在 `daily_equity` 里的日子不再跑。重复跑一天不是"补一遍"，是重做一笔交易。
- **不许跳日**：`daily_equity` 的最后一天必须在交易日历里，且要推进的日子必须连号——
  7.6.1 的调仓锚点是"日历里的第 N 天"，跳过一天就换了锚点。
- **行情不许缩水**：某天有行情的只数不得低于前一交易日的 97%（`COVERAGE_FLOOR`）。
  存在性断言（池>0、名次>0）挡不住"少了 138 只票"——池子缩小照样算得出名次，
  账本照样往前，错的只是成交价与持仓，净值上看不出来。
- **不碰证据账本**：`bt_*` / `replay*` / `_fwd26*` 是判据账本，除非 `--force`，否则拒绝推进。
- **失败即停**：某天某一步失败，这一天之后的状态不可信，直接停并要求人来看，
  不许"再跑一遍试试"——那会在未知状态上叠第二次动作。
- **口径唯一**：一套账本只跑一套执行口径（10.3a + 9.3a）。配置一旦回落到基线，
  同一个库里就混进第二套口径，而净值上看不出来——所以推进前先比一次口径，不等就拒。
- **同一本账只有一个写者**：与 `core/scheduler.py` 共用 `data_store/scheduler.lock`。
  这条不是洁癖：`main.py --schedule` 与这里是**两条都能推进账本的路**，而且彼此的
  幂等判据互不相认（一个查 `task_runs`，一个查 `daily_equity`）。两个进程同时写，
  或者先后对同一天各写一次，都不会报错，只会让 `daily_equity` 被覆盖成另一个数。

用法：
    python tools/paper_step.py --config data_store/paper.yaml --status
    python tools/paper_step.py --config data_store/paper.yaml --dry-run
    python tools/paper_step.py --config data_store/paper.yaml
    python tools/paper_step.py --config data_store/paper.yaml --until 2026-11-13
    python tools/paper_step.py --config data_store/paper.yaml --reports
    python tools/paper_step.py --config data_store/paper.yaml --reports --report-days 60
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from typing import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.data_portal import DataPortal                          # noqa: E402
from core.scheduler import ProcessLock, SchedulerLocked          # noqa: E402
from core.settings import Settings, load_settings                # noqa: E402
from data.cache import ParquetStore                              # noqa: E402
from database.db import Database                                 # noqa: E402

# 与 `core/scheduler.py::Scheduler` 用的是同一个文件。名字带 scheduler 会让人以为
# "只有调度器用"，但它守的是"这一本账此刻有没有写者在跑"，两条路共用才对。
BOOK_LOCK = "scheduler.lock"
# `book_name` 对生产库返回这个字面量；台账的缺省位置也靠它分叉。
PRODUCTION_BOOK = "生产库"
JOURNAL = ROOT / "logs" / "paper_journal.md"
JOURNAL_HEAD = ("# 纸面盘台账\n\n"
                "每天一行，由 `tools/paper_step.py` 在**推进成功之后**追加。"
                "它记的是当时库里的数，事后不许改写——\n"
                "一旦允许改台账，纸面盘就退化成又一份回测。\n\n"
                "「性质」一列分两种：**当日**＝这一次推进的**全部**日子就只有行情的最后一天"
                "（真前向，事先不知道答案）；\n"
                "**回填**＝行情已经走到后面去了，这几天是补算的——**包括一次补很多天里的"
                "最后一天**，哪怕它正好是行情末日。\n\n"
                "| 交易日 | 性质 | 总资产 | 累计 | 现金 | 市值 | 当日成交 | 持仓 | 用掉的命令 |\n"
                "|---|---|---:|---:|---:|---:|---:|---:|---|\n")

# 判据账本，不许被日常推进碰：改了它们，历史结论就不可复现了。
FROZEN_PREFIXES = ("bt_", "replay", "_fwd", "_smoke", "_diag", "_paper_chk")

# 已采纳的执行口径：10.3a（限价单 + 滑点归零）与 9.3a（小除权按现金分红）。
# **这是一条决策记录，不是默认值**——它必须与 `data_store/bt_band_d.yaml` 一致。
# 为什么在这里再写一遍而不是直接读那份配置：判断"跑的这一套是不是已采纳的那一套"
# 不能靠"自己去读那一份"（读同一份文件永远相等，检查就退化成恒真）。写死在这里，
# 换口径时必须同时改这一行，改动就会出现在 diff 里。
ADOPTED_CALIBER: dict[str, object] = {
    "slippage_rate": 0.0,
    "limit_orders": True,
    "limit_orders_sides": "both",
    "corporate_action": "dividend",
}

# 这一天的行情只数不得低于前一交易日的 97%。这条界不是拍的，是量出来的：
# 最近 260 个交易日（`logs/_paper_coverage.py`）每日 4,570~4,608 只，环比落差
# **−0.04% ~ +0.07%**；而"某天少了几十只"至少是 −1%。97% 离自然波动有 75 倍余量，
# 离最小的灾难还有 3 倍，落在两者中间的空档里——这不是收益率阈值，是数据完整性，
# 所以不消耗 20.4 的样本。
COVERAGE_FLOOR = 0.97

# 每次正常推进完之后，回头把最近这么多个交易日里**缺**的日报补上。
# 为什么是"扫一段"而不是"只写当天"：日报断掉的那一天没人看得见——手机上那一页只会
# 安静地显示一个很旧的日期，不会报错。只写当天的话，断掉的那几天就永远是窟窿。
# 为什么只扫最近几天而不是全部：`render_daily_report` 是用**当下的库**回头渲染持仓、
# 成本与因子健康度的，越往前翻，越容易和当时那一行台账对不上。
REPORT_SWEEP_DAYS = 5


def caliber_of(settings: Settings) -> dict[str, object]:
    """这套配置实际要跑的执行口径（定义在 `core.settings`，这里不另抄一份）。"""
    return dict(settings.execution_caliber())


def caliber_gap(have: Mapping[str, object],
                expected: Mapping[str, object] | None = None) -> list[str]:
    """与已采纳口径的差异，一项一句。空列表＝这套账本跑的是同一套口径。

    账本里的口径必须**唯一**：同一个 `aquant.db` 里混进第二套口径，事后从净值上看
    不出来（2025-12-24~29 那 4 天的旧口径就是这么漏进来的，见 §20.8）。所以这件事
    不能只靠"记得加 `--config`"。

    接一个字典而不是 `Settings`：判据要能脱离真实配置文件被逐项测到——用真配置测
    "口径对不对"，测的永远是那份配置当时的样子。
    """
    want = ADOPTED_CALIBER if expected is None else expected
    return [f"{key}：配置 {have.get(key)!r}，已采纳 {value!r}"
            for key, value in want.items() if have.get(key) != value]


def caliber_line(settings: Settings) -> str:
    """一行可读的口径，写进终端抬头与日志——口径要出现在每一次写账的动作里。"""
    return settings.caliber_line()


def book_lock(settings: Settings) -> ProcessLock:
    """这一本账的写者锁。与 `main.py --schedule` 抢的是同一个文件。"""
    return ProcessLock(Path(settings.paths.data_store) / BOOK_LOCK)


def book_name(settings: Settings) -> str:
    """账本叫什么：一般取 `data_store` 那一层的目录名（`bt_band_d` 这种），冻结前缀也靠它。

    生产库是唯一的例外：它的 `data_store` 就是 `data_store` 本身、库就在根下，
    取目录名会得到一行 `data_store：池 …`，读台账的人看不出这是哪本账。所以这一种
    情形返回 `生产库`。判据是"库文件直接躺在 data_store 根下"，不是库文件名。
    """
    store = Path(settings.paths.data_store)
    database = Path(settings.paths.database)
    if store.name == "data_store" and database.parent == store:
        return PRODUCTION_BOOK
    return store.name


def journal_for(settings: Settings, explicit: str | None = None) -> Path:
    """台账写在哪个文件。生产库固定 `logs/paper_journal.md`，别的账本各写各的。

    共用一个文件的后果不是"多了一行"：台账是纸面盘的唯一历史，而它的规矩是**事后不许
    改写**。校验账本（`_paper_chk*`）或演练账本的行一旦混进去，删掉就是改写历史，留着
    就要在每一行末尾去认这是哪本账。分开写，两个问题都不存在。
    """
    if explicit:
        return Path(explicit)
    book = book_name(settings)
    if book == PRODUCTION_BOOK:
        return JOURNAL
    return ROOT / "logs" / "paper" / f"journal_{book}.md"


def portal_for(settings: Settings, database: Database) -> DataPortal:
    return DataPortal(
        ParquetStore(settings.paths.raw_cache or settings.paths.data_store),
        con=database.conn,
        benchmark_code=settings.benchmark.code,
        tz=settings.clock.timezone,
    )


def last_equity_day(database: Database) -> date | None:
    row = database.conn.execute("SELECT MAX(trade_date) FROM daily_equity").fetchone()
    return date.fromisoformat(row[0]) if row and row[0] else None


def equity_row(database: Database, day: date) -> dict:
    row = database.conn.execute(
        "SELECT total_value, cash, market_value, cumulative_return FROM daily_equity"
        " WHERE trade_date = ? ORDER BY account_id LIMIT 1", (str(day),)).fetchone()
    trades = database.conn.execute(
        "SELECT COUNT(*) FROM trades WHERE substr(traded_at, 1, 10) = ?", (str(day),)).fetchone()[0]
    holds = database.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    if row is None:
        return {"missing": True, "trades": trades, "holds": holds}
    return {"total": float(row[0]), "cash": float(row[1]), "market": float(row[2]),
            "cum": float(row[3]), "trades": trades, "holds": holds}


def recent_equity_days(database: Database, count: int) -> list[date]:
    """账本里最近的 `count` 个净值日，从旧到新。日报自愈就扫这一段。"""
    if count <= 0:
        return []
    rows = database.conn.execute(
        "SELECT DISTINCT trade_date FROM daily_equity ORDER BY trade_date DESC LIMIT ?",
        (int(count),)).fetchall()
    return sorted(date.fromisoformat(str(row[0])) for row in rows if row and row[0])


def report_folder(settings: Settings) -> Path:
    """日报目录。与 `core.daily_report.write_daily_report` 用的是同一处，不另立一份。"""
    return Path(settings.paths.reports) / "daily"


def report_file(settings: Settings, day: date) -> Path:
    return report_folder(settings) / f"{day}.md"


def report_days_missing(settings: Settings, days: Sequence[date], *,
                        overwrite: bool = False) -> list[date]:
    """这些日子里日报还没写的。`overwrite=True` 时全算缺。

    判据是"文件在、且不是 0 字节"，不是"文件在"：上一次写到一半被杀掉会留下一个空文件，
    而"空文件也算有"会让自愈永远不再动手——它比没有更糟，因为 `/api/report` 会认真地去
    读它，然后给手机上推一份空白日报。
    """
    if overwrite:
        return list(days)
    missing: list[date] = []
    for day in days:
        path = report_file(settings, day)
        if not (path.is_file() and path.stat().st_size > 0):
            missing.append(day)
    return missing


def write_report(settings: Settings, database: Database, portal: DataPortal,
                 day: date) -> tuple[bool, str]:
    """写一天的日报，返回（成了没有，一句给台账的话）。

    **失败不抛、不返回非零**：调用它的时候当日净值已经落库了，账本这一天的状态是完整
    且可信的，日报只是附属品——为了一份 markdown 把账本判成"失败"，会让人去重跑一天
    已经跑完的交易日，那是重做交易而不是修数据。

    但也不许静默：日报正是那种"停了谁都不知道"的东西（手机上的日报页一直空着，就是
    因为没有任何一条链在写它）。所以失败要在终端与台账里各留一行。
    """
    from core.daily_report import write_daily_report

    try:
        path = write_daily_report(settings, database.conn, day, portal=portal)
        size = path.stat().st_size               # 连 stat 一起进来：写成功了却读不到大小同样是失败
    except Exception as exc:                      # noqa: BLE001 - 日报不许拖垮账本
        print(f"  [报告失败] {day}：{type(exc).__name__}: {exc}")
        return False, f"日报失败（{type(exc).__name__}）"
    print(f"    日报 {path.name}  {size:,} 字节")
    return True, f"日报 {path.name}"


def sweep_reports(settings: Settings, database: Database, portal: DataPortal,
                  days: Sequence[date]) -> list[Path]:
    """把 `days` 里缺的日报补上，返回这次真写了的文件。

    自愈只认"缺"，不重写已有的：日报是某一天的记录，事后重写等于把当天的数换成今天
    重新算的数，而那两份数并不该一样（持仓、成本、因子健康度都是回头渲染的）。
    """
    missing = report_days_missing(settings, days)
    if not missing:
        return []
    print(f"  日报自愈：缺 {len(missing)} 份（{missing[0]} ~ {missing[-1]}）")
    written: list[Path] = []
    for day in missing:
        if write_report(settings, database, portal, day)[0]:
            written.append(report_file(settings, day))
    return written


def selfheal_days(database: Database, calendar: Sequence[date],
                  count: int = REPORT_SWEEP_DAYS) -> list[date]:
    """该补日报的那几天：交易日历尾巴上 `count` 天里、账本里真有净值的那些。

    为什么卡在日历尾巴上，而不是"账本最近 5 天"：`render_daily_report` 的持仓、成本
    与年化读的是**当下的库**（`positions` 是现存持仓表，不是 as-of 快照）。所以给
    "回放到过去"的那几天补日报，会写出一份顶着旧日期、装着今天持仓的报告——宁可不写，
    也不能写一份日期与内容对不上的东西。交易日历的最后一天就是行情末日，贴着它
    的那几天正好是正常推进刚刚写过的日子，那种时候"当下"就等于"那天"。
    """
    tail = list(calendar)[-count:] if count > 0 else []
    ledger = set(recent_equity_days(database, count + 2))
    return [d for d in tail if d in ledger]



def day_counts(database: Database, day: date) -> tuple[int, int, int]:
    """这一天落库的三样东西：入池只数、名次行数、（调用方自己取净值）。

    **这几行是防"空转"的**：`--build-universe` / `--factors` 在缺数据时会直接跳过
    整天、exit=0、什么都不写；`--trade` 随后照样把净值往前推一格。三项都"成功"、
    账本看上去正常，而实际上这一天没有池子、没有名次、也没有成交——2026-11-15 那次
    校验就是这样空转了 10 天（缺财报快照），直到对比名次行数才暴露。
    """
    pool = database.conn.execute(
        "SELECT COALESCE(SUM(in_universe), 0) FROM universe_history WHERE trade_date = ?",
        (str(day),)).fetchone()[0]
    ranks = database.conn.execute(
        "SELECT COUNT(*) FROM daily_universe WHERE trade_date = ?", (str(day),)).fetchone()[0]
    return int(pool), int(ranks), 0


def coverage(portal: DataPortal, day: date) -> int:
    """这一天有几只票真有行情。只取 `close_raw` 一列。"""
    frame = portal.bars(start=day, end=day, as_of=day, fields=["close_raw"])
    return 0 if frame is None or frame.empty else int(frame["code"].nunique())


def coverage_shortfall(have: int, prior: int) -> float:
    """这一天相对上一交易日的覆盖比。`prior` 为 0 时返回 1.0（没得比，不拦）。"""
    return 1.0 if prior <= 0 else have / prior


def pending_days(portal: DataPortal, database: Database,
                 end: date) -> tuple[list[date], str, bool, date | None]:
    """要推进的日子、一句解释、这是不是"出事了"（而不是"今天没事做"）、行情末日。"""
    # 日历取**行情真正的末日**，不按 `end` 截断。`data_last` 有两个用途：判断"还有没有
    # 新的一天"，以及给台账标「当日」/「回填」。按 `end` 截断会让 `--until` 指到过去时，
    # 被回放的那一天正好等于截断后的末日，于是被标成「当日」——演练时就这么错了一次。
    calendar = portal.trading_days(as_of=date.max)
    if not calendar:
        return [], "行情缓存里一个交易日都没有", True, None
    # 日历本身先自检。**行情缓存里缺一天是查不出来的**（没有第二份权威日历），
    # 但"重复"与"乱序"查得出来，而这两种都会让 `calendar.index(last) + 1` 指错日子。
    if any(b <= a for a, b in zip(calendar, calendar[1:])):
        return [], "交易日历不是严格递增（有重复或乱序）：先停下核对", True, calendar[-1]
    last = last_equity_day(database)
    data_last = calendar[-1]
    if last is None:
        return [], (f"库里还没有净值（空账户）——纸面盘要先由一条已知的起点建起来，"
                    f"最新数据日 {data_last}"), True, data_last
    if last not in set(calendar):
        return [], (f"库里的最后一天 {last} 不在交易日历里（日历 {calendar[0]} ~ {data_last}）："
                    "数据被改过或者看错了库，先停下来核对"), True, data_last
    days = [d for d in calendar if last < d <= min(end, data_last)]
    if days and days[0] != calendar[calendar.index(last) + 1]:
        return [], f"{last} 之后的下一个交易日不在待推进列表里：日历断档，先停下", True, data_last
    if not days:
        return [], f"已推进到 {last}，行情也到 {data_last}，没有新的一天", False, data_last
    return days, f"账本停在 {last}，行情到 {data_last}，还差 {len(days)} 天", False, data_last


def run_step(step: str, args: Sequence[str], log_path: Path) -> int:
    """跑一步 `main.py`，完整输出进日志，终端只留一行。

    `PYTHONIOENCODING=utf-8` 不是可有可无的装饰：上面那个 `encoding="utf-8"` 只决定
    **父进程这个句柄**怎么编码，子进程往同一个文件描述符里写字节时用的是它自己的
    `sys.stdout` 编码。任务计划程序下没有控制台，那就是系统 ANSI（cp936）——于是
    2025-12-24 到 2026-11-13 那 214 份日志全是 GBK，UTF-8 读出来是一串 `?`。顺带还有
    第二层后果：cp936 码表之外的字符会让子进程抛 UnicodeEncodeError，把一步本来成功的
    交易变成 exit 1。补行情那条路（`paper_day.fetch`）一直是这么写的。
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with log_path.open("w", encoding="utf-8") as handle:
        proc = subprocess.run([sys.executable, "-u", str(ROOT / "main.py"), *args],
                              cwd=str(ROOT), stdout=handle, stderr=subprocess.STDOUT,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    spent = time.monotonic() - started
    print(f"    {step:<14} exit={proc.returncode}  {spent:5.1f}s  → {log_path.name}")
    return proc.returncode


def append_journal(path: Path, day: date, row: dict, book: str, note: str,
                   tag: str = "回填") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(JOURNAL_HEAD, encoding="utf-8")
    line = (f"| {day} | {tag} | {row['total']:,.2f} | {row['cum']:+.2%} | {row['cash']:,.2f} |"
            f" {row['market']:,.2f} | {row['trades']} | {row['holds']} | {book}：{note} |\n")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="纸面盘推进：把新到的交易日按 13 章走完")
    parser.add_argument("--config", required=True, help="纸面盘配置（数据库必须是它自己的账本）")
    parser.add_argument("--until", default=None, help="推进到哪一天，缺省取行情缓存最新一天")
    parser.add_argument("--status", action="store_true", help="只看状态，不跑")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的命令")
    parser.add_argument("--journal", default=None,
                        help="台账路径（缺省：生产库写 logs/paper_journal.md，"
                             "别的账本写 logs/paper/journal_<账本>.md）")
    parser.add_argument("--force", action="store_true", help="允许推进判据账本（正常情况下不该用）")
    parser.add_argument("--allow-caliber", action="store_true",
                        help="允许用非已采纳口径推进（会在账本里混进第二套口径，正常不用）")
    parser.add_argument("--reports", action="store_true",
                        help="只补日报，不动账本：补最近 --report-days 个净值日里缺的")
    parser.add_argument("--report-days", type=int, default=30,
                        help="--reports 往回补多少个净值日（缺省 30）")
    parser.add_argument("--report-overwrite", action="store_true",
                        help="--reports 时连已有的也重写（只在改了报告模板、要对齐口径时用）")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    book = book_name(settings)
    journal = journal_for(settings, args.journal)
    print(f"纸面盘：{book}（配置 {Path(args.config).name}）")
    print(f"  口径：{caliber_line(settings)}")
    if not args.force and (book.startswith(FROZEN_PREFIXES)
                           or Path(args.config).name == "_paper_chk.yaml"):
        print(f"拒绝：{book} 是判据账本/校验账本，日常推进不许碰它。要硬来加 --force。")
        return 2
    if not args.allow_caliber:
        gap = caliber_gap(caliber_of(settings))
        if gap:
            print("拒绝：这套配置不是已采纳的执行口径——")
            for item in gap:
                print(f"  · {item}")
            print("  同一个账本里混进第二套口径，事后从净值上看不出来（§20.8）。"
                  "生产库请用："
                  "`python tools/paper_day.py`（缺省就是 data_store/paper.yaml）；\n"
                  "  要跑别的口径请另开一本账（`data_store/bt_*.yaml`），"
                  "确需在现有账本上绕过去加 --allow-caliber。")
            return 2

    lock = book_lock(settings)
    try:
        lock.acquire()
    except SchedulerLocked as exc:
        # 抢不到就不是"稍后再试"：另一个写者要么正在推进，要么挂在半路。
        # 两种情况下再开一个写者都不会得到一本更可信的账。
        print("拒绝：这一本账此刻有写者在跑——")
        print(f"  {exc}")
        print("  `--status` 也走这道门：推进到一半的库读出来是一个中间的账本，"
              "看起来像「停在某天」，其实那天还没写完。")
        return 1

    database = Database.open(Path(settings.paths.database))
    try:
        portal = portal_for(settings, database)
        # 补日报走一条单独的路：它**只读**库、只写 `reports/daily/*.md`，所以既不查
        # `pending_days`（账本停在哪儿与"日报缺哪几天"是两件事），也不动净值与成交。
        # 但锁照抢——`render_daily_report` 读的正是账本，读到一本推进到一半的账会写出
        # 一份半天的报告，而报告一旦落盘就没人知道它是半天的。
        if args.reports:
            days_back = recent_equity_days(database, max(1, args.report_days))
            if not days_back:
                print("  账本里还没有净值，没有可补的日子")
                return 1
            missing = report_days_missing(settings, days_back, overwrite=args.report_overwrite)
            print(f"  账本最近 {len(days_back)} 个净值日：{days_back[0]} ~ {days_back[-1]}；"
                  f"缺 {len(missing)} 份日报（目录 {report_folder(settings)}）")
            if not missing:
                return 0
            failed = [day for day in missing if not write_report(settings, database, portal, day)[0]]
            print(f"  补完 {len(missing) - len(failed)} 份"
                  + (f"，失败 {len(failed)} 份：{', '.join(str(d) for d in failed)}" if failed else ""))
            return 1 if failed else 0
        end = date.fromisoformat(args.until) if args.until else date.today()
        days, why, broken, data_last = pending_days(portal, database, end)
        print(f"  {why}")
        last = last_equity_day(database)
        if last is not None:
            row = equity_row(database, last)
            print(f"  最后一天 {last}：总资产 {row['total']:,.2f}，"
                  f"累计 {row['cum']:+.2%}，持仓 {row['holds']} 只")
        if broken:
            return 1
        if not days or args.status:
            return 0
        print(f"  待推进：{days[0]} ~ {days[-1]}，{len(days)} 天")
        if args.dry_run:
            for day in days:
                tail = " → 日报" if day == data_last else "（回放到过去，不写日报）"
                print(f"    {day}：build-universe → factors → trade{tail}")
            heal = selfheal_days(database, portal.trading_days(as_of=date.max))
            missing = report_days_missing(settings, heal)
            if missing:
                print(f"    收尾自愈：补 {len(missing)} 份缺的日报"
                      f"（{missing[0]} ~ {missing[-1]}，只补缺的，不重写）")
            return 0

        prev_day = last if last is not None else days[0]   # 第一天对照的就是账本停的那天
        for day in days:
            print(f"  [{day}]")
            # 动账之前先看这一天的行情厚不厚。放在**任何一步之前**：一旦 `--trade`
            # 写过，这一天就已经在账本里了，事后"再来一次"是重做交易而不是修正数据。
            have, prior = coverage(portal, day), coverage(portal, prev_day)
            ratio = coverage_shortfall(have, prior)
            if ratio < COVERAGE_FLOOR:
                # 标记只用 ASCII/中文，不用 ✗：Windows 控制台是 GBK，`✗` 编不出来会抛
                # UnicodeEncodeError——拒绝语被 traceback 顶掉，退出码也从 3 变成 1。
                # 与 `core/scheduler.py` 的 `[完成]`/`[跳过]` 同一套写法。
                print(f"  [停止] {day} 有行情的只有 {have:,} 只，前一交易日 {prev_day} 是 {prior:,} 只"
                      f"（{ratio - 1:+.1%}）。最近 260 天的自然落差是 -0.04% ~ +0.07%，"
                      "这个缺口不是市场，是取数缺了票。")
                print("    停下：这一天算出来的名次与成交都建在一个缩水的池子上，"
                      "而账本会照常往前、净值上看不出来。补齐行情后重跑这一天即可（幂等）。")
                return 3
            steps: list[tuple[str, list[str]]] = [
                ("build-universe", ["--build-universe", "--start", str(day), "--end", str(day),
                                    "--config", args.config]),
                ("factors", ["--factors", "--start", str(day), "--end", str(day),
                             "--config", args.config]),
                ("trade", ["--trade", "--start", str(day), "--end", str(day),
                           "--config", args.config]),
            ]

            def reopen() -> None:
                nonlocal database, portal
                database.close()
                database = Database.open(Path(settings.paths.database))
                # portal 自己攥着 `con`（`universe_history` / `industry_map` 都走它），
                # 不重建的话它指着一条关掉的连接——日报里的行业与池子会整段抛错，
                # 而抛出的位置在"账本已经写完"之后，最容易被当成账本的问题。
                portal = portal_for(settings, database)

            for name, step_args in steps:
                log_path = ROOT / "logs" / "paper" / f"{day}_{name}.log"
                code = run_step(name, step_args, log_path)
                if code:
                    print(f"  [失败] {day} 的 {name}（exit={code}）。这一天之后的状态不可信，停下：")
                    print(f"    先看 {log_path.relative_to(ROOT)}，确认那一天写到哪一步，"
                          "再决定是重跑该步还是从快照重建整本账。")
                    return code
                reopen()
                pool, ranks, _ = day_counts(database, day)
                # 退出码为 0 不等于干了活：缺数据时这几步会"跳过整天"并返回 0。
                if name == "build-universe" and pool <= 0:
                    print(f"  [空转] {day} 的 --build-universe 跑完了但入池 0 只（见日志）。"
                          "池子是空的，名次与下单都会跟着空转，停下。")
                    return 3
                if name == "factors" and ranks <= 0:
                    print(f"  [空转] {day} 的 --factors 跑完了但名次 0 行（见日志，"
                          "多半是缺财报快照）。空名次会让 --trade 变成空转，停下。")
                    return 3
            row = equity_row(database, day)
            if row.get("missing"):
                print(f"  [缺失] {day} 跑完了但没有净值记录：orders 没写 daily_equity，停下。")
                return 1
            print(f"    总资产 {row['total']:,.2f}  累计 {row['cum']:+.2%}  "
                  f"现金 {row['cash']:,.2f}  成交 {row['trades']} 笔  持仓 {row['holds']} 只"
                  f"  池 {pool} / 名次 {ranks} / 行情 {have}")
            # 「当日」只在**这一次**推进的日子就只有行情最后一天时出现。一次补很多天，
            # 即使最后一天正好是行情末日，那几天也全是"已经知道答案"的补算——
            # 台账里必须一眼能分开。第一版按 `day == 行情末日` 判，把 209 天回填的
            # 最后一天标成了「当日」，这是错的。
            note = f"池 {pool} / 名次 {ranks} / 成交 {row['trades']}"
            # 日报只在"这一批的最后一天正好是行情末日"时顺手写掉：那是正常推进，
            # 「当下」就是「那天」，报告里的持仓与成本才是对的。回放到过去的批次
            # 不写（理由见 `selfheal_days`）。成没成要落进台账——日报是一种停半年
            # 也没人发现的东西，唯一能让它被看见的地方就是这一行。
            if day == days[-1] == data_last:
                reported, report_note = write_report(settings, database, portal, day)
                if not reported:
                    note += f" / {report_note}"
            append_journal(journal, day, row, book, note,
                           tag="当日" if days[0] == data_last else "回填")
            prev_day = day
        # 最后回头把最近几天缺的补上。补很多天时不该每天重扫一遍，所以放在循环外面；
        # 失败只打印，不改这一轮的退出码——账本这一天已经写完了，日报不是账本的一部分。
        # （连"取交易日历"也包在 try 里：那句 `is` 也是 I/O，抛出点在账本写完之后，
        # 一旦漏出去，`paper_day` 会把"账本写好了、日报没写"报成"这一天失败"。）
        try:
            sweep_reports(settings, database, portal,
                          selfheal_days(database, portal.trading_days(as_of=date.max)))
        except Exception as exc:                  # noqa: BLE001 - 同上，日报不许改退出码
            print(f"  [报告失败] 自愈这一步没跑完：{type(exc).__name__}: {exc}")
    finally:
        database.close()
        lock.release()
    print(f"台账已追加：{journal}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
