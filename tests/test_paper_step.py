# Copyright https://aquantai.hongsu.top/

"""`tools/paper_step.py` 的四条守卫：账本命名、待推进日子的判定、失败即停、台账的性质列。

为什么这些值得单独立测试：这个脚本**不产生任何信号**，它只决定"哪几天该往前推"。
它的错法全是很安静的那种——
- 把判据账本（`bt_*` / `replay*`）当成生产库推进：那几天会被覆盖写，历史结论不可复现；
- 日历断档时"接着推"：7.6.1 的调仓锚点是日历里的第 N 天，跳一天就换了锚点；
- 账本最后一天不在日历里还硬跑：说明看错了库或数据被改过，推下去只会把错叠加；
- 回填的日子与"当日"的日子在台账里长得一样：将来有人会把补算当成了事先不知道答案的记录。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import paper_step

CAL = [date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 31), date(2026, 1, 5)]


class _Conn:
    def __init__(self, last):
        self._last = last

    def execute(self, sql, params=()):        # noqa: ARG002 - 只认那一条 SQL
        return self

    def fetchone(self):
        return (None if self._last is None else str(self._last),)


class _Db:
    def __init__(self, last):
        self.conn = _Conn(last)


class _Portal:
    def __init__(self, days):
        self._days = list(days)

    def trading_days(self, as_of=None):        # noqa: ARG002
        return list(self._days)


def _settings(store: str, database: str | None = None):
    return SimpleNamespace(paths=SimpleNamespace(
        data_store=Path(store),
        database=Path(database) if database else Path(store) / "aquant.db",
    ))


# ====================================================================== 账本命名
def test_production_root_is_named_not_by_its_folder():
    """`data_store` 根下的库叫「生产库」，不能印成一行 `data_store：池 …`。"""
    book = paper_step.book_name(_settings(str(Path("workspace") / "data_store")))
    assert book == "生产库"


def test_experiment_book_keeps_its_folder_name_so_frozen_prefix_still_bites():
    """实验账本仍用目录名——冻结前缀（`bt_` / `replay` …）就挂在这个名字上。"""
    book = paper_step.book_name(_settings(str(Path("workspace") / "data_store" / "bt_band_d")))
    assert book == "bt_band_d"
    assert book.startswith(paper_step.FROZEN_PREFIXES)


# ====================================================================== 待推进的日子
def test_days_start_right_after_the_last_equity_day():
    days, why, broken, data_last = paper_step.pending_days(_Portal(CAL), _Db(date(2025, 12, 30)),
                                                           date(2026, 1, 5))
    assert not broken
    assert days == [date(2025, 12, 31), date(2026, 1, 5)]
    assert data_last == date(2026, 1, 5)
    assert "还差 2 天" in why


def test_at_the_frontier_there_is_nothing_to_do_and_that_is_not_an_error():
    days, why, broken, _ = paper_step.pending_days(_Portal(CAL), _Db(date(2026, 1, 5)),
                                                   date(2026, 1, 5))
    assert days == [] and not broken
    assert "没有新的一天" in why


def test_a_duplicated_or_unsorted_calendar_stops_instead_of_skipping():
    """日历重复/乱序会让"最后一个交易日的下一天"指错日子，必须先停。

    这里**只测查得出来的那一种**：行情缓存里缺一天查不出来（没有第二份权威日历），
    但重复与乱序查得出来——而这两种恰恰会让 `calendar.index(last) + 1` 指错。
    """
    dup = [date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 30), date(2026, 1, 5)]
    days, why, broken, _ = paper_step.pending_days(_Portal(dup), _Db(date(2025, 12, 29)),
                                                   date(2026, 1, 5))
    assert days == [] and broken
    assert "严格递增" in why


def test_a_ledger_day_outside_the_calendar_refuses_to_run():
    days, why, broken, _ = paper_step.pending_days(_Portal(CAL), _Db(date(2026, 2, 1)),
                                                   date(2026, 2, 1))
    assert days == [] and broken
    assert "不在交易日历" in why


def test_an_empty_calendar_is_an_error_not_an_empty_plan():
    days, why, broken, data_last = paper_step.pending_days(_Portal([]), _Db(date(2026, 1, 5)),
                                                           date(2026, 1, 5))
    assert days == [] and broken and data_last is None
    assert "一个交易日都没有" in why


def test_a_replayed_day_is_not_counted_as_the_data_frontier():
    """`--until` 指到过去时，被回放的那一天不许等于"行情末日"。

    `data_last` 有两个用途：判断"还有没有新的一天"，以及给台账标「当日」/「回填」。
    如果按 `end` 截断，回放日正好等于截断后的末日，台账就会把一次**有答案的回放**
    记成"事先不知道答案"。演练里就这么错过一次：`--until 2026-08-10` 的那一行，
    明明行情已经到 2026-11-13 了，却被标成「当日」。
    """
    cal = [date(2026, 8, 6), date(2026, 8, 7), date(2026, 8, 10), date(2026, 11, 13)]
    days, why, broken, data_last = paper_step.pending_days(
        _Portal(cal), _Db(date(2026, 8, 7)), date(2026, 8, 10))
    assert days == [date(2026, 8, 10)] and not broken
    assert data_last == date(2026, 11, 13)      # 行情真正的末日，不是 --until
    assert days[0] != data_last                 # 于是这一行会标成「回填」


# ====================================================================== 台账
def test_journal_marks_backfilled_days_apart_from_live_ones(tmp_path):
    path = tmp_path / "journal.md"
    row = {"total": 50601.55, "cum": 0.012, "cash": 6021.55, "market": 44580.0,
           "trades": 0, "holds": 6}
    paper_step.append_journal(path, date(2025, 12, 30), row, "生产库", "池 1 / 名次 1",
                              tag="回填")
    paper_step.append_journal(path, date(2026, 11, 13), row, "生产库", "池 1 / 名次 1",
                              tag="当日")
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith("| 2")]
    assert lines[0].startswith("| 2025-12-30 | 回填 |")
    assert lines[1].startswith("| 2026-11-13 | 当日 |")
    assert "当日" in path.read_text(encoding="utf-8")       # 表头把两种性质写清了


# ====================================================================== 冻结前缀
def test_a_frozen_book_is_refused_before_anything_is_opened():
    """判据账本在打开数据库**之前**就被挡住（否则 `--status` 也读不到、更别提推进）。"""
    cfg = Path(__file__).resolve().parents[1] / "data_store" / "bt_band_d.yaml"
    if not cfg.exists():
        pytest.skip("实验配置不在，跳过对真实文件的检查")
    assert paper_step.main(["--config", str(cfg), "--status"]) == 2


# ====================================================================== 口径守卫
def _caliber(slippage=0.0, limit=True, sides="both", action="dividend"):
    """一份口径字典，形状同 `Settings.execution_caliber()`。"""
    return {"slippage_rate": slippage, "limit_orders": limit,
            "limit_orders_sides": sides, "corporate_action": action}


def test_the_adopted_caliber_matches_itself():
    assert paper_step.caliber_gap(_caliber()) == []


def test_a_baseline_config_is_reported_key_by_key():
    """回落到基线时，差的是**哪三个键**必须逐条说出来——只说"口径不一致"改不了。"""
    gap = paper_step.caliber_gap(_caliber(0.0008, False, "both", "sell"))
    assert len(gap) == 3
    assert any("slippage_rate" in g for g in gap)
    assert any("limit_orders" in g for g in gap)
    assert any("corporate_action" in g for g in gap)


def test_one_deviating_key_is_enough_to_refuse():
    """只差一处也是差：三个键各有缺省值，漏掉一个就悄悄退回基线。"""
    assert paper_step.caliber_gap(_caliber(action="sell")) != []


def test_a_missing_key_counts_as_a_difference_not_a_pass():
    """缺键不能算"相等"：`have.get(key)` 为 None 时也必须报出来。"""
    assert paper_step.caliber_gap({"slippage_rate": 0.0}) != []


def test_the_live_config_on_disk_runs_the_adopted_caliber():
    """`data_store/paper.yaml` 就是生产账本的配置：它必须与决策记录逐项相等。

    这一条替代不了"人看一眼"，但它能在有人把生产配置指向 `config.yaml` 的那一天
    把 diff 变成红色——那是唯一一个会让两套口径混进同一本账的入口。
    """
    cfg = Path(__file__).resolve().parents[1] / "data_store" / "paper.yaml"
    if not cfg.exists():
        pytest.skip("生产配置不在，跳过")
    from core.settings import load_settings

    settings = load_settings(cfg)
    assert paper_step.caliber_gap(paper_step.caliber_of(settings)) == []
    # 而且它指向生产库本身：路径一旦被改到别处，推进的就不是那本账了。
    assert settings.paths.database.name == "aquant.db"
    assert settings.paths.database.parent == settings.paths.data_store


def test_the_daily_driver_defaults_to_the_production_config():
    """每日入口的缺省配置只能是 `data_store/paper.yaml`。

    它默认成 `config.yaml` 的那一天，常驻任务会从某天起静默换口径——
    209 天一个口径、之后另一个口径，两段在同一本账里，净值上看不出来。
    """
    from tools import paper_day

    assert paper_day.DEFAULT_CONFIG == "data_store/paper.yaml"
    assert paper_day.DEFAULT_CONFIG != "config.yaml"


def _paper_day_run(monkeypatch, tmp_path, *, sync_code=0, sync_note=None,
                   deadline="after", no_fetch=False, done=date(2026, 11, 13),
                   frontier=date(2026, 11, 16)):
    from datetime import date as date_cls, time
    from types import SimpleNamespace

    from tools import paper_day

    events: list[str] = []
    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "keep_awake", lambda: True)
    monkeypatch.setattr(paper_day.atexit, "register", lambda func: None)
    monkeypatch.setattr(paper_day, "DAY_LOCK", tmp_path / "paper_day.lock")
    monkeypatch.setattr(paper_day, "load_settings", lambda path: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "aquant.db", data_store=tmp_path),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: done)

    def fake_ensure(settings, until, config):
        events.append(f"sync:{until}")
        note = sync_note if sync_note is not None else (
            f"行情到 {frontier}" if sync_code == 0 else f"补行情 exit={sync_code}")
        return sync_code, note

    monkeypatch.setattr(paper_day, "ensure_cache", fake_ensure)
    monkeypatch.setattr(paper_day, "DATA_UPDATE_DEADLINE",
                        time.max if deadline == "before" else time.min)
    monkeypatch.setattr(paper_day.paper_step, "main",
                        lambda argv: events.append("advance") or 0)
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: frontier)
    monkeypatch.setattr(paper_day, "self_check", lambda settings: ("自检通过", 0))
    monkeypatch.setattr(paper_day, "append_day_log",
                        lambda day, note, code: events.append(f"log:{code}:{note}"))
    argv = ["--until", "2026-11-16"]
    if no_fetch:
        argv.append("--no-fetch")
    code = paper_day.main(argv)
    return code, events


def test_a_failed_update_waits_quietly_before_the_deadline(monkeypatch, tmp_path):
    """补行情失败时，窗口里的早期跳次只能等：不推进、不写运行记录。"""
    code, events = _paper_day_run(monkeypatch, tmp_path, sync_code=1, deadline="before")
    assert code == 3
    assert events == ["sync:2026-11-16"]


def test_a_failed_update_fails_loudly_after_the_deadline(monkeypatch, tmp_path):
    """过了截止时间仍未补到行情必须记一行失败，而且一行账都不许推。"""
    code, events = _paper_day_run(monkeypatch, tmp_path, sync_code=1, deadline="after")
    assert code == 1
    assert "advance" not in events
    assert any(e.startswith("log:1:") and "补行情失败" in e and "未推进" in e for e in events)


def test_exchange_source_advances_on_a_cache_that_catches_up(monkeypatch, tmp_path):
    """补行情成功后才推进账本，运行记录写明补行情来源与缓存末日。"""
    code, events = _paper_day_run(monkeypatch, tmp_path)
    assert code == 0
    assert any(e.startswith("sync:") for e in events)
    assert "advance" in events
    assert any(e.startswith("log:0:") and "补行情（exchange）" in e and "行情到 2026-11-16" in e
               for e in events)


def test_the_cache_is_updated_before_advancing(monkeypatch, tmp_path):
    """顺序不能换：补数必须在推进之前，否则账本读的是旧缓存。"""
    code, events = _paper_day_run(monkeypatch, tmp_path)
    assert code == 0
    assert events.index("sync:2026-11-16") < events.index("advance")


def test_no_fetch_does_not_update_the_cache(monkeypatch, tmp_path):
    """`--no-fetch` 是"数据已经到位，只推进"，不该顺手再跑一次补行情。"""
    code, events = _paper_day_run(monkeypatch, tmp_path, no_fetch=True)
    assert code == 0
    assert not any(e.startswith("sync:") for e in events)
    assert "advance" in events


def _ensure_cache(monkeypatch, *, frontier, sync_code=0):
    from datetime import date as date_cls

    from tools import paper_day

    calls: list[tuple] = []
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: frontier)
    monkeypatch.setattr(paper_day, "sync_cache",
                        lambda until, log, config: calls.append((until, log.name, config)) or sync_code)
    code, note = paper_day.ensure_cache(None, date_cls(2026, 11, 16), "data_store/paper.yaml")
    return code, note, calls


def test_ensure_cache_runs_the_update_and_reports_the_frontier(monkeypatch):
    from datetime import date as date_cls

    code, note, calls = _ensure_cache(monkeypatch, frontier=date_cls(2026, 11, 16))
    assert code == 0 and note == "行情到 2026-11-16"
    assert calls == [(date_cls(2026, 11, 16), "data_update.log", "data_store/paper.yaml")]


def test_ensure_cache_propagates_an_update_failure(monkeypatch):
    code, note, calls = _ensure_cache(monkeypatch, frontier=None, sync_code=1)
    assert (code, note) == (1, "补行情 exit=1")
    assert len(calls) == 1


def test_ensure_cache_refuses_an_unreadable_cache(monkeypatch):
    code, note, calls = _ensure_cache(monkeypatch, frontier=None)
    assert (code, note) == (1, "读不到行情缓存")
    assert len(calls) == 1


# ============================================================== 运行记录
def test_the_daily_run_asks_the_system_not_to_sleep(monkeypatch, tmp_path):
    """落缓存要走上千次请求，这段时间机器不许睡着。

    2026-11-17 首次无人值守：19:00 起跑，`Kernel-Power` 19:12:09 记下
    "系统正在进入睡眠状态。睡眠原因: Battery"，20:28:51 才恢复。醒来时所有网络连接
    都是死的（`[WinError 10053]` 成片），进程以 `0xC000013A` 退出，账本一天没动。
    任务计划管不了 OS 睡眠，所以这个请求必须由进程自己挂上，而且要**在落缓存之前**。
    """
    from datetime import date, time
    from types import SimpleNamespace

    from tools import paper_day

    order: list[str] = []
    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "keep_awake",
                        lambda: order.append("awake") or True)
    monkeypatch.setattr(paper_day.atexit, "register", lambda func: None)
    monkeypatch.setattr(paper_day, "DAY_LOCK", tmp_path / "paper_day.lock")
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "aquant.db", data_store=tmp_path),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 11, 13))
    monkeypatch.setattr(paper_day, "ensure_cache",
                        lambda settings, until, config: order.append("sync") or (
                            0, "行情到 2026-11-17"))
    monkeypatch.setattr(paper_day, "DATA_UPDATE_DEADLINE", time.min)
    monkeypatch.setattr(paper_day.paper_step, "main", lambda argv: 0)
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: date(2026, 11, 17))
    monkeypatch.setattr(paper_day, "self_check", lambda settings: ("自检通过", 0))
    monkeypatch.setattr(paper_day, "append_day_log", lambda day, note, code: None)

    assert paper_day.main(["--until", "2026-11-17"]) == 0
    assert order == ["awake", "sync"]            # 挂电源请求在落缓存之前，不在之后


def test_a_status_peek_does_not_hold_the_power_request(monkeypatch):
    """`--status` 几秒钟就退出，不该为一个提示挂上系统级电源请求。"""
    from datetime import date
    from types import SimpleNamespace

    from tools import paper_day

    held: list[str] = []
    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "keep_awake", lambda: held.append("awake") or True)
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database="x.db", data_store="."),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 11, 16))
    monkeypatch.setattr(paper_day.paper_step, "main", lambda argv: 0)

    assert paper_day.main(["--status"]) == 0
    assert held == []


def test_keep_awake_never_raises_and_says_what_it_did():
    """这个调用只能"成或不成"，不能把一天带塌；返回值要能当场读出来。"""
    from tools import paper_day

    assert isinstance(paper_day.ES_CONTINUOUS, int) and paper_day.ES_CONTINUOUS > 0
    got = paper_day.keep_awake()
    assert isinstance(got, bool)
    paper_day.release_awake()                    # 测试进程自己还回去，不留副作用


def test_the_day_log_records_how_far_the_data_reached(monkeypatch, tmp_path):
    """运行记录里必须同时有"账本停在哪"与"行情到哪"。

    只写前者的话，周末、法定节假日、源端还没把今天的数据放出来——三种处境在日志里
    长得一模一样，而它们的动作完全不是一回事（都不用动 / 都不用动 / 去看同步日志）。
    记上"行情到"之后，`运行日` 与它并排，落后几天一眼数得出来。
    """
    from datetime import date
    from types import SimpleNamespace

    from tools import paper_day

    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "aquant.db", data_store=tmp_path),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 11, 13))
    monkeypatch.setattr(paper_day, "ensure_cache",
                        lambda settings, until, config: (0, "行情到 2026-11-13"))
    monkeypatch.setattr(paper_day.paper_step, "main", lambda argv: 0)
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: date(2026, 11, 13))
    logged: list[str] = []
    monkeypatch.setattr(paper_day, "append_day_log",
                        lambda day, note, code: logged.append(note))

    assert paper_day.main(["--until", "2026-11-16"]) == 0
    assert "行情到 2026-11-13" in logged[0]
    assert "仍停在 2026-11-13" in logged[0]


def test_a_no_fetch_rerun_does_not_claim_it_fetched(monkeypatch, tmp_path):
    """`--no-fetch` 的重跑不许在运行记录里写"补行情（exchange）"。

    两种事在日志里必须长得不一样：**真补过行情**与 **根本没碰**（`--no-fetch`）。
    写成同一个样子，读日志的人就会以为行情刚到过——而这恰好是判断"能不能推进"的
    第一条依据。
    """
    from datetime import date
    from types import SimpleNamespace

    from tools import paper_day

    logged: list[str] = []

    def must_not_fetch(*args, **kwargs):
        raise AssertionError("`--no-fetch` 不许跑补行情")

    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "keep_awake", lambda: True)
    monkeypatch.setattr(paper_day.atexit, "register", lambda func: None)
    monkeypatch.setattr(paper_day, "DAY_LOCK", tmp_path / "paper_day.lock")
    monkeypatch.setattr(paper_day, "ensure_cache", must_not_fetch)
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "aquant.db", data_store=tmp_path),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 11, 17))
    monkeypatch.setattr(paper_day.paper_step, "main", lambda argv: 0)
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: date(2026, 11, 17))
    monkeypatch.setattr(paper_day, "append_day_log",
                        lambda day, note, code: logged.append(note))

    assert paper_day.main(["--no-fetch", "--until", "2026-11-17"]) == 0
    assert "未跑（--no-fetch）" in logged[0]
    assert "补行情（exchange）" not in logged[0]


def test_the_run_day_is_the_day_it_ran_not_the_day_it_advanced_to(monkeypatch, tmp_path):
    """第一列记**跑的那一天**，说明里带**账本名**。

    两件事都是给同一个场景准备的：`day_log.md` 只有一个文件，而 `--until` 指到过去
    （演练、回放）或关机后由 `StartWhenAvailable` 在次日早晨补跑时，"我今天跑了一次"
    与"推进到哪一天"是两个不同的数。用被推进的那一天写第一列，那天跑了两遍就会
    看起来像两天各跑一遍；不写账本名，一次 `_drill` 演练的痕迹会挂在生产运行记录里。
    """
    from datetime import date
    from types import SimpleNamespace

    from tools import paper_day

    seen: list[tuple] = []
    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "keep_awake", lambda: True)
    monkeypatch.setattr(paper_day.atexit, "register", lambda func: None)
    monkeypatch.setattr(paper_day, "DAY_LOCK", tmp_path / "paper_day.lock")
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "bt_x" / "aquant.db",
                              data_store=tmp_path / "bt_x"),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 8, 7))
    monkeypatch.setattr(paper_day, "ensure_cache",
                        lambda settings, until, config: (0, "行情到 2026-11-13"))
    monkeypatch.setattr(paper_day.paper_step, "main", lambda argv: 0)
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: date(2026, 11, 13))
    monkeypatch.setattr(paper_day, "append_day_log",
                        lambda day, note, code: seen.append((day, note)))

    assert paper_day.main(["--config", "data_store/_drill.yaml",
                           "--until", "2026-08-10"]) == 0
    run_day, note = seen[0]
    assert run_day == date.today()          # 不是 2026-08-10
    assert note.startswith("bt_x ")         # 账本名在最前面


# ========================================================== 19 点的窗口与安静退出
def test_the_window_skips_only_when_the_book_is_already_where_it_should_be():
    """窗口里那几次重复触发靠这个判据退出，所以两头都得验。

    2026-11-18：机器 15:41:48 睡到 22:23:23，19:00 那次**一次都没启动**。补救的办法
    是把时点改成 19:00–23:00 的窗口；而窗口里会试到九次，每次都得能分清"已跑完"
    与"还差一天"——判错任一边都是灾难：该跑的跳过＝漏一天账，不该跑的照跑＝一晚
    九行噪声，把真正的记录淹掉。
    """
    from datetime import date

    from tools import paper_day

    wed = date(2026, 11, 18)
    assert paper_day.already_done(wed, wed) is not None              # 今天已推进
    assert paper_day.already_done(date(2026, 11, 17), wed) is None   # 差一天：要跑
    assert paper_day.already_done(None, wed) is None                 # 空账本：要跑

    sat, fri = date(2026, 11, 21), date(2026, 11, 20)
    assert paper_day.already_done(fri, sat) is not None              # 周末：周五就是最新
    assert paper_day.already_done(date(2026, 11, 19), sat) is None   # 周五也缺：要跑


def test_a_window_tick_that_finds_the_book_current_exits_without_asking_or_logging(
        monkeypatch, tmp_path):
    """已跑完的那一次：不问服务、不落缓存、不写运行记录、**也不占电源请求**。

    最后一条不是抠细节：`keep_awake` 是给上千次请求的同步挂的，一次 0.1 秒的空转把它
    挂上再释放，除了多一行日志什么也不产生。
    """
    from datetime import date
    from types import SimpleNamespace

    from tools import paper_day

    calls = {"sync": 0, "log": 0, "awake": 0}

    def count(name, result=0):
        def inner(*args, **kwargs):
            calls[name] += 1
            return result
        return inner

    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "aquant.db", data_store=tmp_path),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 8, 10))
    monkeypatch.setattr(paper_day, "ensure_cache", count("sync", (0, "行情到 2026-08-10")))
    monkeypatch.setattr(paper_day, "keep_awake", count("awake", True))
    monkeypatch.setattr(paper_day, "append_day_log",
                        lambda day, note, code: calls.__setitem__("log", calls["log"] + 1))
    monkeypatch.setattr(paper_day.paper_step, "main", count("step"))

    assert paper_day.main(["--skip-if-done", "--until", "2026-08-10"]) == 0
    assert calls == {"sync": 0, "log": 0, "awake": 0}


def test_two_entries_at_once_one_syncs_and_the_other_steps_aside(monkeypatch, tmp_path):
    """两条链撞在一起时只能有一条去落缓存，且跑完必须把锁放掉。

    第二次调用不是重复，它是证明：锁的 `finally` 若没执行，第二次会静默退 0——
    而这种"看起来正常工作"的失败，恰恰是今晚两条链并行了两分钟才被发现的原因。
    """
    from datetime import date
    from types import SimpleNamespace

    from core.scheduler import ProcessLock
    from tools import paper_day

    monkeypatch.setattr(paper_day, "DAY_LOCK", tmp_path / "paper_day.lock")
    calls = {"sync": 0, "log": 0}
    monkeypatch.setattr(paper_day.os, "chdir", lambda path: None)
    monkeypatch.setattr(paper_day, "keep_awake", lambda: True)
    monkeypatch.setattr(paper_day.atexit, "register", lambda func: None)
    monkeypatch.setattr(paper_day, "load_settings", lambda config: SimpleNamespace(
        paths=SimpleNamespace(database=tmp_path / "aquant.db", data_store=tmp_path),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend"))
    monkeypatch.setattr(paper_day, "last_day", lambda path: date(2026, 11, 17))
    monkeypatch.setattr(paper_day, "data_frontier", lambda settings: date(2026, 11, 18))
    monkeypatch.setattr(paper_day, "self_check", lambda settings: ("自检通过", 0))
    monkeypatch.setattr(paper_day.paper_step, "main", lambda argv: 0)

    def counted(settings, until, config):
        calls["sync"] += 1
        return 0, "行情到 2026-11-18"

    monkeypatch.setattr(paper_day, "ensure_cache", counted)
    monkeypatch.setattr(paper_day, "append_day_log",
                        lambda day, note, code: calls.__setitem__("log", calls["log"] + 1))

    holder = ProcessLock(paper_day.DAY_LOCK)
    holder.acquire()
    try:
        assert paper_day.main(["--until", "2026-11-18"]) == 0
    finally:
        holder.release()
    assert calls == {"sync": 0, "log": 0}       # 被挡住：一行不写，一次落缓存都不跑

    assert paper_day.main(["--until", "2026-11-18"]) == 0
    assert calls == {"sync": 1, "log": 1}       # 锁已释放，真的去跑


# ============================================================== 行情不许缩水
def test_the_coverage_floor_sits_between_natural_noise_and_a_real_gap():
    """这条界要落在"自然波动"与"真漏了几十只"之间，两头都得验。

    实测（`logs/_paper_coverage.py`，最近 260 天）：每日 4,570~4,608 只，
    环比落差 −0.04% ~ +0.07%。所以：
    - 少一两只票、少四五十只（−1%）都必须**过得去**，否则守卫会天天报警，
      而天天报警的守卫最后会被关掉；
    - 少 3%（−138 只）必须**拦下**——那已经是取数缺票，不是市场。
    """
    from tools import paper_step

    floor = paper_step.COVERAGE_FLOOR
    assert paper_step.coverage_shortfall(4591, 4591) == 1.0
    assert paper_step.coverage_shortfall(4570, 4591) > floor      # 实测最差的一天
    assert paper_step.coverage_shortfall(4608, 4591) > floor
    assert paper_step.coverage_shortfall(4590, 4591) > floor      # 少一只
    assert paper_step.coverage_shortfall(4545, 4591) > floor      # 少 1%
    assert paper_step.coverage_shortfall(4400, 4591) < floor      # 少 4%：拦
    assert paper_step.coverage_shortfall(0, 4591) < floor         # 整天没有
    assert paper_step.coverage_shortfall(4591, 0) == 1.0          # 前一天为 0，没得比


def test_the_coverage_count_reads_the_real_prices_not_the_rank_table():
    """数的是"这只票这一天有没有 bar"，不是"有没有名次"。

    两者不是一回事：名次表只收进池的票，而这里的目的是发现"行情缺了票"——
    缺票的日子名次表照样能算出来（池子只是小了），所以数据源必须是行情。
    """

    class Portal:
        def bars(self, **kwargs):
            import pandas as pd
            assert kwargs["start"] == kwargs["end"] == kwargs["as_of"]
            assert kwargs["fields"] == ["close_raw"]
            return pd.DataFrame({"date": [kwargs["start"]] * 3,
                                 "code": ["600001", "600002", "600003"]})

    assert paper_step.coverage(Portal(), date(2026, 11, 13)) == 3

    class Empty:
        def bars(self, **kwargs):
            import pandas as pd
            return pd.DataFrame()

    assert paper_step.coverage(Empty(), date(2026, 11, 13)) == 0


# ================================================================== 台账归属
def test_only_the_production_book_writes_into_the_production_journal(tmp_path):
    """生产台账只有一个：`logs/paper_journal.md`。别的账本各写各的。

    共用一个文件的后果不是"多一行"：台账的规矩是事后不许改写，于是混进来的那一行既
    删不掉、又要在每一行末尾去认它是哪本账。演练（`_drill`）与校验（`_paper_chk*`）
    都会走到这里，所以这条必须钉住。
    """
    from types import SimpleNamespace

    from tools import paper_step

    prod_store = Path("workspace") / "data_store"
    prod = SimpleNamespace(paths=SimpleNamespace(
        data_store=prod_store,
        database=prod_store / "aquant.db"))
    assert paper_step.journal_for(prod) == paper_step.JOURNAL

    drill_store = Path("workspace") / "data_store" / "_drill"
    drill = SimpleNamespace(paths=SimpleNamespace(
        data_store=drill_store,
        database=drill_store / "aquant.db"))
    mine = paper_step.journal_for(drill)
    assert mine != paper_step.JOURNAL
    assert mine.name == "journal__drill.md"

    # 命令行显式给了就听命令行的：演练要能写到临时目录去
    assert paper_step.journal_for(drill, str(tmp_path / "j.md")) == tmp_path / "j.md"


# ================================================================ 控制台编码
def test_the_daily_path_contains_no_character_the_gbk_console_cannot_print():
    """`print` 撞上 GBK 编不出的字符，抛的是 `UnicodeEncodeError`。

    后果不是"少打一行"：拒绝语被 traceback 顶掉，退出码从"停下（3）"变成"崩了（1）"。
    这不是假想——覆盖守卫第一次在真账本上触发时，`✗` 就这么崩了一次。仓里本来就有这条
    纪律（`core/scheduler.py`：日志只用 ASCII 标记），只是我把它守在了别处。

    只看字符串字面量：注释与文档字符串不进 `print`，那里写 − 号是正常的中文写法。
    """
    import ast

    root = Path(paper_step.__file__).resolve().parents[1]
    for name in ("tools/paper_step.py", "tools/paper_day.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8-sig"))

        docstrings: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                body = getattr(node, "body", [])
                if (body and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    docstrings.add(id(body[0].value))

        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if id(node) in docstrings:
                continue
            for char in node.value:
                try:
                    char.encode("gbk")
                except UnicodeEncodeError:
                    shown = char.encode("unicode_escape").decode("ascii")
                    pytest.fail(f"{name}:{node.lineno} 有 GBK 编不出的字符 "
                                f"U+{ord(char):04X}（{shown}）")


def test_each_step_tells_the_child_to_write_utf8(monkeypatch, tmp_path):
    """父进程 `open(..., encoding="utf-8")` 管不到子进程写下去的字节。

    它只决定父进程这个句柄怎么编码；子进程拿到的是一段文件描述符，用的是它自己的
    `sys.stdout` 编码。任务计划程序下没有控制台，那就是系统 ANSI（cp936）。
    """
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(paper_step.subprocess, "run", fake_run)
    assert paper_step.run_step("trade", ["--status"], tmp_path / "a.log") == 0
    assert seen["env"]["PYTHONIOENCODING"] == "utf-8"


def test_a_step_log_really_comes_out_utf8(monkeypatch, tmp_path):
    """端到端：把父环境里两个编码开关都抹掉，日志仍要能按 UTF-8 读出来。

    2025-12-24 ~ 2026-11-13 那 214 份 `*_trade.log` 全是 GBK 写出来的，UTF-8 读是
    一串 `?`；更糟的是 cp936 码表外的字符会让子进程抛 `UnicodeEncodeError`，把一步
    本来成功的交易写成 exit 1，而失败原因看起来像"程序崩了"。
    """
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    log = tmp_path / "help.log"
    assert paper_step.run_step("help", ["--help"], log) == 0
    text = log.read_text(encoding="utf-8")          # 读不出来就是这台机器上没修好
    assert "配置文件路径" in text


# ====================================================================== 写者唯一
def test_the_book_lock_is_the_same_file_the_scheduler_uses(tmp_path):
    """必须是 `data_store/scheduler.lock`——换一个名字就等于没有互斥。

    两条路都能推进账本，而它们的幂等判据互不相认（一个查 `task_runs`，
    一个查 `daily_equity`）。锁是这两条路唯一共同的东西。
    """
    store = tmp_path / "data_store"
    lock = paper_step.book_lock(_settings(str(store)))
    assert lock.path == store / "scheduler.lock"
    assert paper_step.BOOK_LOCK == "scheduler.lock"


def test_a_second_writer_is_refused_before_the_database_is_opened(monkeypatch, tmp_path):
    """抢不到锁就 exit 1，而且**不打开库**：另一个写者可能正拿着它写。

    这里用假的 settings 而不是真配置文件：真配置会把锁写到工作区的
    `data_store/scheduler.lock` 上，测试就变成了制造一份"有人正在写"的证据。
    """
    store = tmp_path / "data_store"
    store.mkdir()
    fake = SimpleNamespace(
        paths=SimpleNamespace(data_store=store, database=store / "aquant.db"),
        execution_caliber=lambda: dict(paper_step.ADOPTED_CALIBER),
        caliber_line=lambda: "滑点 0 / 限价单 开（both）/ 除权 dividend",
    )
    monkeypatch.setattr(paper_step, "load_settings", lambda path: fake)   # noqa: ARG005
    held = paper_step.book_lock(fake)
    held.acquire()
    try:
        assert paper_step.main(["--config", "paper.yaml", "--status"]) == 1
    finally:
        held.release()
    # 释放之后同一个进程能再抢到：锁没有被子进程之外的什么东西卡住。
    again = paper_step.book_lock(fake)
    again.acquire()
    again.release()


# ================================================================== 账本自检
def _row(day, tag="回填", total=50_000.0, cum=0.0, cash=10_000.0, market=40_000.0,
         trades=0, holds=4, note="生产库：池 3200 / 名次 2800 / 成交 0"):
    """台账的一行。缺省的 `total / cum` 正好反推出 50,000 本金。"""
    from datetime import date as _date
    return {"day": _date.fromisoformat(day), "tag": tag, "total": total, "cum": cum,
            "cash": cash, "market": market, "trades": trades, "holds": holds, "note": note}


def _days(*texts):
    from datetime import date as _date
    return [_date.fromisoformat(text) for text in texts]


def test_a_consistent_book_passes_the_audit():
    """对的账本必须**安静地通过**——否则这条检查很快就没人看了。"""
    from tools import paper_check

    journal = [_row("2026-11-12", total=50_505.0, cum=0.0101,
                    cash=10_505.0, market=40_000.0),
               _row("2026-11-13", tag="当日", total=51_000.0, cum=0.02,
                    cash=11_000.0, market=40_000.0)]
    assert paper_check.audit(journal, _days("2026-11-11", "2026-11-12", "2026-11-13")) == []


def test_a_row_whose_cash_and_holdings_do_not_add_up_is_flagged():
    """`总资产 = 现金 + 持仓市值` 是每一行内部的恒等式，破了就说明这一行不是同一次算的。"""
    from tools import paper_check

    journal = [_row("2026-11-13", cash=10_000.0, market=39_000.0)]   # 合计 49,000
    problems = paper_check.audit(journal, _days("2026-11-13"))
    assert any("≠ 现金" in problem for problem in problems)


def test_a_day_in_the_ledger_that_the_journal_never_recorded_is_flagged():
    """库推进了、台账没记：这是"推到一半崩掉"留下的形状，而它平时看起来像"那天没跑"。"""
    from tools import paper_check

    journal = [_row("2026-11-11"), _row("2026-11-13")]
    problems = paper_check.audit(journal, _days("2026-11-11", "2026-11-12", "2026-11-13"))
    assert any("库里有、台账里没有" in problem and "2026-11-12" in problem
               for problem in problems)


def test_the_same_day_twice_in_the_journal_is_flagged():
    """同一天两行，唯一解释是有两个写者各自追加过一次——正是写者锁要防的那件事。"""
    from tools import paper_check

    journal = [_row("2026-11-12"), _row("2026-11-12"), _row("2026-11-13")]
    problems = paper_check.audit(journal, _days("2026-11-12", "2026-11-13"))
    assert any("两行" in problem for problem in problems)


def test_a_tag_outside_the_two_known_ones_is_flagged():
    """性质只有「当日」「回填」两种；多出第三种，说明写它的人当时在想别的事。"""
    from tools import paper_check

    problems = paper_check.audit([_row("2026-11-13", tag="补算")], _days("2026-11-13"))
    assert any("性质" in problem for problem in problems)


def test_a_total_that_does_not_match_its_cum_is_flagged():
    """两条行各自平账、但反推出的本金差一个数量级：两套账混进了一本。"""
    from tools import paper_check

    journal = [_row("2026-11-12", total=50_500.0, cum=0.01),
               _row("2026-11-13", total=60_000.0, cum=0.01, cash=20_000.0, market=40_000.0)]
    problems = paper_check.audit(journal, _days("2026-11-12", "2026-11-13"))
    assert any("初始本金" in problem for problem in problems)


def test_a_zero_pool_row_is_flagged():
    """池为 0 的一天照样能算出一个净值，所以只能在这里拦。"""
    from tools import paper_check

    journal = [_row("2026-11-13", note="生产库：池 0 / 名次 0 / 成交 0")]
    problems = paper_check.audit(journal, _days("2026-11-13"))
    assert any("空转" in problem for problem in problems)


def test_a_corrupt_book_turns_the_daily_run_red(monkeypatch, tmp_path):
    """自检发现问题时，那一天的运行必须是失败的。

    它是**唯一**能看见"库里有一天、台账里没有"的地方：`paper_step` 不会报错，
    `day_log.md` 也会照常写一行"成功"。所以这条链路不能只在体检脚本里成立——
    每日入口自己得把它跑一遍，并把退出码变红。
    """
    from types import SimpleNamespace

    from tools import paper_check, paper_day

    settings = SimpleNamespace(paths=SimpleNamespace(
        data_store=tmp_path, database=tmp_path / "aquant.db"))
    monkeypatch.setattr(paper_check, "read_journal",
                        lambda path: [_row("2026-11-13"), _row("2026-11-13")])
    monkeypatch.setattr(paper_check, "equity_days", lambda path: _days("2026-11-13"))

    note, code = paper_day.self_check(settings)
    assert code == 1 and "对不上" in note

    monkeypatch.setattr(paper_check, "read_journal", lambda path: [_row("2026-11-13")])
    note, code = paper_day.self_check(settings)
    assert code == 0 and note == "自检通过"


def test_the_live_journal_and_book_still_agree():
    """生产那本账此刻必须自洽。它今天是对的，不代表明天也对——所以钉在测试里。"""
    from tools import paper_check

    root = Path(__file__).resolve().parents[1]
    journal_path = root / "logs" / "paper_journal.md"
    database_path = root / "data_store" / "aquant.db"
    if not journal_path.exists() or not database_path.exists():
        pytest.skip("生产台账或生产库不在，跳过")
    journal = paper_check.read_journal(journal_path)
    ledger = paper_check.equity_days(database_path)
    assert paper_check.audit(journal, ledger) == []


# ====================================================================== 日报
# 这一组测的是"日报为什么能停 340 天没人发现"那个洞：没有任何一条链在写它。
# 现在写了，下面这些是写错了会安静地错的地方——补错了日子（回放到过去的那几天）、
# 把空文件当成"已经有了"（于是永远不再自愈）、或者为了一个 markdown 把跑完的一天判成失败。
class _DaysConn:
    """只认 `recent_equity_days` 的那一条 SQL：按日期倒序取前 N 行。"""

    def __init__(self, days):
        self._days = sorted((str(day) for day in days), reverse=True)
        self._limit = 0

    def execute(self, sql, params=()):        # noqa: ARG002 - 只认那一条
        self._limit = int(params[0])
        return self

    def fetchall(self):
        return [(day,) for day in self._days[:self._limit]]


class _LedgerDb:
    def __init__(self, days):
        self.conn = _DaysConn(days)


def _report_settings(folder: Path):
    return SimpleNamespace(paths=SimpleNamespace(reports=folder))


def test_recent_equity_days_comes_back_oldest_first():
    """自愈是按时间顺序往前补的，返回顺序反了就会把最新的那份写到最后、日志也反着看。"""
    db = _LedgerDb(["2026-11-13", "2026-11-11", "2026-11-12", "2026-11-10"])
    assert paper_step.recent_equity_days(db, 2) == [date(2026, 11, 12), date(2026, 11, 13)]
    assert paper_step.recent_equity_days(db, 0) == []


def test_a_zero_byte_report_counts_as_missing(tmp_path):
    """0 字节也算缺：上一次写到一半被杀掉就会留下这种文件。

    若把"文件在"当成"已经有了"，自愈就永远不再动手，而 `/api/report` 会认真去读它，
    给手机上推一份空白日报——那比没有更糟。
    """
    settings = _report_settings(tmp_path)
    paper_step.report_folder(settings).mkdir(parents=True, exist_ok=True)
    paper_step.report_file(settings, date(2026, 11, 12)).write_text("有内容\n", encoding="utf-8")
    paper_step.report_file(settings, date(2026, 11, 13)).write_text("", encoding="utf-8")
    days = [date(2026, 11, 12), date(2026, 11, 13), date(2026, 11, 16)]
    assert paper_step.report_days_missing(settings, days) == [date(2026, 11, 13), date(2026, 11, 16)]


def test_overwrite_sends_every_day_back_through_the_writer(tmp_path):
    """改模板要对齐一遍时才用 `--report-overwrite`：这时连已有的也算缺。"""
    settings = _report_settings(tmp_path)
    paper_step.report_folder(settings).mkdir(parents=True, exist_ok=True)
    paper_step.report_file(settings, date(2026, 11, 12)).write_text("旧模板\n", encoding="utf-8")
    days = [date(2026, 11, 12), date(2026, 11, 13)]
    assert paper_step.report_days_missing(settings, days, overwrite=True) == days


def test_self_heal_only_touches_the_tail_of_the_calendar():
    """只补贴着行情末日的那几天。

    `render_daily_report` 的持仓、成本、年化读的是**当下的库**，不是 as-of 快照。
    所以回放到 8 月的那一批不能补 8 月的日报——那份文件会顶着 8 月的日期装着 12 月的
    持仓，而报表最要紧的就是日期与内容对得上。
    """
    calendar = _days("2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13")
    ledger = _LedgerDb(calendar)
    assert paper_step.selfheal_days(ledger, calendar, count=2) == _days("2026-11-12", "2026-11-13")

    replay = _LedgerDb(_days("2026-08-06", "2026-08-07", "2026-08-10"))
    assert paper_step.selfheal_days(replay, calendar, count=5) == []


def test_self_heal_skips_days_without_equity():
    """日历尾巴上有、账本里没有的日子不写：那会写出一份"尚无 daily_equity 记录"的空报告。"""
    calendar = _days("2026-11-11", "2026-11-12", "2026-11-13")
    assert paper_step.selfheal_days(_LedgerDb(calendar[:2]), calendar, count=5) == calendar[:2]


def test_a_report_failure_does_not_turn_a_finished_day_red(monkeypatch, tmp_path):
    """日报写不出来时**不许抛**：这一天净值已经落库，判成失败会让人去重跑一天。

    但也不许静默——返回值里得有一句话，调用方要把它写进台账那一行。
    """
    from core import daily_report

    def boom(*args, **kwargs):                # noqa: ARG001
        raise OSError("磁盘满了")

    monkeypatch.setattr(daily_report, "write_daily_report", boom)
    ok, note = paper_step.write_report(_report_settings(tmp_path), _LedgerDb([]), None,
                                      date(2026, 11, 13))
    assert ok is False
    assert "日报失败" in note and "OSError" in note


def test_a_written_report_is_where_the_phone_api_looks(monkeypatch, tmp_path):
    """写完之后文件必须落在 `<reports>/daily/<day>.md`——`/api/report` 只认这一个位置。"""
    from core import daily_report

    def fake(settings, con, day, *, portal=None, generated_at=None):   # noqa: ARG001
        path = paper_step.report_file(settings, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# 假报告\n", encoding="utf-8")
        return path

    monkeypatch.setattr(daily_report, "write_daily_report", fake)
    settings = _report_settings(tmp_path)
    ok, note = paper_step.write_report(settings, _LedgerDb([]), None, date(2026, 11, 13))
    assert ok is True and note == "日报 2026-11-13.md"
    assert (tmp_path / "daily" / "2026-11-13.md").read_text(encoding="utf-8").startswith("# 假报告")
    assert paper_step.report_days_missing(settings, [date(2026, 11, 13)]) == []


def test_the_sweep_rewrites_only_the_gap(monkeypatch, tmp_path):
    """自愈只补缺的那几份，已有的一个字节都不碰。

    这是"事后不许改写"的另一种写法：一份日报重写一次，里面的数就换成了今天重算的
    那一套（持仓、成本、滚动 IC 都是回头渲染的），于是同一天有两个版本，谁也说不清
    哪个是当天的。
    """
    from core import daily_report

    calls: list[str] = []

    def fake(settings, con, day, *, portal=None, generated_at=None):   # noqa: ARG001
        calls.append(str(day))
        path = paper_step.report_file(settings, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# 假报告\n", encoding="utf-8")
        return path

    monkeypatch.setattr(daily_report, "write_daily_report", fake)
    settings = _report_settings(tmp_path)
    paper_step.report_folder(settings).mkdir(parents=True, exist_ok=True)
    paper_step.report_file(settings, date(2026, 11, 12)).write_text("原有的\n", encoding="utf-8")

    days = _days("2026-11-11", "2026-11-12", "2026-11-13")
    written = paper_step.sweep_reports(settings, _LedgerDb(days), None, days)

    assert calls == ["2026-11-11", "2026-11-13"]
    assert [p.name for p in written] == ["2026-11-11.md", "2026-11-13.md"]
    assert paper_step.report_file(settings, date(2026, 11, 12)).read_text(encoding="utf-8") == "原有的\n"


def test_the_sweep_is_a_no_op_when_nothing_is_missing(monkeypatch, tmp_path):
    """全都在的时候必须安静地什么都不做——否则每天都会把 5 份重写一遍。"""
    from core import daily_report

    monkeypatch.setattr(daily_report, "write_daily_report",
                        lambda *a, **k: pytest.fail("不该被调用"))   # noqa: ARG005
    settings = _report_settings(tmp_path)
    days = _days("2026-11-12", "2026-11-13")
    paper_step.report_folder(settings).mkdir(parents=True, exist_ok=True)
    for day in days:
        paper_step.report_file(settings, day).write_text("有\n", encoding="utf-8")
    assert paper_step.sweep_reports(settings, _LedgerDb(days), None, days) == []


# ---------------------------------------------------------------- 推进一天时的那条线
def _drive_main(monkeypatch, tmp_path, *, report_fails: bool):
    """把 `main()` 里所有碰库/碰行情的接缝换成假的，只留"写日报"这一段真的在跑。"""
    from core import daily_report

    day = date(2026, 11, 13)
    settings = SimpleNamespace(
        paths=SimpleNamespace(data_store=tmp_path, database=tmp_path / "aquant.db",
                              reports=tmp_path / "reports"),
        execution_caliber=lambda: dict(paper_step.ADOPTED_CALIBER),
        caliber_line=lambda: "假口径",
    )

    class _Lock:
        def acquire(self):
            pass

        def release(self):
            pass

    class _Db:
        conn = object()

        def close(self):
            pass

    monkeypatch.setattr(paper_step, "load_settings", lambda path: settings)   # noqa: ARG005
    monkeypatch.setattr(paper_step, "book_lock", lambda s: _Lock())           # noqa: ARG005
    monkeypatch.setattr(paper_step, "Database", SimpleNamespace(open=lambda p: _Db()))
    monkeypatch.setattr(paper_step, "portal_for", lambda s, db: object())     # noqa: ARG005
    monkeypatch.setattr(paper_step, "pending_days",
                        lambda portal, db, end: ([day], "假：还差 1 天", False, day))
    monkeypatch.setattr(paper_step, "last_equity_day", lambda db: date(2026, 11, 12))
    monkeypatch.setattr(paper_step, "equity_row",
                        lambda db, d: {"total": 50_000.0, "cash": 10_000.0, "market": 40_000.0,
                                       "cum": 0.0, "trades": 0, "holds": 3})
    monkeypatch.setattr(paper_step, "coverage", lambda portal, d: 4_700)      # noqa: ARG005
    monkeypatch.setattr(paper_step, "day_counts", lambda db, d: (3_100, 2_700, 0))
    monkeypatch.setattr(paper_step, "run_step",
                        lambda step, args, log: 0)                            # noqa: ARG005

    notes: list[str] = []
    monkeypatch.setattr(paper_step, "append_journal",
                        lambda path, d, row, book, note, tag="回填": notes.append(note))

    if report_fails:
        def boom(*args, **kwargs):          # noqa: ARG001
            raise OSError("磁盘满了")

        monkeypatch.setattr(daily_report, "write_daily_report", boom)
    else:
        def fake(settings_, con, when, *, portal=None, generated_at=None):  # noqa: ARG001
            path = paper_step.report_file(settings_, when)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# 假报告\n", encoding="utf-8")
            return path

        monkeypatch.setattr(daily_report, "write_daily_report", fake)

    code = paper_step.main(["--config", str(tmp_path / "paper.yaml")])
    return code, notes, day, settings


def test_advancing_the_frontier_writes_that_days_report(monkeypatch, tmp_path):
    """推进到行情末日的那一天，日报必须跟着写出来——这正是原来缺的那一步。"""
    code, notes, day, settings = _drive_main(monkeypatch, tmp_path, report_fails=False)

    assert code == 0
    assert paper_step.report_file(settings, day).is_file()
    assert notes == ["池 3100 / 名次 2700 / 成交 0"]       # 写成功时台账不多一句废话


def test_a_report_failure_stays_in_the_journal_but_not_in_the_exit_code(monkeypatch, tmp_path):
    """日报挂了：当日退出码仍为 0（账本已经写完了），但台账那一行必须说清楚。"""
    code, notes, _, settings = _drive_main(monkeypatch, tmp_path, report_fails=True)

    assert code == 0
    assert len(notes) == 1 and "日报失败（OSError）" in notes[0]
    assert not paper_step.report_folder(settings).exists()


def test_sync_cache_runs_data_update_with_the_configured_end(monkeypatch, tmp_path):
    from tools import paper_day

    seen: list[str] = []

    class Proc:
        returncode = 0

    def fake_run(cmd, **kwargs):  # noqa: ARG001
        seen.extend(cmd)
        return Proc()

    log = tmp_path / "data_update.log"
    monkeypatch.setattr(paper_day.subprocess, "run", fake_run)
    assert paper_day.sync_cache(date(2026, 12, 26), log) == 0
    assert seen[1:] == ["-u", "-m", "data.update", "--end", "2026-12-26",
                        "--config", paper_day.DEFAULT_CONFIG]
    assert "update --end 2026-12-26" in log.read_text(encoding="utf-8")
