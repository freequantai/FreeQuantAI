# Copyright https://aquantai.hongsu.top/

"""AQuantAI 手机端只读接口：把账本读出来给 Android App 用，**不开任何写路径**。

为什么是一个新进程而不是复用 Streamlit：`app.py` 是服务端渲染的页面，手机浏览器上
既不好用也没法做原生交互；而手机 App 需要的是稳定的 JSON 契约，不是把 HTML 塞进
WebView。所以这里只做一件事：把**已经在库里的事实**按固定形状吐出来。

三条边界是刻意的，改动前先想清楚：

1. **只读。** 账本只有 `paper_step` 一个写者（19:30 窗口），这里用
   `file:...?mode=ro` 打开再叠一层 `PRAGMA query_only`。少了任何一层，一次误写的
   API 就能在账本里留下一行事后无法解释的数——比没有接口更糟。
2. **必须带 token。** 默认只监听 127.0.0.1；手机要用得先组网（Tailscale/WireGuard）
   并显式 `--host`。没有 token 时进程拒绝启动，不做"方便模式"：这个接口后面是持仓、
   成交和净值，不该有匿名可读的形态。
3. **只读时钟里的东西，不算新东西。** 返回的每个数都能在库里指回一行（净值、持仓、
   成交、运行记录）；缺数据就返回 `null` 并说明为什么缺，不补零、不猜。

用法：

    py.cmd tools/mobile_api.py --token-file data_store/mobile_token.txt
    py.cmd tools/mobile_api.py --host 0.0.0.0 --port 8787 --token-file ...   # Tailscale 组网后

接口（全部 GET，`X-Auth-Token` 或 `Authorization: Bearer <token>`）：

    /api/health      免鉴权，只回 {"ok": true}，给 App 做连接测试
    /api/summary     账户、最新净值、当日涨跌、峰值与回撤、仓位、数据截止日
    /api/positions   持仓（含名称，来自服务库 universe.parquet）
    /api/equity      净值序列 + 逐日回撤（?days=120，默认 120，上限 2000）
    /api/trades      最近成交（?limit=30）
    /api/orders      委托与未成交原因（?state=pending|all）
    /api/watchlist   最新交易日的名次前 N（?limit=10）——"今天该看什么"
    /api/plan        下一个调仓日会发生什么：卖什么、买什么、每行理由、可动用资金
    /api/status     纸面盘最后一行、账本文件与备份
    /api/report      最近一份日报的元数据与摘要；**日报停更会在这里照实说**

退出码：0 正常起服务；2 参数不对（没有 token、库不存在、端口不通）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from starlette.applications import Starlette              # noqa: E402
from starlette.requests import Request                    # noqa: E402
from starlette.responses import JSONResponse              # noqa: E402
from starlette.routing import Route                       # noqa: E402

from core.settings import load_settings                   # noqa: E402

CST = timezone(timedelta(hours=8))
MAX_DAYS = 2000
MAX_LIMIT = 500
DEFAULT_TOKEN_FILE = "data_store/mobile_token.txt"


class ApiError(Exception):
    """带状态码与错误码的业务失败；不要让异常冒到 ASGI 层变成 500。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Json(JSONResponse):
    """带 `charset=utf-8` 的 JSON 响应。

    JSON 规范默认 UTF-8，手机端（dart:io 显式 utf8 解码）不看这个头；但**老版本
    Windows PowerShell 的 Invoke-RestMethod 在没有 charset 时按 ISO-8859-1 解码**，
    实测把中文全弄成乱码——排查时会被误当成接口写错了。加上这个头没有代价。
    """

    media_type = "application/json; charset=utf-8"


def now() -> datetime:
    return datetime.now(CST)


def iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


@contextmanager
def read_only(db_path: Path):
    """只读连接。

    `mode=ro` 是文件层的保证（连 SQLite 都不允许写），`query_only` 是连接层的第二道；
    同时打开 `row_factory` 让下面按列名取值，避免表结构微调时静默错位。
    """
    if not db_path.is_file():
        raise ApiError(503, "MOBILE-503", f"账本不存在：{db_path}")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        yield con
    finally:
        con.close()


def rows(con: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, tuple(params))]


def one(con: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> dict | None:
    row = con.execute(sql, tuple(params)).fetchone()
    return dict(row) if row else None


class Paths:
    """这台机器上所有输入的路径。全部可被命令行覆盖，测试里指向临时目录。"""

    def __init__(self, *, database: Path, reports: Path, logs: Path, cache: Path,
                 day_log: Path, backup: Path,
                 universe: Path, settings=None):
        self.database = database
        self.reports = reports
        self.logs = logs
        self.cache = cache
        self.day_log = day_log
        self.backup = backup
        self.universe = universe
        # 只有 `/api/plan` 用得上：阈值全在 config.yaml 里，接口不自己编一套。
        # 测试里可以不传——那时计划接口会照实回 503，而不是拿默认值凑一张表。
        self.settings = settings

    @classmethod
    def from_settings(cls, settings, root: Path) -> "Paths":
        p = settings.paths
        cache = Path(p.raw_cache or p.data_store)
        return cls(
            database=Path(p.database),
            reports=Path(p.reports),
            logs=Path(p.logs),
            cache=cache,
            day_log=root / "logs" / "paper" / "day_log.md",
            backup=root / "data_store" / "backup",
            universe=cache / "universe.parquet",
            settings=settings,
        )


# ---------------------------------------------------------------- 读取事实

def _names(universe: Path) -> dict[str, str]:
    """代码→名称。universe.parquet 只有一百来 KB，读不起眼但每次请求都读也不划算，
    所以按 mtime 缓存；解析失败返回空表——名称是装饰，不该让整个接口挂掉。"""
    try:
        stat = universe.stat()
    except OSError:
        return {}
    cached = getattr(_names, "_cache", None)
    if cached and cached[0] == (stat.st_mtime, stat.st_size):
        return cached[1]
    try:
        import pandas as pd
        frame = pd.read_parquet(universe, columns=["code", "name"])
        mapping = {str(c).zfill(6): str(n) for c, n in zip(frame["code"], frame["name"])}
    except Exception:                     # noqa: BLE001 —— 缺名称不是故障
        mapping = {}
    _names._cache = ((stat.st_mtime, stat.st_size), mapping)
    return mapping


def _equity(con: sqlite3.Connection) -> list[dict]:
    return rows(con, "SELECT trade_date, cash, market_value, total_value, pnl, "
                     "cumulative_return FROM daily_equity ORDER BY trade_date")


def _drawdown(series: list[dict]) -> list[dict]:
    """逐日回撤：以当时的峰值为分母。**不能**用最后一天的峰值套到历史上——
    那是"事后看最大回撤"，与当天能看到的东西不是一回事。"""
    peak = None
    out = []
    for row in series:
        value = row["total_value"]
        peak = value if peak is None or value > peak else peak
        row = dict(row)
        row["peak"] = round(peak, 2)
        row["drawdown_pct"] = round((value / peak - 1) * 100, 4) if peak else None
        out.append(row)
    return out


def _day_log_tail(path: Path) -> dict:
    if not path.is_file():
        return {"available": False}
    lines = [l for l in path.read_text(encoding="utf-8", errors="replace").splitlines() if l.startswith("|")]
    data = [l for l in lines if not re.match(r"^\|\s*-", l) and "运行日" not in l]
    if not data:
        return {"available": False}
    cells = [c.strip() for c in data[-1].strip("|").split("|")]
    return {"available": True, "ran_on": cells[0] if cells else None,
            "result": cells[1] if len(cells) > 1 else None,
            "note": cells[2] if len(cells) > 2 else None}


def _prices_freshness(cache: Path) -> dict:
    path = Path(cache) / "prices.parquet"
    try:
        stat = path.stat()
    except OSError:
        return {"available": False, "reason": f"没有 {path.name}"}
    cached = getattr(_prices_freshness, "_cache", None)
    if cached and cached[0] == (stat.st_mtime_ns, stat.st_size):
        return cached[1]
    try:
        import pandas as pd
        frame = pd.read_parquet(path, columns=["date"])
        days = pd.to_datetime(frame["date"], errors="coerce").dropna()
        through = days.max().strftime("%Y-%m-%d") if len(days) else None
    except Exception as exc:                     # noqa: BLE001 —— 读不到就照实说缺
        return {"available": False, "reason": type(exc).__name__}
    out = {"available": True, "through": through,
           "synced_at": datetime.fromtimestamp(stat.st_mtime, CST).isoformat(timespec="seconds")}
    _prices_freshness._cache = ((stat.st_mtime_ns, stat.st_size), out)
    return out


def _report(reports: Path, today: date) -> dict:
    folder = Path(reports) / "daily"
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    if not files:
        return {"available": False, "reason": "reports/daily 下没有日报"}
    newest = files[-1]
    text = newest.read_text(encoding="utf-8", errors="replace")
    want = ("滚动 IC", "同期基准", "超额", "空仓归因", "当前回撤")
    lines = [l.strip() for l in text.splitlines() if any(w in l for w in want)]
    try:
        day = date.fromisoformat(newest.stem)
        stale = (today - day).days
    except ValueError:
        stale = None
    return {"available": True, "file": newest.name, "date": newest.stem,
            "stale_days": stale, "highlights": lines[:12], "size": len(text)}


def summary(con: sqlite3.Connection, paths: Paths) -> dict:
    account = one(con, "SELECT initial_cash, cash, frozen_cash, created_at, updated_at FROM account ORDER BY id LIMIT 1")
    series = _equity(con)
    latest = series[-1] if series else None
    prev = series[-2] if len(series) > 1 else None
    with_dd = _drawdown(series) if series else []
    peak_row = max(with_dd, key=lambda r: r["total_value"]) if with_dd else None
    positions = rows(con, "SELECT code, qty, sellable_qty, avg_cost, last_price, market_value, buy_date FROM positions")
    market_value = round(sum(p["market_value"] or 0 for p in positions), 2)
    total = latest["total_value"] if latest else (round((account["cash"] if account else 0) + market_value, 2))
    day_change = None
    if latest and prev:
        day_change = round(latest["total_value"] - prev["total_value"], 2)
    return {
        "account": {
            "initial_cash": account["initial_cash"] if account else None,
            "cash": account["cash"] if account else None,
            "frozen_cash": account["frozen_cash"] if account else None,
            "updated_at": iso(account["updated_at"]) if account else None,
        },
        "equity": {
            "trade_date": latest["trade_date"] if latest else None,
            "total_value": round(total, 2),
            "pnl": round(total - account["initial_cash"], 2) if account else None,
            "cumulative_return_pct": round((total / account["initial_cash"] - 1) * 100, 4) if account and account["initial_cash"] else None,
            "prev_trade_date": prev["trade_date"] if prev else None,
            "day_change": day_change,
            "day_change_pct": round(day_change / prev["total_value"] * 100, 4) if day_change is not None and prev["total_value"] else None,
            "peak_value": peak_row["total_value"] if peak_row else None,
            "peak_date": peak_row["trade_date"] if peak_row else None,
            "drawdown_pct": with_dd[-1]["drawdown_pct"] if with_dd else None,
            "days": len(series),
            "since": series[0]["trade_date"] if series else None,
        },
        "exposure": {
            "positions": len(positions),
            "market_value": market_value,
            "cash": round(account["cash"], 2) if account else None,
            "exposure_pct": round(market_value / total * 100, 2) if total else None,
        },
        "freshness": {
            "prices": _prices_freshness(paths.cache),
            "equity_through": latest["trade_date"] if latest else None,
        },
    }


def positions(con: sqlite3.Connection, paths: Paths) -> dict:
    names = _names(paths.universe)
    items = rows(con, "SELECT code, qty, sellable_qty, avg_cost, last_price, market_value, buy_date, updated_at FROM positions")
    for item in items:
        item["name"] = names.get(item["code"])
        cost = (item["avg_cost"] or 0) * (item["qty"] or 0)
        item["cost_value"] = round(cost, 2)
        item["unrealized"] = round((item["market_value"] or 0) - cost, 2)
        item["unrealized_pct"] = round((item["market_value"] / cost - 1) * 100, 4) if cost else None
        item["updated_at"] = iso(item["updated_at"])
    return {"items": items, "count": len(items)}


def equity_series(con: sqlite3.Connection, days: int) -> dict:
    series = _equity(con)
    if not series:
        return {"items": [], "days": 0}
    trimmed = _drawdown(series)[-days:]
    return {"items": trimmed, "days": len(trimmed), "total_days": len(series)}


def trades(con: sqlite3.Connection, paths: Paths, limit: int) -> dict:
    names = _names(paths.universe)
    items = rows(con, "SELECT id, order_id, code, side, price, qty, fee, traded_at FROM trades "
                      "ORDER BY traded_at DESC, id DESC LIMIT ?", (limit,))
    for item in items:
        item["name"] = names.get(item["code"])
        item["amount"] = round((item["price"] or 0) * (item["qty"] or 0), 2)
    return {"items": items, "count": len(items)}


def orders(con: sqlite3.Connection, paths: Paths, state: str) -> dict:
    names = _names(paths.universe)
    where = "" if state == "all" else "WHERE status NOT IN ('FILLED','CANCELLED')"
    items = rows(con, f"SELECT id, code, side, qty, price, filled_qty, avg_fill_price, fee, status, "
                      f"reason, created_at, updated_at FROM orders {where} ORDER BY created_at DESC LIMIT 50")
    for item in items:
        item["name"] = names.get(item["code"])
    attempts = rows(con, "SELECT attempted_at, code, side, qty, rejected_by, value, threshold, note "
                         "FROM order_attempts ORDER BY attempted_at DESC, id DESC LIMIT 20")
    for item in attempts:
        item["name"] = names.get(item["code"])
    return {"orders": items, "unfilled_attempts": attempts, "state": state}


def watchlist(con: sqlite3.Connection, paths: Paths, limit: int) -> dict:
    names = _names(paths.universe)
    latest = one(con, "SELECT MAX(trade_date) AS day FROM daily_universe")
    day = latest["day"] if latest else None
    if not day:
        return {"trade_date": None, "items": []}
    items = rows(con, "SELECT code, score, rank, in_candidates, buy_signal, skip_reason "
                      "FROM daily_universe WHERE trade_date=? ORDER BY rank LIMIT ?", (day, limit))
    for item in items:
        item["name"] = names.get(item["code"])
    held = {p["code"] for p in rows(con, "SELECT code FROM positions")}
    for item in items:
        item["held"] = item["code"] in held
    return {"trade_date": day, "items": items}


# ---------------------------------------------------------------- 调仓计划
# 手机上的那半张「模拟交易」页首：下一个调仓日卖什么、买什么、每行为什么。
# **这里不重新实现一遍规则**——日历、卖出、候选、预算全部来自 core/rebalance_plan.py，
# 与桌面端 app.py 12.4 是同一个 `build()`。接口的活只有两件：从库里凑齐入参、
# 把算不出来的地方（缺日历、缺名次表、缺收盘价）照实写进 `notes`。
PLAN_TTL = 600.0        # 日历与收盘价一天只有一个版本；`prices.parquet` 冷读一次约 0.3 秒
_memo: dict[Any, tuple[float, Any]] = {}


def _memo_get(key: Any, build, ttl: float = PLAN_TTL):
    """按（文件 mtime、参数）缓存。键里带 mtime，数据一换就失效，不靠时钟对不对。"""
    hit = _memo.get(key)
    if hit is not None and hit[0] > time.time():
        return hit[1]
    value = build()
    _memo[key] = (time.time() + ttl, value)
    return value


def _stamp(path: Path) -> tuple:
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (None, None)


def _calendar(cache: Path, as_of: date) -> list[date]:
    from core.rebalance_plan import calendar_from_cache

    key = ("calendar", str(cache), _stamp(cache / "prices.parquet"),
           _stamp(cache / "index.parquet"), as_of)
    return _memo_get(key, lambda: calendar_from_cache(cache, as_of))


def _closes(cache: Path, day: str, codes: tuple[str, ...]) -> dict[str, float]:
    """候选股的净值日收盘价——与跟单核对表同一个函数（`order_ticket.latest_closes`）。"""
    from tools.order_ticket import latest_closes

    if not codes:
        return {}
    key = ("closes", str(cache), _stamp(cache / "prices.parquet"), day, codes)
    return _memo_get(key, lambda: latest_closes(cache, day, list(codes)))


def _pending(con: sqlite3.Connection) -> dict[str, dict[str, dict]]:
    """账本里未了结的委托，按（代码, 方向）索引——`advise()` 与空位式子都要它。"""
    out: dict[str, dict[str, dict]] = {}
    for r in rows(con, "SELECT code, side, qty, reason FROM orders"
                       " WHERE status IN ('NEW', 'PENDING', 'PARTIALLY_FILLED')"):
        out.setdefault(str(r["code"]), {})[str(r["side"])] = dict(r)
    return out


def _ranks(con: sqlite3.Connection) -> tuple[str | None, dict[str, int | None]]:
    """最近一次名次表：`(名次日, {代码: 名次})`。表空时 `(None, {})`。"""
    day = one(con, "SELECT MAX(trade_date) AS day FROM daily_universe")
    if not day or not day["day"]:
        return None, {}
    out: dict[str, int | None] = {}
    for r in rows(con, "SELECT code, rank FROM daily_universe WHERE trade_date = ?", (day["day"],)):
        out[str(r["code"])] = None if r["rank"] is None else int(r["rank"])
    return str(day["day"]), out


def _book(con: sqlite3.Connection, ranks: dict[str, int | None]) -> list[dict]:
    """持仓 + 每张建议要用的两样账本事实：持有几个交易日、最后一次有名次是哪天。

    与 app.py `_holdings` 同一口径。持有天数按账本的净值日历数（不是自然日）——
    时间止损用的是交易日。
    """
    out: list[dict] = []
    for r in rows(con, "SELECT code, qty, sellable_qty, avg_cost, buy_date, last_price,"
                       " market_value FROM positions WHERE qty > 0 ORDER BY code"):
        code = str(r["code"])
        last = one(con, "SELECT MAX(trade_date) AS day FROM daily_universe"
                        " WHERE code = ? AND rank IS NOT NULL", (code,))
        held = one(con, "SELECT COUNT(*) AS n FROM daily_equity WHERE trade_date > ?",
                   (str(r["buy_date"]),))
        out.append({
            "code": code,
            "qty": int(r["qty"]),
            "sellable": int(r["sellable_qty"] or 0),
            "cost": float(r["avg_cost"] or 0.0),
            "buy_date": str(r["buy_date"]),
            "last_price": None if r["last_price"] is None else float(r["last_price"]),
            "market_value": None if r["market_value"] is None else float(r["market_value"]),
            "rank": ranks.get(code),
            "held_days": int((held or {}).get("n") or 0),
            "last_rank_day": (last or {}).get("day"),
        })
    return out


def plan(con: sqlite3.Connection, paths: Paths) -> dict:
    """调仓计划。每一行都能指回一条规则（7.6 / 7.7 / 8.2 / 7.2.7），不预测行情。

    锚点是**净值日与行情末日里较晚的那个**（同 app.py `_anchor`）：行情已经走到周五
    而账本停在周四时，真实的"还有几天"要从周五数，按账本数会多算一天，而那一天正好
    是挂单日。
    """
    from core.rebalance_plan import DISCLAIMER, build as build_plan

    settings = paths.settings
    if settings is None:
        raise ApiError(503, "MOBILE-503",
                       "接口进程没带策略配置（config.yaml），调仓计划算不出来")
    account = one(con, "SELECT cash FROM account ORDER BY id LIMIT 1")
    latest = one(con, "SELECT trade_date, total_value FROM daily_equity"
                      " ORDER BY trade_date DESC LIMIT 1")
    if account is None and latest is None:
        raise ApiError(503, "MOBILE-503", "账本还没建立：没有 account 行，也没有净值行")
    cash = float((account or {}).get("cash") or 0.0)
    if latest is not None and latest["total_value"] is not None:
        total = float(latest["total_value"])
    else:                       # 没有净值行时现算（与首页同一口径）：预算要的是"现在有多少钱"
        held = one(con, "SELECT COALESCE(SUM(market_value), 0) AS v FROM positions WHERE qty > 0")
        total = cash + float((held or {}).get("v") or 0.0)

    equity_day = None
    if latest is not None and latest["trade_date"]:
        try:
            equity_day = date.fromisoformat(str(latest["trade_date"]))
        except ValueError:
            equity_day = None            # 日期不是 ISO 就当我没看见，下面 `left` 会照实说算不出来

    cache = Path(paths.cache)
    calendar = _calendar(cache, now().date())
    candidates_days = [d for d in (equity_day, calendar[-1] if calendar else None) if d is not None]
    anchor = max(candidates_days) if candidates_days else None

    rank_day, ranks = _ranks(con)
    book = _book(con, ranks)
    sub_rank = int(settings.strategy.sub_rank)
    # 只取可能被选中那一段（前 sub_rank 名）的收盘价：再远的名次不会被买。
    codes = tuple(code for code, rank in ranks.items() if rank is not None and rank <= sub_rank)
    closes = _closes(cache, rank_day, codes) if rank_day else {}

    built = build_plan(
        day=anchor, calendar=calendar, every=settings.strategy.rebalance_days,
        holdings=book, ranks=ranks, rank_day=rank_day, pending=_pending(con),
        cash=cash, total_value=total, settings=settings,
        names=_names(paths.universe), closes=closes)

    out = dict(built)
    out["next_day"] = None if built["next_day"] is None else str(built["next_day"])
    out["calendar_days"] = len(calendar)
    out["total_value"] = round(total, 2)
    # 金额统一到分：`18.67 * 600` 会给出 11202.000000000002，客户端还得自己截一次
    for key in ("cash", "proceeds", "available", "need", "shortfall"):
        out[key] = round(float(out.get(key) or 0.0), 2)
    out["rule"] = {
        "rebalance_days": int(settings.strategy.rebalance_days),
        "n_hold": int(settings.strategy.n_hold),
        "buy_rank": int(settings.strategy.buy_rank),
        "sub_rank": sub_rank,
        "sell_rank": int(settings.strategy.sell_rank),
        "time_stop_days": int(settings.strategy.time_stop_days),
        "max_holdings": int(settings.risk.max_holdings),
        "amount_min": float(settings.risk.amount_min),
        "amount_max": float(settings.risk.amount_max),
    }
    # 这句话必须和表一起出现；桌面端与手机端从同一个常量取（core.rebalance_plan）。
    out["disclaimer"] = DISCLAIMER
    return out


def status(paths: Paths) -> dict:
    db = Path(paths.database)
    backups = []
    if Path(paths.backup).is_dir():
        backups = sorted((p.name, p.stat().st_mtime) for p in Path(paths.backup).glob("*aquant*"))
    stat = db.stat() if db.is_file() else None
    return {
        "database": {
            "path": str(db),
            "exists": stat is not None,
            "size_mb": round(stat.st_size / 1e6, 1) if stat else None,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, CST).isoformat() if stat else None,
            "auto_backups": len(backups),
            "latest_backup": backups[-1][0] if backups else None,
        },
        "paper_day": _day_log_tail(Path(paths.day_log)),
        "reports": _report(Path(paths.reports), now().date()),
    }


# ---------------------------------------------------------------- HTTP 外壳

def _token_from(args) -> str:
    if args.token:
        return args.token.strip()
    if args.token_file:
        path = Path(args.token_file)
        if not path.is_file():
            raise ApiError(2, "MOBILE-002", f"token 文件不存在：{path}")
        value = path.read_text(encoding="utf-8").strip()
        if not value:
            raise ApiError(2, "MOBILE-002", f"token 文件是空的：{path}")
        return value
    env = os.environ.get("AQUANT_MOBILE_TOKEN", "").strip()
    if env:
        return env
    raise ApiError(2, "MOBILE-002",
                   "没有 token：用 --token、--token-file 或 AQUANT_MOBILE_TOKEN 给一个。"
                   "这个接口后面是持仓与净值，不提供匿名模式。")


def build_app(paths: Paths, token: str) -> Starlette:
    """把读逻辑挂到 HTTP 上。鉴权放在最外层，未通过时连库都不打开。"""

    def _authorised(request: Request) -> bool:
        header = request.headers.get("x-auth-token") or ""
        if not header:
            bearer = request.headers.get("authorization") or ""
            header = bearer[7:] if bearer.lower().startswith("bearer ") else ""
        return bool(header) and secrets.compare_digest(header, token)

    def _guard(request: Request) -> None:
        if not _authorised(request):
            raise ApiError(401, "MOBILE-401", "token 缺失或不对")

    async def health(request: Request):
        return Json({"ok": True, "service": "aquant-mobile", "requires_token": True})

    def _wrap(handler):
        async def endpoint(request: Request):
            started = time.perf_counter()
            try:
                _guard(request)
                with read_only(paths.database) as con:
                    payload = handler(request, con)
                body = {"data": payload,
                        "meta": {"generated_at": now().isoformat(timespec="seconds"),
                                 "read_only": True, "source": "aquant.db"}}
                code = 200
            except ApiError as exc:
                body = {"error": {"code": exc.code, "message": exc.message}}
                code = exc.status
            except sqlite3.Error as exc:
                body = {"error": {"code": "MOBILE-500", "message": f"读库失败（{type(exc).__name__}）"}}
                code = 500
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            _audit(request, code, elapsed)
            return Json(body, status_code=code)
        return endpoint

    def _audit(request: Request, code: int, elapsed: float) -> None:
        """一行 JSON 一行请求。**不记 token**——日志经常被复制粘贴出去。"""
        try:
            log = Path(paths.logs) / "mobile_api.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": now().isoformat(timespec="seconds"),
                                     "path": request.url.path, "query": str(request.url.query),
                                     "status": code, "ms": elapsed,
                                     "client": request.client.host if request.client else None},
                                    ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _int_param(request: Request, name: str, default: int, low: int, high: int) -> int:
        raw = request.query_params.get(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ApiError(400, "MOBILE-400", f"{name} 必须是整数")
        if not low <= value <= high:
            raise ApiError(400, "MOBILE-400", f"{name} 必须在 {low}..{high} 之间")
        return value

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/summary", _wrap(lambda r, con: summary(con, paths))),
        Route("/api/positions", _wrap(lambda r, con: positions(con, paths))),
        Route("/api/equity", _wrap(lambda r, con: equity_series(con, _int_param(r, "days", 120, 1, MAX_DAYS)))),
        Route("/api/trades", _wrap(lambda r, con: trades(con, paths, _int_param(r, "limit", 30, 1, MAX_LIMIT)))),
        Route("/api/orders", _wrap(lambda r, con: orders(
            con, paths, "all" if r.query_params.get("state") == "all" else "pending"))),
        Route("/api/watchlist", _wrap(lambda r, con: watchlist(con, paths, _int_param(r, "limit", 10, 1, 100)))),
        Route("/api/plan", _wrap(lambda r, con: plan(con, paths))),
        Route("/api/status", _wrap(lambda r, con: status(paths))),
        Route("/api/report", _wrap(lambda r, con: _report(Path(paths.reports), now().date()))),
    ]

    async def not_found(request: Request, exc):
        return Json({"error": {"code": "MOBILE-404", "message": "没有这个路径"}}, status_code=404)

    async def not_allowed(request: Request, exc):
        return Json({"error": {"code": "MOBILE-405", "message": "只读接口，只接受 GET"}}, status_code=405)

    return Starlette(routes=routes, exception_handlers={404: not_found, 405: not_allowed})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AQuantAI 手机端只读接口")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--host", default="127.0.0.1",
                        help="手机要访问就得组网并改成 0.0.0.0 或 Tailscale 地址")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--token")
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)

    try:
        token = _token_from(args)
        settings = load_settings(args.config)
        paths = Paths.from_settings(settings, Path(args.root))
        if not paths.database.is_file():
            raise ApiError(2, "MOBILE-002", f"账本不存在：{paths.database}")
    except ApiError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 2

    app = build_app(paths, token)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"注意：监听 {args.host}，同网段/组网内的设备都能连到；确认已经组网（Tailscale/WireGuard）"
              f"而不是把端口暴露到公网。", file=sys.stderr)
    print(f"AQuantAI mobile API on http://{args.host}:{args.port}  (db={paths.database})", flush=True)

    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
