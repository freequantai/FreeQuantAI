# Copyright https://aquantai.hongsu.top/

"""数据库读写：账户、持仓、订单、成交、净值、风控事件、行业快照。

这一层只做两件事：**写对的 SQL** 和 **守住状态机的合法迁移**。业务判断（该不该
下单、该降几档）在 risk/ 与 trading/ 里，不在这里——把规则混进 SQL 之后，
"这条拒绝是哪个环节做的"就再也说不清了（11.12 的意义正在于每一步拒绝都要留痕）。

订单状态机（10.2）：

    NEW ──► PENDING ──► PARTIALLY_FILLED ──► FILLED
     │         │                │
     │         ├──► CANCELLED ◄─┘
     └──► REJECTED

`FILLED` / `CANCELLED` / `REJECTED` 是终态，不能再变。**同一个状态重复写入是允许的**
（幂等重试），但"已成交 → 挂单中"这类回退必须当场报错：那种回退只可能来自并发写
或逻辑错，让它在库里悄悄发生，最终会变成一份对不上的账。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from database.db import Database

__all__ = [
    "RepositoryError",
    "OrderStateError",
    "ORDER_STATES",
    "TERMINAL_STATES",
    "ALLOWED_TRANSITIONS",
    "new_id",
    "Repository",
]

ORDER_STATES = ("NEW", "PENDING", "PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED")
TERMINAL_STATES = frozenset({"FILLED", "CANCELLED", "REJECTED"})
OPEN_STATES = ("NEW", "PENDING", "PARTIALLY_FILLED")

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "NEW": frozenset({"PENDING", "REJECTED", "CANCELLED"}),
    "PENDING": frozenset({"PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED"}),
    "PARTIALLY_FILLED": frozenset({"PARTIALLY_FILLED", "FILLED", "CANCELLED"}),
    "FILLED": frozenset(),
    "CANCELLED": frozenset(),
    "REJECTED": frozenset(),
}


class RepositoryError(RuntimeError):
    """库层面的约束被违反（重复主键、找不到账户、空值等）。"""


class OrderStateError(RepositoryError):
    """非法的订单状态迁移。"""


def new_id(prefix: str) -> str:
    """订单号 / 成交号。带前缀是为了在日志里一眼看出是什么东西。"""
    return f"{prefix}{uuid.uuid4().hex[:20]}"


# "不改这一列"的哨兵。用它而不是 `None`，是因为 `None` 在决策列里有确定含义：
# 把 `skip_reason` 清空、把 `order_id` 置空（撤单之后必须能置空）。
_UNSET = object()


def _iso(value: date | datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat(sep=" ")
    return value.isoformat()


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ================================================================ 账户（11.1）
    def ensure_account(self, initial_cash: float, now: date | datetime | str) -> int:
        """取账户；没有就按初始资金建一个。

        已有账户的初始资金与配置不一致时**报错而不是改**：那说明要么配置被改过，
        要么拿错了库文件，两种情况下静默覆盖都会让历史净值失去参照。
        """
        row = self.db.conn.execute("SELECT id, initial_cash FROM account ORDER BY id LIMIT 1").fetchone()
        stamp = _iso(now)
        if row is not None:
            if abs(float(row["initial_cash"]) - float(initial_cash)) > 0.5:
                raise RepositoryError(
                    f"库里的初始资金 {row['initial_cash']:,.2f} 与配置 {initial_cash:,.2f} 不一致；"
                    "换库文件或改配置，不要直接覆盖"
                )
            return int(row["id"])
        cur = self.db.conn.execute(
            "INSERT INTO account (initial_cash, cash, frozen_cash, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?)",
            (float(initial_cash), float(initial_cash), stamp, stamp),
        )
        self.db.conn.commit()
        return int(cur.lastrowid)

    def account(self, account_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM account"
        params: tuple = ()
        if account_id is not None:
            sql += " WHERE id = ?"
            params = (account_id,)
        row = self.db.conn.execute(sql + " ORDER BY id LIMIT 1", params).fetchone()
        if row is None:
            raise RepositoryError("账户不存在；先 ensure_account()")
        return dict(row)

    def update_cash(self, account_id: int, cash: float, frozen_cash: float = 0.0,
                    now: date | datetime | str | None = None) -> None:
        self.db.conn.execute(
            "UPDATE account SET cash = ?, frozen_cash = ?, updated_at = ? WHERE id = ?",
            (round(float(cash), 2), round(float(frozen_cash), 2), _iso(now) or _iso(datetime.now()), account_id),
        )
        self.db.conn.commit()

    # ================================================================ 持仓（11.2）
    def upsert_position(self, account_id: int, code: str, qty: int, sellable_qty: int,
                        avg_cost: float, buy_date: date | str, last_price: float | None = None,
                        now: date | datetime | str | None = None) -> None:
        if qty < 0 or sellable_qty < 0:
            raise RepositoryError("持仓数量不能为负；要清仓请用 delete_position()")
        if sellable_qty > qty:
            raise RepositoryError(f"可卖数量({sellable_qty}) 不能大于持仓({qty})：T+1 只限制卖出，不制造股份")
        market_value = None if last_price is None else round(qty * float(last_price), 2)
        self.db.conn.execute(
            "INSERT INTO positions (account_id, code, qty, sellable_qty, avg_cost, buy_date, "
            "last_price, market_value, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account_id, code) DO UPDATE SET "
            "qty=excluded.qty, sellable_qty=excluded.sellable_qty, avg_cost=excluded.avg_cost, "
            "buy_date=excluded.buy_date, last_price=excluded.last_price, "
            "market_value=excluded.market_value, updated_at=excluded.updated_at",
            (account_id, code, int(qty), int(sellable_qty), round(float(avg_cost), 4), _iso(buy_date),
             None if last_price is None else round(float(last_price), 4), market_value,
             _iso(now) or _iso(datetime.now())),
        )
        self.db.conn.commit()

    def delete_position(self, account_id: int, code: str) -> None:
        self.db.conn.execute("DELETE FROM positions WHERE account_id = ? AND code = ?", (account_id, code))
        self.db.conn.commit()

    def positions(self, account_id: int) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM positions WHERE account_id = ? ORDER BY code", (account_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def position(self, account_id: int, code: str) -> dict[str, Any] | None:
        row = self.db.conn.execute(
            "SELECT * FROM positions WHERE account_id = ? AND code = ?", (account_id, code)
        ).fetchone()
        return dict(row) if row else None

    # ================================================================ 订单（11.3）
    def insert_order(self, order_id: str, account_id: int, code: str, side: str, qty: int,
                     price: float, now: date | datetime | str, status: str = "NEW",
                     reason: str | None = None) -> str:
        if side not in ("BUY", "SELL"):
            raise RepositoryError(f"side 只能是 BUY/SELL，收到 {side!r}")
        if status not in ORDER_STATES:
            raise RepositoryError(f"未知的订单状态 {status!r}")
        if qty <= 0 or price <= 0:
            raise RepositoryError("数量与价格必须为正")
        stamp = _iso(now)
        try:
            self.db.conn.execute(
                "INSERT INTO orders (id, account_id, code, side, qty, price, filled_qty, fee, "
                "status, reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)",
                (order_id, account_id, code, side, int(qty), round(float(price), 4), status, reason, stamp, stamp),
            )
        except sqlite3.IntegrityError as exc:
            raise RepositoryError(f"订单号 {order_id} 已存在（10.3 的去重要求）") from exc
        self.db.conn.commit()
        return order_id

    def update_order_status(self, order_id: str, status: str, now: date | datetime | str,
                            reason: str | None = None) -> None:
        row = self.db.conn.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise RepositoryError(f"订单 {order_id} 不存在")
        current = str(row["status"])
        if status not in ORDER_STATES:
            raise RepositoryError(f"未知的订单状态 {status!r}")
        if status == current:
            return  # 幂等重试，不报错
        if status not in ALLOWED_TRANSITIONS[current]:
            raise OrderStateError(
                f"非法状态迁移 {current} → {status}（订单 {order_id}）；"
                f"允许的目标状态：{sorted(ALLOWED_TRANSITIONS[current]) or '无（终态）'}"
            )
        self.db.conn.execute(
            "UPDATE orders SET status = ?, reason = COALESCE(?, reason), updated_at = ? WHERE id = ?",
            (status, reason, _iso(now), order_id),
        )
        self.db.conn.commit()

    def order(self, order_id: str) -> dict[str, Any] | None:
        row = self.db.conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    def orders(self, status: str | Sequence[str] | None = None, code: str | None = None,
               limit: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM orders"
        where, params = [], []
        if status is not None:
            states = [status] if isinstance(status, str) else list(status)
            where.append(f"status IN ({','.join('?' * len(states))})")
            params.extend(states)
        if code is not None:
            where.append("code = ?")
            params.append(code)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(r) for r in self.db.conn.execute(sql, params).fetchall()]

    def orders_between(self, start: date | str, end: date | str,
                       side: str | None = None) -> list[dict[str, Any]]:
        """按**下单日**取单子（`created_at` 的日期部分，闭区间）。

        7.6.1a 的补位判断要问两件事："昨天有没有强制离场"，"这个周期里补过没有"。
        两个问题都不能靠内存状态——回测是逐日重放，进程重启后内存里什么都没有，
        答案必须能从落盘的 `orders` 里读出来。
        """
        sql = "SELECT * FROM orders WHERE date(created_at) BETWEEN date(?) AND date(?)"
        params: list[Any] = [_iso(start), _iso(end)]
        if side is not None:
            sql += " AND side = ?"
            params.append(side)
        rows = self.db.conn.execute(sql + " ORDER BY created_at, id", params).fetchall()
        return [dict(r) for r in rows]

    def open_orders(self, account_id: int | None = None) -> list[dict[str, Any]]:
        sql = f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(OPEN_STATES))})"
        params: list[Any] = list(OPEN_STATES)
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        return [dict(r) for r in self.db.conn.execute(sql + " ORDER BY created_at", params).fetchall()]

    def has_open_order(self, code: str, side: str) -> bool:
        """重复订单检查（8.3 第 14 条）：同一标的同方向还有未了结的单子就不要再下一张。"""
        sql = (f"SELECT 1 FROM orders WHERE code = ? AND side = ? "
               f"AND status IN ({','.join('?' * len(OPEN_STATES))}) LIMIT 1")
        return self.db.conn.execute(sql, (code, side, *OPEN_STATES)).fetchone() is not None

    # ================================================================ 成交（11.4）
    def insert_trade(self, trade_id: str, order_id: str, code: str, side: str, price: float,
                     qty: int, fee: float, traded_at: date | datetime | str) -> str:
        if self.db.conn.execute("SELECT 1 FROM orders WHERE id = ?", (order_id,)).fetchone() is None:
            raise RepositoryError(f"成交挂在一个不存在的订单上：{order_id}（外键检查已开）")
        try:
            self.db.conn.execute(
                "INSERT INTO trades (id, order_id, code, side, price, qty, fee, traded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (trade_id, order_id, code, side, round(float(price), 4), int(qty),
                 round(float(fee), 2), _iso(traded_at)),
            )
        except sqlite3.IntegrityError as exc:
            raise RepositoryError(f"成交号 {trade_id} 重复") from exc
        self.db.conn.commit()
        return trade_id

    def trades(self, order_id: str | None = None) -> list[dict[str, Any]]:
        if order_id is None:
            rows = self.db.conn.execute("SELECT * FROM trades ORDER BY traded_at").fetchall()
        else:
            rows = self.db.conn.execute(
                "SELECT * FROM trades WHERE order_id = ? ORDER BY traded_at", (order_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def apply_fill(self, order_id: str, price: float, qty: int, fee: float,
                   traded_at: date | datetime | str) -> str:
        """记一笔成交并把订单的 `filled_qty / 均价 / 状态` 推进一步。

        状态由"累计成交量 vs 委托量"决定，不由调用方指定——让调用方指定就是把
        "部分成交被写成全成交"这种错误交给每个调用点各自避免。
        """
        order = self.order(order_id)
        if order is None:
            raise RepositoryError(f"订单 {order_id} 不存在")
        if order["status"] in TERMINAL_STATES:
            raise OrderStateError(f"订单 {order['status']} 已是终态，不能再成交")
        if order["status"] not in ("PENDING", "PARTIALLY_FILLED"):
            raise OrderStateError(
                f"订单状态 {order['status']} 不能成交：先标记 PENDING 再撮合（10.2）。"
                "允许直接成交会绕开'已提交'这个事实，事后无法区分'没发出去'和'发出去了没成交'。"
            )
        filled = int(order["filled_qty"]) + int(qty)
        if filled > int(order["qty"]):
            raise RepositoryError(f"累计成交 {filled} 超过委托 {order['qty']}")
        prev_amount = float(order["avg_fill_price"] or 0.0) * int(order["filled_qty"])
        avg = (prev_amount + float(price) * int(qty)) / filled
        trade_id = new_id("T")
        self.insert_trade(trade_id, order_id, order["code"], order["side"], price, qty, fee, traded_at)
        status = "FILLED" if filled == int(order["qty"]) else "PARTIALLY_FILLED"
        self.db.conn.execute(
            "UPDATE orders SET filled_qty = ?, avg_fill_price = ?, fee = fee + ?, status = ?, updated_at = ? "
            "WHERE id = ?",
            (filled, round(avg, 6), round(float(fee), 2), status, _iso(traded_at), order_id),
        )
        self.db.conn.commit()
        return trade_id

    # ================================================================ 净值（11.7）
    def record_equity(self, trade_date: date | str, account_id: int, cash: float,
                      market_value: float, total_value: float, pnl: float,
                      cumulative_return: float) -> None:
        self.db.conn.execute(
            "INSERT INTO daily_equity (trade_date, account_id, cash, market_value, total_value, "
            "pnl, cumulative_return) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(trade_date, account_id) DO UPDATE SET "
            "cash=excluded.cash, market_value=excluded.market_value, total_value=excluded.total_value, "
            "pnl=excluded.pnl, cumulative_return=excluded.cumulative_return",
            (_iso(trade_date), account_id, round(float(cash), 2), round(float(market_value), 2),
             round(float(total_value), 2), round(float(pnl), 2), round(float(cumulative_return), 8)),
        )
        self.db.conn.commit()

    def equity_series(self, account_id: int) -> pd.Series:
        rows = self.db.conn.execute(
            "SELECT trade_date, total_value FROM daily_equity WHERE account_id = ? ORDER BY trade_date",
            (account_id,),
        ).fetchall()
        if not rows:
            return pd.Series(dtype="float64", name="total_value")
        return pd.Series(
            [float(r["total_value"]) for r in rows],
            index=pd.to_datetime([r["trade_date"] for r in rows]),
            name="total_value",
        )

    # ================================================================ 风控事件（11.8）
    def record_risk_event(self, event_type: str, triggered_at: date | datetime | str, reason: str,
                          codes: Iterable[str] | None = None, action: str | None = None,
                          payload: Mapping[str, Any] | None = None) -> int:
        cur = self.db.conn.execute(
            "INSERT INTO risk_events (event_type, triggered_at, reason, codes, action, payload) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (event_type, _iso(triggered_at), reason,
             None if codes is None else ",".join(codes), action,
             None if payload is None else json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        )
        self.db.conn.commit()
        return int(cur.lastrowid)

    def risk_events(self, event_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if event_type is None:
            rows = self.db.conn.execute(
                "SELECT * FROM risk_events ORDER BY triggered_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self.db.conn.execute(
                "SELECT * FROM risk_events WHERE event_type = ? ORDER BY triggered_at DESC, id DESC LIMIT ?",
                (event_type, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ================================================================ 禁买令（11.15）
    def record_trade_ban(self, account_id: int, code: str, fired_on: date | str,
                         banned_until: date | str, reason: str | None = None) -> None:
        """记一条 7.7.4 第 4 条的禁买令。

        同一天同一只票重复写入是**覆盖**而不是多一条（唯一键 `(account_id, code,
        fired_on)`）：一天跑两次不会把禁买期叠成两倍，这一点与"重复订单检查"
        是同一条纪律（8.3 第 14 条）。
        """
        self.db.conn.execute(
            "INSERT INTO trade_bans (account_id, code, fired_on, banned_until, reason) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(account_id, code, fired_on) DO UPDATE SET "
            "banned_until=excluded.banned_until, reason=excluded.reason",
            (int(account_id), str(code), _iso(fired_on), _iso(banned_until), reason),
        )
        self.db.conn.commit()

    def active_trade_bans(self, account_id: int, day: date | str) -> dict[str, str]:
        """`{代码: 禁买到哪天}`，只含 `day` 当天仍在禁买期内的。

        判据是 `banned_until >= day`（含当天），所以"20 个交易日"数到第 20 天
        为止，第 21 个交易日才能重新买入。
        """
        rows = self.db.conn.execute(
            "SELECT code, banned_until FROM trade_bans "
            "WHERE account_id = ? AND banned_until >= ? ORDER BY code",
            (int(account_id), _iso(day)),
        ).fetchall()
        return {str(r["code"]): str(r["banned_until"]) for r in rows}

    # ================================================================ 订单尝试（11.12）
    def record_order_attempt(self, attempted_at: date | datetime | str, code: str, side: str,
                             qty: int | None, rejected_by: str, value: float | None = None,
                             threshold: float | None = None, note: str | None = None) -> int:
        cur = self.db.conn.execute(
            "INSERT INTO order_attempts (attempted_at, code, side, qty, rejected_by, value, threshold, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_iso(attempted_at), code, side, None if qty is None else int(qty), rejected_by,
             None if value is None else float(value),
             None if threshold is None else float(threshold), note),
        )
        self.db.conn.commit()
        return int(cur.lastrowid)

    def order_attempts(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM order_attempts ORDER BY attempted_at DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ================================================================ 行业（11.10）
    def load_industry_snapshot(self, frame: pd.DataFrame, valid_from: date | str,
                               source: str = "parquet") -> int:
        """导入一份行业快照，并把上一段开区间在 `valid_from` 处关掉。

        区间是**半开** `[valid_from, valid_to)`：同一天发生变更时，新分类生效、
        旧分类在当天失效。用 `valid_to` 闭合而不是直接覆盖，才能回答"2014 年的
        复盘里这只票属于哪个行业"。
        """
        for col in ("code", "industry_1"):
            if col not in frame.columns:
                raise RepositoryError(f"行业快照缺少列 {col}")
        start = _iso(valid_from)
        assert start is not None
        self.db.conn.execute(
            "UPDATE industry_map SET valid_to = ? WHERE valid_to IS NULL AND valid_from < ?",
            (start, start),
        )
        rows = [
            (
                str(r["code"]),
                None if pd.isna(r.get("industry_1")) else str(r["industry_1"]),
                None if pd.isna(r.get("industry_2")) else str(r.get("industry_2")),
                start,
                source,
            )
            for _, r in frame.iterrows()
        ]
        self.db.conn.executemany(
            "INSERT INTO industry_map (code, industry_1, industry_2, valid_from, source) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(code, valid_from) DO UPDATE SET industry_1=excluded.industry_1, "
            "industry_2=excluded.industry_2, source=excluded.source",
            rows,
        )
        self.db.conn.commit()
        return len(rows)

    def industry_as_of(self, as_of: date | str) -> list[dict[str, Any]]:
        stamp = _iso(as_of)
        rows = self.db.conn.execute(
            "SELECT code, industry_1, industry_2 FROM industry_map "
            "WHERE valid_from <= ? AND (valid_to IS NULL OR valid_to > ?) ORDER BY code",
            (stamp, stamp),
        ).fetchall()
        return [dict(r) for r in rows]

    # ================================================================ 财务时点（11.13）
    def load_fundamental_pit(self, frame: pd.DataFrame, source: str = "parquet",
                             fetched_at: date | datetime | str | None = None) -> int:
        """把财务快照写进 `fundamental_pit`。主键含 `ann_date`，首发与重述并存。

        同一 (股票, 报告期) 有多次公告时，**只有最早那一版** `is_restated = 0`。
        这个标记不是给策略看的，是给 11.13 的自检看的：它能一眼数出"多少行是重述"，
        从而验证 as-of 查询确实取到了"当时能看到的那一版"，而不是最新那版。

        注意：这里**不做**"同一报告期只留一条"的收敛。库的职责是把当时能看到的所有
        版本都留全；收敛做错了还能从库重算，丢掉的版本再也找不回来。
        """
        for col in ("code", "stat_date", "ann_date"):
            if col not in frame.columns:
                raise RepositoryError(f"财务快照缺少列 {col}")

        df = frame.copy()
        for col in ("stat_date", "ann_date"):
            df[col] = pd.to_datetime(df[col], errors="coerce")
        df = df[df["ann_date"].notna() & df["stat_date"].notna()]
        df = df.sort_values(["code", "stat_date", "ann_date"], kind="stable")
        # 同一报告期的第一版不是重述，之后的每一版都是。
        df["is_restated"] = df.duplicated(subset=["code", "stat_date"], keep="first").astype(int)
        if df.empty:
            return 0

        stamp = _iso(fetched_at) or datetime.now().replace(microsecond=0).isoformat(sep=" ")
        numeric = ("total_assets", "total_liab", "equity", "revenue", "net_profit",
                   "roe_ttm", "gross_margin", "debt_ratio", "eps_ttm", "bps")
        for col in numeric:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        rows = [
            (
                str(r.code),
                r.stat_date.date().isoformat(),
                r.ann_date.date().isoformat(),
                source,
                stamp,
                *[None if getattr(r, c, None) is None or pd.isna(getattr(r, c)) else float(getattr(r, c))
                  for c in numeric],
                int(r.is_restated),
            )
            for r in df.itertuples(index=False)
        ]
        cols = ("code", "stat_date", "ann_date", "source", "fetched_at", *numeric, "is_restated")
        updates = ", ".join(f"{c}=excluded.{c}"
                            for c in ("source", "fetched_at", *numeric, "is_restated"))
        self.db.conn.executemany(
            f"INSERT INTO fundamental_pit ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT(code, stat_date, ann_date) DO UPDATE SET {updates}",
            rows,
        )
        self.db.conn.commit()
        return len(rows)

    def fundamental_pit(self, as_of: date | str,
                        codes: Sequence[str] | str | None = None) -> list[dict[str, Any]]:
        """as-of 可查：只返回 `ann_date ≤ as_of` 的行，按 (股票, 报告期, 公告日) 排序。

        返回**全部**版本而不是最新一版：这是审计副本，与 `DataPortal.fundamentals()`
        的"每期留一条"是两件事。前者用来回答"当时到底有哪些版本存在过"。
        """
        sql = "SELECT * FROM fundamental_pit WHERE ann_date <= ?"
        params: list[Any] = [_iso(as_of)]
        if codes is not None:
            wanted = [codes] if isinstance(codes, str) else list(codes)
            if not wanted:
                return []
            sql += f" AND code IN ({','.join('?' * len(wanted))})"
            params.extend(wanted)
        sql += " ORDER BY code, stat_date, ann_date"
        return [dict(r) for r in self.db.conn.execute(sql, params).fetchall()]

    # ================================================================ 股票池时点（11.9）
    def save_universe_history(self, frame: pd.DataFrame, commit: bool = True) -> int:
        """按日落库股票池。主键 `(trade_date, code)`，重算即覆盖。

        允许覆盖是有意的：这一行的输入全部是 as-of 数据，重算一次不该改变结论。
        它记录的是"那一天按规则算出来是什么"，不是"那一天我决定了什么"——
        后者在 `daily_universe` 与 `orders` 里。

        `commit=False` 给批量重建用：一天 4,944 行、十年 3,886 天，每天一次提交
        会把时间全花在 WAL 检查点上（实测 250 天 119 秒，几乎全在提交）。
        关掉提交后由调用方在每 N 天提交一次，语义不变（重算覆盖，不怕重放）。
        """
        cols = ("trade_date", "code", "is_listed", "is_st", "is_suspended",
                "sw1", "sw2", "in_universe")
        missing = [c for c in cols if c not in frame.columns]
        if missing:
            raise RepositoryError(f"股票池快照缺少列 {missing}")
        rows = [
            (
                str(r.trade_date),
                str(r.code),
                int(r.is_listed),
                int(r.is_st),
                int(r.is_suspended),
                None if _blank(r.sw1) else str(r.sw1),
                None if _blank(r.sw2) else str(r.sw2),
                int(r.in_universe),
            )
            for r in frame[list(cols)].itertuples(index=False)
        ]
        if not rows:
            return 0
        self.db.conn.executemany(
            f"INSERT INTO universe_history ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(trade_date, code) DO UPDATE SET is_listed=excluded.is_listed, "
            "is_st=excluded.is_st, is_suspended=excluded.is_suspended, "
            "sw1=excluded.sw1, sw2=excluded.sw2, in_universe=excluded.in_universe",
            rows,
        )
        if commit:
            self.db.conn.commit()
        return len(rows)

    def universe_history(self, trade_date: date | str,
                         only_in_universe: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM universe_history WHERE trade_date = ?"
        if only_in_universe:
            sql += " AND in_universe = 1"
        sql += " ORDER BY code"
        rows = self.db.conn.execute(sql, (_iso(trade_date),)).fetchall()
        return [dict(r) for r in rows]

    # ================================================================ 每日因子与决策（11.11）
    def save_daily_universe(self, frame: pd.DataFrame, commit: bool = True,
                            prune: bool = True) -> int:
        """按日落库因子、分位、综合得分与名次。主键 `(trade_date, code)`。

        **重算只覆盖因子列，绝不覆盖决策列。** 这张表同时承担两件事：因子快照
        （可以随时重算）与决策记录（买没买、因为什么没买、AI 说了什么）。若把
        `buy_signal` / `ordered` / `order_id` / `ai_*` 一并写进 UPDATE 子句，
        任何一次因子重算都会把当天的下单记录抹成 0——那时"这笔交易为什么没执行"
        就再也查不出来了。所以更新列表里只有计算得出来的那几列。

        **`prune=True` 会删掉这一天里"这一轮没算到"的孤儿行。** UPSERT 只覆盖
        同主键的行，池子一旦变小（口径修正、数据更新），上一轮写进去的那些股票
        不会被碰到，于是同一天里留着两批名次——实测 2025-12-31 出现两个 #1。
        带决策的孤儿行**不删**：那是"当时真的下过单"的证据。

        `commit=False` 给批量回填用，理由与 `save_universe_history` 相同。
        """
        cols = ("trade_date", "code", "mom_raw", "mom_pct", "liq_raw", "liq_pct",
                "vol_raw", "vol_pct", "val_raw", "val_pct", "qlt_raw", "qlt_pct",
                "score", "rank", "in_candidates", "outside_buffer", "buy_signal",
                "skip_reason", "ordered")
        missing = [c for c in cols if c not in frame.columns]
        if missing:
            raise RepositoryError(f"因子快照缺少列 {missing}")
        rows = [
            (
                str(r.trade_date),
                str(r.code),
                _num(r.mom_raw), _num(r.mom_pct),
                _num(r.liq_raw), _num(r.liq_pct),
                _num(r.vol_raw), _num(r.vol_pct),
                _num(r.val_raw), _num(r.val_pct),
                _num(r.qlt_raw), _num(r.qlt_pct),
                _num(r.score), _int(r.rank),
                int(r.in_candidates), int(r.outside_buffer),
                # 决策列只在**首次插入**时取这里的值；重算时它们留在库里不动。
                int(r.buy_signal), None if _blank(r.skip_reason) else str(r.skip_reason),
                int(r.ordered),
            )
            for r in frame[list(cols)].itertuples(index=False)
        ]
        if not rows:
            return 0
        # 只更新"算得出来"的列。`buy_signal` / `skip_reason` / `ordered` / `order_id` /
        # `ai_*` 是决策，不是计算：它们只能由下单流程写，重算因子时留在库里不动。
        updates = ", ".join(
            f"{c}=excluded.{c}"
            for c in ("mom_raw", "mom_pct", "liq_raw", "liq_pct", "vol_raw", "vol_pct",
                      "val_raw", "val_pct", "qlt_raw", "qlt_pct",
                      "score", "rank", "in_candidates", "outside_buffer")
        )
        self.db.conn.executemany(
            f"INSERT INTO daily_universe ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT(trade_date, code) DO UPDATE SET {updates}",
            rows,
        )
        if prune:
            self._prune_daily_universe(frame)
        if commit:
            self.db.conn.commit()
        return len(rows)

    def _prune_daily_universe(self, frame: pd.DataFrame) -> int:
        """删掉写过的那几天里"这一轮没算到"的孤儿行，返回删除行数。

        用临时表而不是 `NOT IN (?, ?, ...)`：一天的池子有四千只，参数个数会顶到
        SQLite 的上限（旧版 999），而临时表没有这个限制，也不用关心个数。
        """
        conn = self.db.conn
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _keep_codes (code TEXT PRIMARY KEY)")
        removed = 0
        for day, group in frame.groupby("trade_date", sort=False):
            conn.execute("DELETE FROM _keep_codes")
            conn.executemany("INSERT OR IGNORE INTO _keep_codes (code) VALUES (?)",
                             [(str(c),) for c in group["code"]])
            cursor = conn.execute(
                "DELETE FROM daily_universe WHERE trade_date = ?"
                " AND code NOT IN (SELECT code FROM _keep_codes)"
                # 带决策的行是历史证据，不删。
                " AND COALESCE(buy_signal, 0) = 0 AND COALESCE(ordered, 0) = 0"
                " AND order_id IS NULL",
                (str(day),),
            )
            removed += cursor.rowcount or 0
        return removed

    def daily_universe(self, trade_date: date | str, *, limit: int | None = None,
                       only_candidates: bool = False,
                       min_rank: int | None = None) -> list[dict[str, Any]]:
        """某一天的因子与名次，按名次升序（无名次的排最后）。

        `limit` 给"Top 40 候选名单"用，`min_rank` 给"第 41 名往后"这类诊断用。
        """
        sql = "SELECT * FROM daily_universe WHERE trade_date = ?"
        params: list[Any] = [_iso(trade_date)]
        if only_candidates:
            sql += " AND in_candidates = 1"
        if min_rank is not None:
            sql += " AND rank >= ?"
            params.append(int(min_rank))
        sql += " ORDER BY rank IS NULL, rank, code"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.db.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def daily_universe_days(self) -> tuple[int, str | None, str | None]:
        """已落库的天数与起止日。空表返回 `(0, None, None)`。"""
        row = self.db.conn.execute(
            "SELECT COUNT(DISTINCT trade_date), MIN(trade_date), MAX(trade_date) "
            "FROM daily_universe"
        ).fetchone()
        return int(row[0]), row[1], row[2]

    def set_daily_decision(self, trade_date: date | str, code: str, *,
                           buy_signal: int | None = None,
                           skip_reason: str | None | object = _UNSET,
                           ordered: int | None = None,
                           order_id: str | None | object = _UNSET,
                           only_if_unordered: bool = True) -> int:
        """把**决策列**写到某一天某一只股票上，返回受影响行数。

        决策列（`buy_signal` / `skip_reason` / `ordered` / `order_id`）与因子列
        是两件事：前者只能由下单流程写，后者可以随时重算。`save_daily_universe`
        的 UPDATE 子句刻意不含这几列，写它们的地方只有这里（见 11.11）。

        `only_if_unordered=True` 时，已经下过单的行不会被改写——重复订单检查
        在数据库层再加一道，而不是只靠内存里那份挂单表。`skip_reason` 传
        `None` 表示"显式清空"，不传表示"不动"，两者靠 `_UNSET` 区分。
        """
        sets: list[str] = []
        params: list[Any] = []
        if buy_signal is not None:
            sets.append("buy_signal = ?")
            params.append(int(buy_signal))
        if skip_reason is not _UNSET:
            sets.append("skip_reason = ?")
            params.append(None if skip_reason is None else str(skip_reason))
        if ordered is not None:
            sets.append("ordered = ?")
            params.append(int(ordered))
        if order_id is not _UNSET:
            sets.append("order_id = ?")
            params.append(None if order_id is None else str(order_id))
        if not sets:
            return 0
        sql = (f"UPDATE daily_universe SET {', '.join(sets)} "
               "WHERE trade_date = ? AND code = ?")
        params_ext: list[Any] = [*params, _iso(trade_date), str(code)]
        if only_if_unordered:
            sql += " AND COALESCE(ordered, 0) = 0"
        cursor = self.db.conn.execute(sql, params_ext)
        return int(cursor.rowcount or 0)

    def daily_decisions(self, trade_date: date | str) -> list[dict[str, Any]]:
        """某一天下过单或发出过买入信号的行，按名次排序。"""
        rows = self.db.conn.execute(
            "SELECT trade_date, code, rank, score, buy_signal, skip_reason, ordered, order_id"
            " FROM daily_universe WHERE trade_date = ?"
            " AND (COALESCE(buy_signal, 0) = 1 OR COALESCE(ordered, 0) = 1)"
            " ORDER BY rank IS NULL, rank, code",
            (_iso(trade_date),),
        ).fetchall()
        return [dict(r) for r in rows]


    # ------------------------------------------------------------ 11.14 任务记录
    def task_run(self, trade_date: date | str, task: str) -> dict[str, Any] | None:
        """某项任务在某一天的记录。没有记录返回 None（"从没跑过"）。"""
        row = self.db.conn.execute(
            "SELECT * FROM task_runs WHERE trade_date = ? AND task = ?",
            (_iso(trade_date), str(task)),
        ).fetchone()
        return None if row is None else dict(row)

    def task_runs(self, trade_date: date | str | None = None,
                  *, limit_days: int | None = None) -> list[dict[str, Any]]:
        """某一天的全部任务记录（不给日期就是最近 `limit_days` 天）。"""
        sql = "SELECT * FROM task_runs"
        params: list[Any] = []
        if trade_date is not None:
            sql += " WHERE trade_date = ?"
            params.append(_iso(trade_date))
        elif limit_days is not None:
            sql += (" WHERE trade_date IN (SELECT DISTINCT trade_date FROM task_runs"
                    " ORDER BY trade_date DESC LIMIT ?)")
            params.append(int(limit_days))
        sql += " ORDER BY trade_date DESC, started_at, task"
        return [dict(r) for r in self.db.conn.execute(sql, params).fetchall()]

    def start_task(self, trade_date: date | str, task: str, *,
                   now: date | datetime | str | None = None) -> int:
        """把任务置为 RUNNING，返回当日累计尝试次数（含这一次）。

        `attempts` 在**开始**时加一，而不是结束时：进程如果在任务中途被杀，
        这一行会永远停在 RUNNING，靠的就是这个计数能认出"它已经试过了"。

        `detail` 同时清空：否则重跑时那一格还挂着上一次的报错，而状态已经是 RUNNING，
        读的人会以为"这次也失败了"。
        """
        day = _iso(trade_date)
        stamp = _iso(now) if now is not None else _iso(datetime.now())
        self.db.conn.execute(
            "INSERT INTO task_runs (trade_date, task, status, attempts, started_at,"
            " finished_at, detail) VALUES (?, ?, 'RUNNING', 1, ?, NULL, NULL)"
            " ON CONFLICT(trade_date, task) DO UPDATE SET"
            " status = 'RUNNING', attempts = task_runs.attempts + 1,"
            " started_at = excluded.started_at, finished_at = NULL, detail = NULL",
            (day, str(task), stamp),
        )
        self.db.conn.commit()
        row = self.db.conn.execute(
            "SELECT attempts FROM task_runs WHERE trade_date = ? AND task = ?",
            (day, str(task)),
        ).fetchone()
        return int(row["attempts"])

    def finish_task(self, trade_date: date | str, task: str, status: str, *,
                    detail: str | None = None,
                    now: date | datetime | str | None = None) -> None:
        """写终局状态。只允许 RUNNING 之后调用——DONE 不需要"再完成一次"。"""
        if status not in ("DONE", "FAILED", "SKIPPED", "BLOCKED"):
            raise RepositoryError(f"未知的任务终局状态：{status}")
        stamp = _iso(now) if now is not None else _iso(datetime.now())
        cursor = self.db.conn.execute(
            "UPDATE task_runs SET status = ?, finished_at = ?, detail = ?"
            " WHERE trade_date = ? AND task = ?",
            (status, stamp, None if detail is None else str(detail),
             _iso(trade_date), str(task)),
        )
        if not cursor.rowcount:
            raise RepositoryError(
                f"{trade_date} 的 {task} 没有 RUNNING 记录，不能直接写 {status}"
            )
        self.db.conn.commit()

    def task_days(self, limit: int = 30) -> list[dict[str, Any]]:
        """按日汇总：这一天几项成功、几项失败、是否还在跑。给界面用。"""
        rows = self.db.conn.execute(
            "SELECT trade_date, COUNT(*) AS tasks,"
            " SUM(status = 'DONE') AS done_, SUM(status = 'FAILED') AS failed,"
            " SUM(status = 'BLOCKED') AS blocked, SUM(status = 'SKIPPED') AS skipped,"
            " SUM(status = 'RUNNING') AS running,"
            " MIN(started_at) AS first_at, MAX(finished_at) AS last_at"
            " FROM task_runs GROUP BY trade_date ORDER BY trade_date DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ 11.5 行情索引
    def record_market_data(self, table_name: str, trade_date: date | str, path: str,
                           source: str, rows: int, *, checksum: str | None = None,
                           verified_at: date | datetime | str | None = None) -> None:
        """登记"某张缓存表里的某一天已经核对过"。主键是 (表, 日期)，重复登记即覆盖。"""
        self.db.conn.execute(
            "INSERT INTO market_data (table_name, trade_date, path, source, rows,"
            " checksum, verified_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(table_name, trade_date) DO UPDATE SET"
            " path = excluded.path, source = excluded.source, rows = excluded.rows,"
            " checksum = excluded.checksum, verified_at = excluded.verified_at",
            (str(table_name), _iso(trade_date), str(path), str(source), int(rows),
             None if checksum is None else str(checksum),
             _iso(verified_at) if verified_at is not None
             else _iso(datetime.now())),
        )
        self.db.conn.commit()


def _blank(value: Any) -> bool:
    """标量空值判定。None / NaN 是空；空字符串不算——行业名真可以是空串时那也是数据。"""
    return value is None or bool(pd.isna(value))


def _num(value: Any) -> float | None:
    """写库前的浮点归一。NaN 一律写成 NULL：SQLite 的 REAL 列能存 NaN，但读回来
    就成了一个"不等于自己"的怪值，聚合函数也跟着失真（`SUM` 会把它跳过、
    `ORDER BY` 里它排最后）。**"没有值"必须是 NULL，不能是 NaN。**"""
    return None if _blank(value) else float(value)


def _int(value: Any) -> int | None:
    """同上，给 `rank` 用。无名次的股票（缺两个以上因子）落 NULL，不是 0——
    0 会被当成"第 0 名"，而"无法评分"和"第一名"是完全相反的两件事。"""
    return None if _blank(value) else int(value)
