# Copyright https://aquantai.hongsu.top/

"""启动入口（main.py）的可证伪行为。

第一阶段验收的第一条是"程序能够启动"。这句话的证伪方式很具体：一份缺项的配置、
一个不可写的目录、一张缺列的缓存表，都必须让 `main.py` **非零退出**并把失败的是
哪一项印出来。否则它会安静地"跑完"，代价在盘前 9:25 才付。

另一个被钉住的是中文对齐：自检报告是一张两列表，中文占两列宽，用 `str.ljust`
补出来的表格在等宽字体里是错位的——看起来只是难看，实际会把"通过"对到别的行上。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml

import main
from core.data_portal import DataPortalError

PROJECT = Path(__file__).resolve().parent.parent
REAL_CONFIG = PROJECT / "config.yaml"
# 自检要读真实缓存（这是验收内容），但绝不碰真实库：写进 tmp_path 才敢反复跑。
REAL_CACHE = PROJECT / "research" / "cache"


def _config(tmp_path: Path, **overrides) -> Path:
    """把真配置搬运到 tmp_path：路径全部落到临时目录，只有缓存指回真实目录。"""
    raw = yaml.safe_load(REAL_CONFIG.read_text(encoding="utf-8"))
    raw["paths"] = {
        "data_store": "data_store",
        "logs": "logs",
        "reports": "reports",
        "database": "data_store/aquant.db",
        "raw_cache": str(REAL_CACHE),
    }
    for dotted, value in overrides.items():
        section, key = dotted.split("__")
        if value is ...:
            raw[section].pop(key, None)
        else:
            raw[section][key] = value
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _run(capsys, argv: list[str]) -> tuple[int, dict]:
    code = main.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


@pytest.mark.skipif(not REAL_CACHE.exists(), reason="需要第零阶段留下的行情缓存")
def test_check_reports_every_item_and_exits_zero(tmp_path, capsys):
    code, payload = _run(capsys, ["--check", "--json", "--config", str(_config(tmp_path))])

    assert payload["ok"] is True
    assert code == 0
    # 七项启动条件 + 三项阶段产物（股票池、财务、因子）+ 行情口径，缺一不可。
    assert [c["name"] for c in payload["checks"]] == [
        "配置", "目录", "数据库", "缓存", "行情口径", "时钟", "数据门户",
        "股票池", "财务", "因子", "AI",
    ]
    assert all(c["status"] != "失败" for c in payload["checks"])
    # 临时库里股票池、财务、因子必然为空：状态是"待建"，不是"失败"。
    assert payload["checks"][7]["status"] == "待建"
    assert payload["checks"][8]["status"] == "待建"
    assert payload["checks"][9]["status"] == "待建"
    # AI 默认关闭是明确要求（5.0），不是"还没接"。
    assert payload["checks"][-1]["status"] == "关闭"


@pytest.mark.skipif(not REAL_CACHE.exists(), reason="需要第零阶段留下的行情缓存")
def test_the_summary_does_not_call_pending_items_ready(tmp_path, capsys):
    """一行总结不能把"待建"盖成"全部就绪"。

    股票池 / 因子在空库上是"待建"而不是"失败"，所以退出码是 0——但结论行原先
    只看 `failed`，于是三项待建会被写成"10 项全部就绪"。2026 年整年回放带着
    0 行财报跑完 208 天、7.4.3/7.4.4 全程没执行，就是这一类"总结比事实好看"
    的同一个形状。人读的是最后一行。
    """
    code = main.main(["--check", "--config", str(_config(tmp_path))])
    out = capsys.readouterr().out

    assert code == 0
    assert "全部就绪" not in out
    assert "待建" in out.splitlines()[-2] or "待建" in out.splitlines()[-1]


@pytest.mark.skipif(not REAL_CACHE.exists(), reason="需要第零阶段留下的行情缓存")
def test_a_missing_key_stops_at_the_config_step(tmp_path, capsys):
    cfg = _config(tmp_path, cost__commission_min=...)
    code, payload = _run(capsys, ["--check", "--json", "--config", str(cfg)])

    assert code == 1
    # 配置是后面所有检查的前提，缺了就不该继续猜——只应留下配置这一项。
    assert [c["name"] for c in payload["checks"]] == ["配置"]
    assert "cost.commission_min" in payload["checks"][0]["detail"]


@pytest.mark.skipif(not REAL_CACHE.exists(), reason="需要第零阶段留下的行情缓存")
def test_a_missing_cache_table_is_named_not_swallowed(tmp_path, capsys):
    empty = tmp_path / "cache"
    empty.mkdir()
    cfg = _config(tmp_path)
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    raw["paths"]["raw_cache"] = str(empty)
    cfg.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")

    code, payload = _run(capsys, ["--check", "--json", "--config", str(cfg)])
    failed = {c["name"]: c["detail"] for c in payload["checks"] if c["status"] == "失败"}

    assert code == 1
    assert "缓存" in failed
    assert "没有任何表" in failed["缓存"]


def test_cjk_padding_counts_full_width_characters():
    # 中文占两列：4 个汉字是 8 列宽，不是 4。
    assert main._width("启动自检") == 8
    assert main._width("AQuant") == 6
    assert main._width("接口 2.0") == 8           # 2+2+1+1+1+1
    padded = main._pad("配置", 10)
    assert main._width(padded) == 10
    assert main._pad("已经够宽了", 4) == "已经够宽了"   # 不截断


class _Portal:
    """只回答"有哪些交易日"。`_pick_days` 不该碰别的方法。"""

    def __init__(self, days: list[date]) -> None:
        self.days = days

    def trading_days(self, start=None, end=None, *, as_of):
        return [d for d in self.days if (start is None or d >= start) and (end is None or d <= end)]


class _Clock:
    def now(self):
        return datetime(2026, 11, 11, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _args(**kw):
    base = dict(start=None, end=None, days=250)
    base.update(kw)
    return SimpleNamespace(**base)


def test_days_defaults_to_the_most_recent_window():
    portal = _Portal([date(2025, 1, d) for d in range(1, 11)])
    assert main._pick_days(portal, _Clock(), _args(days=3)) == [
        date(2025, 1, 8), date(2025, 1, 9), date(2025, 1, 10),
    ]


def test_an_explicit_range_ignores_the_days_flag():
    portal = _Portal([date(2025, 1, d) for d in range(1, 11)])
    got = main._pick_days(portal, _Clock(), _args(start=date(2025, 1, 3), end=date(2025, 1, 5), days=1))
    assert got == [date(2025, 1, 3), date(2025, 1, 4), date(2025, 1, 5)]


def test_an_empty_range_is_an_error_not_an_empty_build():
    # 零个交易日时"写 0 行"看起来像成功；必须报错，否则会以为股票池已经建好了。
    with pytest.raises(DataPortalError):
        main._pick_days(_Portal([]), _Clock(), _args())


def test_the_shipped_config_points_at_the_local_market_cache():
    raw = yaml.safe_load(REAL_CONFIG.read_text(encoding="utf-8"))
    assert raw["paths"]["raw_cache"] == "data_store/cache"
    assert raw["paths"]["database"] == "data_store/aquant.db"


def test_no_stray_runtime_artifacts_in_the_repository_root():
    """仓库根只放源码与配置。

    `main.py --build-universe > something.log` 这种写法会在根目录留下运行痕迹；
    日志属于 `logs/`（config 里写着）。这类文件本身无害，但它会让人以为"某次运行
    没跑完"，更糟的是被 `git add .` 带进仓库。
    """
    stray = sorted(
        p.name for p in PROJECT.iterdir()
        if p.is_file() and (p.suffix == ".log" or p.name.startswith("_"))
    )
    assert stray == []


# ---------------------------------------------------------------- 第五阶段：任务表
def test_tasks_lists_every_task_before_anything_has_run(tmp_path, capsys):
    """没跑过的任务显示"未运行"，不是空白：空白会被读成"今天不需要做"。"""
    code = main.main(["--tasks", "--start", "2025-12-31", "--config", str(_config(tmp_path))])
    out = capsys.readouterr().out
    assert code == 0
    assert "任务表" in out and "2025-12-31" in out
    assert out.count("未运行") == len(main.TASKS) + 1     # 11 行 + 末行汇总
    assert f"共 {len(main.TASKS)} 项：未运行 {len(main.TASKS)}" in out
    assert "08:30" in out and "18:20" in out


def test_tasks_exits_one_when_a_task_failed(tmp_path, capsys):
    cfg = _config(tmp_path)
    db_path = tmp_path / "data_store" / "aquant.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from database.db import Database

    db = Database.open(db_path)
    try:
        db.conn.execute("INSERT INTO task_runs (trade_date, task, status, attempts, detail)"
                        " VALUES ('2025-12-31', 'screen', 'FAILED', 3, '入池 12 只')")
        db.conn.commit()
    finally:
        db.close()

    code = main.main(["--tasks", "--start", "2025-12-31", "--config", str(cfg)])
    out = capsys.readouterr().out
    assert code == 1
    assert "FAILED" in out and "入池 12 只" in out
    assert "有任务失败" in out


def test_finish_returns_nonzero_when_anything_is_blocked():
    """有阻塞就等于没跑完：拿残缺数据算出来的候选名单比没有更难发现。"""
    from core.scheduler import StepResult

    ok = [StepResult("system", "系统", "DONE"), StepResult("regime", "档位", "SKIPPED")]
    assert main._finish(ok) == 0
    assert main._finish(ok + [StepResult("screen", "排名", "BLOCKED", "上游未完成")]) == 1
    assert main._finish([StepResult("screen", "排名", "FAILED", "入池 12 只")]) == 1


def test_tasks_falls_back_to_the_latest_day_and_says_so(tmp_path, capsys):
    """今天没有记录时，不许偷偷换一天去凑一张有内容的表。

    回放和演练跑完之后，"今天"永远是空的——这一行提示是唯一能找到结果的路。
    """
    cfg = _config(tmp_path)
    db_path = tmp_path / "data_store" / "aquant.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from database.db import Database

    db = Database.open(db_path)
    try:
        db.conn.execute("INSERT INTO task_runs (trade_date, task, status, attempts, detail)"
                        " VALUES ('2025-12-31', 'system', 'DONE', 1, 'ok')")
        db.conn.commit()
    finally:
        db.close()

    code = main.main(["--tasks", "--config", str(cfg)])       # 不给 --date：看本机今天
    out = capsys.readouterr().out
    assert code == 0
    assert "本机今天" in out and "最近一次有记录的是 2025-12-31" in out
    assert "--tasks --date 2025-12-31" in out                # 直接把命令给出来

    code = main.main(["--tasks", "--date", "2025-12-31", "--config", str(cfg)])
    out = capsys.readouterr().out
    assert code == 0
    assert "未运行 10" in out                                # 只有 system 是 DONE
    assert "本机今天" not in out
