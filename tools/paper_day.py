# Copyright https://aquantai.hongsu.top/

"""纸面盘每日一键：**补行情缓存 → 推进账本 → 写一行运行日志**。

这个脚本只做编排，不做任何策略判断。它存在的原因是那条失败模式已经有名字了：

    2026-11-16 那天，若有人用 `python main.py --schedule` 起常驻（不给 `--config`），
    调度器读的是 `config.yaml`——基线口径（滑点 8bp、限价单关、除权 sell）。
    它会照常写 `data_store/aquant.db`，每天一行净值，**看不出任何异常**。
    而那本账前 209 天跑的是已采纳口径（10.3a + 9.3a）。

所以每日入口只留一个，且它的配置路径是**写死的缺省值**：不传 `--config` 也跑对，
传错会被 `paper_step` 的口径守卫当场拒绝（它比对 `ADOPTED_CALIBER`，不是比对它自己
读的那份文件——后者恒等）。

两步的顺序不能换，且**第一步失败就停**：`paper_step` 只看"库里最后一天"与"行情最后一天"，
两者相等时它说的是"没有新的一天"、exit 0，与周末节假日完全同形。把"取数失败"交给它
去判，最终表现是一行绿色的"成功"——这个判断必须留在 `ensure_cache` / `sync_cache` 的
返回码上。

第三件：**机器睡着**。落缓存与推账本都要跑一阵，而笔记本用电池时的空闲睡眠可能是十几分钟——
前者是任务，后者是操作系统的策略，两者互不相干。2026-11-17 的首次无人值守就死在
这里（见 `keep_awake()` 上的注释）。只能由本进程自己在跑的时候把"别睡"这件事说出来。

而 2026-11-18 又死了一次，形态不同：机器 **15:41:48 就睡了，22:23:23 才醒**，19:00 整段
落在睡眠里，任务一次都没被启动（`LastRunTime` 仍是前一天）。两件事因此写进日程表：

    ① 19:00 那个时点改成一个**窗口**（19:00 起每 30 分钟一次，到 23:00），这台机器
       22:23 醒的，按窗口算 22:30 就该补上；
    ② `--skip-if-done` 让窗口里"已经跑完"的那几次**安静退出**，不写运行记录——
       否则一晚九行"仍停在 X"，真正的记录会被自己淹掉。

`StartWhenAvailable` 也不是靠山。实测两件事：它**会**补跑，但晚——22:23:27 唤醒，
22:29:23 才启动；而且它与人工补跑毫无互斥意识：那晚两条链并行了两分钟，各往
`data_store/cache` 写同一个日子。所以 `paper_day` 自己拿一把取数锁
（`logs/paper/paper_day.lock`，与 `paper_step` 的账本锁是两把）。

用法：
    python tools/paper_day.py                   补行情并推进到今天
    python tools/paper_day.py --no-fetch        行情已经补过，只推进
    python tools/paper_day.py --status          只看还差几天，什么都不做
    python tools/paper_day.py --until 2026-11-16 只推进到这一天
    python tools/paper_day.py --skip-if-done    已经到最新交易日就立刻退出（给窗口用）
    python tools/paper_day.py --source exchange 计划任务用的写法（行情来自交易所公开数据源）

取数走 AQuantAI 自己的交易所通道（`python -m data.update`）：先补
`paths.raw_cache`，补数失败在截止时间之前安静退出（退出码 3，不写运行记录，
窗口下一跳再问），过了截止时间就记一行失败；补数成功才推进账本。

退出码：0 = 推进成功（含"没有新的一天"）；1 = 状态异常/推进失败；2 = 配置被拒；
3 = 等待取数（截止前）。
"""
from __future__ import annotations

import argparse
import atexit
import os
import subprocess
import sys
import time
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.scheduler import ProcessLock, SchedulerLocked       # noqa: E402
from core.settings import load_settings                  # noqa: E402
from data.cache import ParquetStore                      # noqa: E402
from data.update import last_cached                      # noqa: E402
from database.db import Database                         # noqa: E402
from tools import paper_step                             # noqa: E402

# 缺省就是生产账本的那份配置。**不要改成 config.yaml**：那是基线口径。
DEFAULT_CONFIG = "data_store/paper.yaml"
DAY_LOG = ROOT / "logs" / "paper" / "day_log.md"
# 取数锁。**与 `paper_step` 的 `scheduler.lock` 是两把不同的锁**：那把守账本写入，
# 这把守"同一时刻只一个人在取/写缓存"。拿同一把会死锁——这里是父进程，
# `paper_step` 是它的子进程。
DAY_LOCK = ROOT / "logs" / "paper" / "paper_day.lock"
# 纸面盘 19:30 起（末跳 23:00）。截止定在 23:15，是为了让末跳那次"补数失败"能被
# 记成失败，而不是窗口静悄悄结束、账本停在原地而没人知道。
DATA_UPDATE_DEADLINE = dt_time(23, 15)
WAITING = 3


def last_day(database_path: Path) -> date | None:
    """账本停在哪儿。只读打开，读不到就是 None。"""
    if not database_path.exists():
        return None
    database = Database.open(database_path)
    try:
        return paper_step.last_equity_day(database)
    finally:
        database.close()


def already_done(before: date | None, target: date) -> str | None:
    """账本已经在"这一天该在的位置"就返回一句说明，否则 None。

    为什么需要它：这台笔记本一天里大半时间在睡。19:00 那一次被睡眠吞掉之后，唯一
    能补救的是**在一个窗口里反复试**；而反复试的每一次都必须能在"已经跑完"时安静
    退出——否则 `day_log.md` 一晚会被写九行"仍停在 X"，真正那一次就被淹掉了。

    判据只认两件事：账本比目标日旧；以及目标日不是交易日时退到上一个工作日。
    节假日（国庆之类）当天仍会记一行"仍停在昨天"——**这是可接受的代价**：多一行
    噪声，好过漏一天账。反过来若把节假日也猜进去，就得维护一张假日表，猜错一次
    就是静默漏跑。
    """
    if before is None:
        return None                       # 空账本总是要跑
    if before >= target:
        return f"账本已在 {before}，不早于 {target}"
    day = target
    while day.weekday() >= 5:             # 周六/周日退到周五
        day -= timedelta(days=1)
    if before >= day:
        return f"账本已在 {before}，{target} 非交易日"
    return None


def sync_cache(until: date, log: Path, config: str = DEFAULT_CONFIG) -> int:
    """用交易所公开数据源把行情补到 `until`。完整输出追加进 `logs/paper/data_update.log`。

    追加而不是覆盖：一个窗口里可能跳好几次（撞锁、源端暂时不可达），每次一段、带时间戳，
    事后能看出是哪一跳成的。返回码就是子进程返回码——**非 0 一律不许推进账本**。
    """
    started = time.monotonic()
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} update --end {until} ===\n")
        handle.flush()
        proc = subprocess.run(
            [sys.executable, "-u", "-m", "data.update", "--end", str(until),
             "--config", config],
            cwd=str(ROOT), stdout=handle, stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    spent = time.monotonic() - started
    print(f"  1) 补行情 exit={proc.returncode}  {spent:5.1f}s  → {log.name}")
    return proc.returncode


def ensure_cache(settings, until: date, config: str = DEFAULT_CONFIG) -> tuple[int, str]:
    """保证本地行情缓存完成增量更新。返回 (退出码, 写进日志的短语)。"""
    code = sync_cache(until, ROOT / "logs" / "paper" / "data_update.log", config)
    if code != 0:
        return code, f"补行情 exit={code}"
    last = data_frontier(settings)
    if last is None:
        return 1, "读不到行情缓存"
    return 0, f"行情到 {last}"


# Windows 的空闲睡眠会把整条链冻在半路上。2026-11-17 就是这么坏掉的：19:00 起跑，
# 19:12:09 系统记下"正在进入睡眠状态，睡眠原因: Battery"，20:28:51 才醒；醒来时所有
# 网络连接都是死的（`[WinError 10053]` 成片），进程最终以 `0xC000013A` 退出，
# 账本一天没动。**任务计划拦不住 OS 睡眠**——那不是"任务没启动"，是"机器睡了"，
# 在 `schtasks /query` 的输出里与"跑得很慢"完全同形。所以这里主动挂一个电源请求。
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake() -> bool:
    """向系统声明"这段时间别睡"，返回是否挂上（非 Windows 恒为 False）。

    只防**空闲睡眠**：用户合盖 / 手动睡眠不拦，那是人的决定。也不要 `ES_DISPLAY_REQUIRED`
    ——无人值守的机器不需要亮屏，多一个副作用就多一个解释不清的现象。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
    except Exception:  # noqa: BLE001 - 拿不到电源请求也不该挡住这一天的推进
        return False


def release_awake() -> None:
    """还掉电源请求。进程退出时系统本来也会还，写出来只是不依赖那个副作用。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:  # noqa: BLE001 - 还不上就交给进程退出
        pass


def data_frontier(settings) -> date | None:
    """行情缓存里最后一天。读一列 1,294 万行，约 1.5 秒。

    为什么值得花这 1.5 秒：`day_log.md` 的"说明"原来只有一句 `账本 仍停在 X`，它把
    三种完全不同的处境写成了同一行——周末、法定节假日、**源端还没把今天的数据放出来**。
    把行情末日记进去之后，`运行日` 与 `行情到` 两个数并排，落后几天一眼能数出来。
    这是这一行日志里唯一能对上账的外部事实。
    """
    try:
        store = ParquetStore(settings.paths.raw_cache or settings.paths.data_store)
        return last_cached(store)
    except Exception:  # noqa: BLE001 - 拿不到就是拿不到，不能把整轮带塌
        return None


def book_of(settings) -> str:
    """这本账叫什么。拿不到就是空串——一行日志不该把整轮带塌。"""
    try:
        return paper_step.book_name(settings)
    except Exception:  # noqa: BLE001 - 只有日志要用它
        return ""


def self_check(settings) -> tuple[str, int]:
    """推进完就地把台账与净值库对一遍。返回 (写进日志的短语, 退出码)。

    为什么不让它等第二天：这一天刚写完，出错的原因还在手边。而它抓的恰恰是
    **只在两处产物对照里才看得见**的错——两个写者各追加一次、推到一半崩掉留了
    一天没人记、某一行现金与市值加起来不等于总资产。这三种都不会让 `paper_step`
    报错，也都不会让任何测试变红。
    """
    from tools import paper_check

    try:
        journal = paper_check.read_journal(paper_step.journal_for(settings))
        ledger = paper_check.equity_days(Path(settings.paths.database))
        problems = paper_check.audit(journal, ledger)
    except Exception as exc:  # noqa: BLE001 - 自检自己坏了，不等于账本坏了
        return f"自检没跑成（{type(exc).__name__}）", 0
    if problems:
        for problem in problems:
            print(f"  [失败] {problem}")
        return f"自检 {len(problems)} 处对不上", 1
    return "自检通过", 0


def append_day_log(run_day: date, note: str, code: int) -> None:
    """第一列是**跑的那一天**（`date.today()`），不是推进到的那一天。

    两者平时相等，只有两种情况会分开，而恰好都是最需要看清楚的时候：
    ① `--until` 指到过去（回放/演练）；② 17-19 点那次没跑成、由
    `StartWhenAvailable` 在次日早晨补跑——那时"我今天跑了一次"与"推进到哪天"
    是两个不同的日子，用一个数去写会让人以为是两次运行。推进到哪天看后面的
    `行情到 …；账本 …` 两列。
    """
    if not DAY_LOG.exists():
        DAY_LOG.parent.mkdir(parents=True, exist_ok=True)
        DAY_LOG.write_text(
            "# 纸面盘每日运行记录\n\n"
            "每跑一次 `tools/paper_day.py` 一行。它记的是**这一次编排**的结果，"
            "逐日的净值与成交在 `logs/paper_journal.md`。\n\n"
            "第一列是**跑的那一天**，不是推进到的那一天：`--until` 指到过去、或关机后"
            "由 `StartWhenAvailable` 在次日早晨补跑时，两者会分开。推进到哪天看说明里的"
            "`行情到 …；账本 …`。\n\n"
            "| 运行日 | 结果 | 说明 |\n|---|---|---|\n",
            encoding="utf-8")
    with DAY_LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"| {run_day} | {'成功' if code == 0 else f'失败({code})'} | {note} |\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="纸面盘每日一键：补行情 → 推进账本")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"纸面盘配置，缺省 {DEFAULT_CONFIG}（不要指向 config.yaml）")
    parser.add_argument("--until", default=None, help="推进到哪一天，缺省今天")
    parser.add_argument("--no-fetch", action="store_true", help="跳过补行情，只推进账本")
    parser.add_argument("--status", action="store_true", help="只看状态，什么都不做")
    parser.add_argument("--skip-if-done", action="store_true",
                        help="账本已到最新交易日就立刻退出：不取数、不写运行记录")
    parser.add_argument("--source", choices=["exchange"], default="exchange",
                        help="行情来源，只有 exchange：交易所公开数据源"
                             "（计划任务里已写死这个参数，保留以免改任务）")
    args = parser.parse_args(argv)

    os.chdir(ROOT)                       # 任务计划程序的 cwd 是 System32，路径全靠 ROOT
    until = date.fromisoformat(args.until) if args.until else date.today()
    settings = load_settings(args.config)
    database_path = Path(settings.paths.database)
    print(f"纸面盘每日  运行日 {date.today()}  推进到 {until}  配置 {Path(args.config).name}")
    print(f"  口径：{settings.caliber_line()}")
    print(f"  账本：{database_path}")

    before = last_day(database_path)
    if before is not None:
        print(f"  账本停在 {before}")

    # 窗口里"已经跑完"的那几次要在这里停住：不取数、不写运行记录、也不占电源请求。
    # 位置在 `keep_awake` 之前是有意的——一次 0.1 秒的空转没必要去挂电源请求。
    if args.skip_if_done and not args.status:
        done = already_done(before, until)
        if done:
            print(f"  跳过：{done}（--skip-if-done：不取数、不写运行记录）")
            return 0

    if args.status:
        return paper_step.main(["--config", args.config, "--status", *(
            ["--until", str(until)] if args.until else [])])

    if not args.no_fetch:
        print(f"  1) 补行情    交易所公开数据源（{args.source}）")

    # 这一把守的是**取数**。`paper_step` 自己那把 `scheduler.lock` 只守账本写入，
    # 而两条并行的链在写账本之前先各自补了一遍同一天的行情——2026-11-18 就是这样：
    # 人工补跑 22:27:24 起，`StartWhenAvailable` 22:29:23 又补跑一次，两条链同时往
    # `data_store/cache` 写同一个日子（缓存写入不是原子的）。
    lock = ProcessLock(DAY_LOCK)
    try:
        lock.acquire()
    except SchedulerLocked as exc:
        print("  另一个 paper_day 正在跑，本次什么都不做：")
        print(f"  {exc}")
        return 0

    try:
        # 防睡眠必须在补数之前挂上：增量更新要轮询全市场股票，耗时可能较长。
        awake = keep_awake()
        atexit.register(release_awake)
        print(f"  防睡眠：{'已挂上电源请求' if awake else '没挂上（非 Windows 或接口不可用）'}")

        sync_note = None
        if not args.no_fetch:
            cache_code, sync_note = ensure_cache(settings, until, args.config)
            if cache_code != 0:
                if datetime.now().time() < DATA_UPDATE_DEADLINE:
                    print(f"  {sync_note}：截止 {DATA_UPDATE_DEADLINE:%H:%M} 前不写运行记录，等下一跳")
                    return WAITING
                print(f"  {sync_note}：**不推进账本**。明细 logs/paper/data_update.log")
                append_day_log(date.today(),
                               f"{book_of(settings)} 补行情失败（{sync_note}）；账本未推进", 1)
                return 1

        code = paper_step.main(["--config", args.config, *(
            ["--until", str(until)] if args.until else [])])

        after = last_day(database_path)
        moved = (f"{before} → {after}" if before != after else f"仍停在 {after}")
        cache_last = data_frontier(settings)
        check_note, check_code = self_check(settings)
        # `--no-fetch` 的重跑如果照写"补行情"，那一行就是在说一次没发生过的取数：
        # 两种情形（真跑过且成功 / 根本跳过）在日志里必须长得不一样。
        fetch_note = ("补行情 未跑（--no-fetch）" if args.no_fetch
                      else f"补行情（{args.source}）；{sync_note}")
        # 账本名进说明，是因为 `day_log.md` 只有**一个文件**：在 `_drill` 上演练一次，
        # 那一行会与生产的那行并排躺在一起，没有账本名就分不出是谁。
        note = (f"{book_of(settings)} {fetch_note}；"
                f"行情到 {cache_last or '读不到'}；账本 {moved}；{check_note}")
        append_day_log(date.today(), note, code or check_code)
        print(f"  3) 推进账本 exit={code}  账本 {moved}  行情到 {cache_last or '读不到'}"
              f"  {check_note}")
        return code or check_code
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
