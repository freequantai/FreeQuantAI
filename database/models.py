# Copyright https://aquantai.hongsu.top/

"""SQLite 表结构（第十一章 11.1～11.15）。

几条与规格逐条对应的约定，改表之前先读：

- **金额用 REAL**（浮点）而不是整数分。50,000 元的账户上，浮点误差在 1e-10 量级，
  而整数分会让"单票 8,333 ÷ 价格 ÷ 100"这类计算到处要转换。写库时统一 `round(·, 2)`。
- **日期用 TEXT ISO（YYYY-MM-DD）**。SQLite 没有日期类型，TEXT 的字典序在 ISO 格式下
  等于时间序，`WHERE trade_date BETWEEN ? AND ?` 直接可用，也省掉一次时区转换。
- **主键**：能天然唯一的一律用复合主键（`daily_universe`、`universe_history`、
  `fundamental_pit`），这样"重复写入"变成"覆盖"而不是"多出一条"。流水类
  （订单、成交、风控事件）用 TEXT/UUID 主键，顺序号留给自己生成。
- **11.13 的 `fundamental_pit` 主键含 `ann_date`**：同一 (股票, 报告期) 的首发、
  更正、重述必须并存，这是"任何历史交易决策可重放"的前提。若把 `ann_date` 从主键里
  拿掉，后一次写入会覆盖前一次，回测就会看到未来才知道的重述值。
"""

from __future__ import annotations

# v1 = 第十一章 11.1～11.13 的十三张表；v2 = 第十三章调度器的任务执行记录（11.14）；
# v3 = 7.7.4 第 4 条的禁买令（11.15）。
# 版本号只增不改：迁移脚本按版本号一步步执行，所以 `SCHEMA_V1` 的 DDL 永远不能动——
# 改了它，一个新库和一个从 v1 升上来的库就会长得不一样，而"两边结构相同"是
# 这个项目里唯一还能靠得住的前提。
SCHEMA_VERSION = 3

SCHEMA_V1 = """
-- ---------------------------------------------------------------- 11.1 账户
CREATE TABLE IF NOT EXISTS account (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    initial_cash   REAL    NOT NULL,
    cash           REAL    NOT NULL,
    frozen_cash    REAL    NOT NULL DEFAULT 0,
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL
);

-- ---------------------------------------------------------------- 11.2 持仓
CREATE TABLE IF NOT EXISTS positions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id     INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    code           TEXT    NOT NULL,
    qty            INTEGER NOT NULL,
    sellable_qty   INTEGER NOT NULL DEFAULT 0,
    avg_cost       REAL    NOT NULL,
    buy_date       TEXT    NOT NULL,
    last_price     REAL,
    market_value   REAL,
    updated_at     TEXT    NOT NULL,
    UNIQUE (account_id, code)
);
CREATE INDEX IF NOT EXISTS idx_positions_code ON positions(code);

-- ---------------------------------------------------------------- 11.3 订单
-- status 的六个取值就是 10.2 列出的那六个，一个不多一个不少。
CREATE TABLE IF NOT EXISTS orders (
    id             TEXT    PRIMARY KEY,
    account_id     INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    code           TEXT    NOT NULL,
    side           TEXT    NOT NULL CHECK (side IN ('BUY', 'SELL')),
    qty            INTEGER NOT NULL CHECK (qty > 0),
    price          REAL    NOT NULL CHECK (price > 0),
    filled_qty     INTEGER NOT NULL DEFAULT 0,
    avg_fill_price REAL,
    fee            REAL    NOT NULL DEFAULT 0,
    status         TEXT    NOT NULL CHECK (status IN
                       ('NEW', 'PENDING', 'PARTIALLY_FILLED', 'FILLED', 'CANCELLED', 'REJECTED')),
    reason         TEXT,
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_code ON orders(code);

-- ---------------------------------------------------------------- 11.4 成交
CREATE TABLE IF NOT EXISTS trades (
    id             TEXT    PRIMARY KEY,
    order_id       TEXT    NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    code           TEXT    NOT NULL,
    side           TEXT    NOT NULL CHECK (side IN ('BUY', 'SELL')),
    price          REAL    NOT NULL,
    qty            INTEGER NOT NULL CHECK (qty > 0),
    fee            REAL    NOT NULL DEFAULT 0,
    traded_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_order ON trades(order_id);

-- ---------------------------------------------------------------- 11.5 行情索引
CREATE TABLE IF NOT EXISTS market_data (
    table_name     TEXT    NOT NULL,
    trade_date     TEXT    NOT NULL,
    path           TEXT    NOT NULL,
    source         TEXT    NOT NULL,
    rows           INTEGER NOT NULL DEFAULT 0,
    checksum       TEXT,
    verified_at    TEXT,
    PRIMARY KEY (table_name, trade_date)
);

-- ---------------------------------------------------------------- 11.6 AI 分析
-- 只存离散枚举，不存任何连续打分（5.3）。as_of_date 必须落库且不可覆盖（11.6）。
CREATE TABLE IF NOT EXISTS ai_analysis (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    model_name     TEXT    NOT NULL,
    model_version  TEXT    NOT NULL,
    prompt_version TEXT    NOT NULL,
    input_ref      TEXT    NOT NULL,
    code           TEXT,
    risk_level     TEXT,
    event_type     TEXT,
    output_json    TEXT,
    as_of_date     TEXT    NOT NULL,
    analyzed_at    TEXT    NOT NULL,
    source_verified INTEGER NOT NULL DEFAULT 0,
    schema_valid   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (as_of_date, code, input_ref)
);

-- ---------------------------------------------------------------- 11.7 每日净值
CREATE TABLE IF NOT EXISTS daily_equity (
    trade_date     TEXT    NOT NULL,
    account_id     INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    cash           REAL    NOT NULL,
    market_value   REAL    NOT NULL,
    total_value    REAL    NOT NULL,
    pnl            REAL    NOT NULL,
    cumulative_return REAL NOT NULL,
    PRIMARY KEY (trade_date, account_id)
);

-- ---------------------------------------------------------------- 11.8 风控事件
-- 事件类型必须覆盖 11.8 点名的四类：卖单失效 / 回撤降档 / 波动率降档 / 行业上限拒绝。
CREATE TABLE IF NOT EXISTS risk_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type     TEXT    NOT NULL,
    triggered_at   TEXT    NOT NULL,
    reason         TEXT    NOT NULL,
    codes          TEXT,
    action         TEXT,
    payload        TEXT
);
CREATE INDEX IF NOT EXISTS idx_risk_events_time ON risk_events(triggered_at);

-- ---------------------------------------------------------------- 11.9 股票池时点
CREATE TABLE IF NOT EXISTS universe_history (
    trade_date     TEXT    NOT NULL,
    code           TEXT    NOT NULL,
    is_listed      INTEGER NOT NULL DEFAULT 1,
    is_st          INTEGER NOT NULL DEFAULT 0,
    is_suspended   INTEGER NOT NULL DEFAULT 0,
    sw1            TEXT,
    sw2            TEXT,
    in_universe    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (trade_date, code)
);
CREATE INDEX IF NOT EXISTS idx_universe_history_code ON universe_history(code);

-- ---------------------------------------------------------------- 11.10 行业分类
-- 按生效区间查询，禁止用最新分类回溯历史。同一 code 允许多段区间。
CREATE TABLE IF NOT EXISTS industry_map (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT    NOT NULL,
    industry_1     TEXT,
    industry_2     TEXT,
    valid_from     TEXT    NOT NULL,
    valid_to       TEXT,
    source         TEXT,
    UNIQUE (code, valid_from)
);
CREATE INDEX IF NOT EXISTS idx_industry_map_code ON industry_map(code, valid_from);

-- ---------------------------------------------------------------- 11.11 每日候选与决策
-- 因子分位存的是**统一方向之后**的值（7.4.1 把 MOM 与 LIQ 翻了方向），
-- 否则跨轮次比较 IC 会把符号搞反。
CREATE TABLE IF NOT EXISTS daily_universe (
    trade_date     TEXT    NOT NULL,
    code           TEXT    NOT NULL,
    mom_raw        REAL, mom_pct     REAL,
    liq_raw        REAL, liq_pct     REAL,
    vol_raw        REAL, vol_pct     REAL,
    val_raw        REAL, val_pct     REAL,
    qlt_raw        REAL, qlt_pct     REAL,
    score          REAL,
    rank           INTEGER,
    in_candidates  INTEGER NOT NULL DEFAULT 0,
    outside_buffer INTEGER NOT NULL DEFAULT 0,
    buy_signal     INTEGER NOT NULL DEFAULT 0,
    skip_reason    TEXT,
    ai_risk_level  TEXT,
    ai_event_type  TEXT,
    ai_model_version TEXT,
    ordered        INTEGER NOT NULL DEFAULT 0,
    order_id       TEXT,
    PRIMARY KEY (trade_date, code)
);
CREATE INDEX IF NOT EXISTS idx_daily_universe_rank ON daily_universe(trade_date, rank);

-- ---------------------------------------------------------------- 11.12 被拒绝的订单尝试
CREATE TABLE IF NOT EXISTS order_attempts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    attempted_at   TEXT    NOT NULL,
    code           TEXT    NOT NULL,
    side           TEXT    NOT NULL,
    qty            INTEGER,
    rejected_by    TEXT    NOT NULL,
    value          REAL,
    threshold      REAL,
    note           TEXT
);
CREATE INDEX IF NOT EXISTS idx_order_attempts_time ON order_attempts(attempted_at);

-- ---------------------------------------------------------------- 11.13 财务时点快照
-- 主键含 ann_date：首发 / 更正 / 重述必须并存（11.13 第 3 条）。
CREATE TABLE IF NOT EXISTS fundamental_pit (
    code           TEXT    NOT NULL,
    stat_date      TEXT    NOT NULL,
    ann_date       TEXT    NOT NULL,
    source         TEXT,
    fetched_at     TEXT,
    total_assets   REAL,
    total_liab     REAL,
    equity         REAL,
    revenue        REAL,
    net_profit     REAL,
    roe_ttm        REAL,
    gross_margin   REAL,
    debt_ratio     REAL,
    eps_ttm        REAL,
    bps            REAL,
    is_restated    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (code, stat_date, ann_date)
);
CREATE INDEX IF NOT EXISTS idx_fundamental_pit_ann ON fundamental_pit(code, ann_date);
"""

# ---------------------------------------------------------------- v2
# 11.14 任务执行记录（第十三章）。这张表是调度器唯一的记忆：
# "今天这一项做过了没有""失败了几次""上游挂了所以没做"全部只从这里读。
#
# status 的五个取值对应五种**可执行**的状态，不合并：
#   RUNNING  正在跑。进程被杀会留下这个状态，下次启动时按"未完成"处理并计入 attempts。
#   DONE     成功。重复运行直接跳过（幂等）。
#   FAILED   失败。attempts < 3 时允许重试；到 3 就是当日终局，下游全部 BLOCKED。
#   SKIPPED  当天不适用（非交易日 / 非调仓日 / AI 关闭）。**下游照常运行**。
#   BLOCKED  因为上游没成功而没跑。**下游继续 BLOCKED**，一条链一路传下去。
# SKIPPED 与 BLOCKED 必须分开：混成一个，"AI 关闭所以不跑影子分析"会让同一时刻的
# 订单任务也停掉——一个可选项没做，不等于它前面的数据坏了。
SCHEMA_V2 = """
-- ---------------------------------------------------------------- 11.14 任务执行记录
CREATE TABLE IF NOT EXISTS task_runs (
    trade_date  TEXT    NOT NULL,
    task        TEXT    NOT NULL,
    status      TEXT    NOT NULL CHECK (status IN
                      ('RUNNING', 'DONE', 'FAILED', 'SKIPPED', 'BLOCKED')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT,
    finished_at TEXT,
    detail      TEXT,
    PRIMARY KEY (trade_date, task)
);
CREATE INDEX IF NOT EXISTS idx_task_runs_status ON task_runs(status, trade_date);
"""

# 迁移：键是"要升到的版本号"，值是只做增量的 DDL。空脚本也要留一个 '',
# 否则版本号中间断档时 `SCHEMA_VERSION` 会悄悄跳过去，库结构少一张表却不报错。
SCHEMA_V3 = """
-- ---------------------------------------------------------------- 11.15 禁买令
-- 7.7.4 第 4 条：连续 2 个交易日跌停之后才卖出成功的标的，20 个交易日内禁止
-- 再买入。这条此前只写在规格里——`trading.limit_ban_days` 读进 Settings 之后
-- 没有任何一处使用，是一把"配了但没人读"的键（2026-11-14 的配置审计查出来的
-- 第五处）。落一张表而不是内存集合，因为一天一个进程，只记内存等于没记。
--
-- 主键是 (account_id, code, fired_on)：同一只票在不同日期各触发一次禁买令是
-- 允许的（卖掉 → 禁买 → 再买 → 又跌停卖掉），同一天重复写入则覆盖。
CREATE TABLE IF NOT EXISTS trade_bans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
    code         TEXT    NOT NULL,
    fired_on     TEXT    NOT NULL,
    banned_until TEXT    NOT NULL,
    reason       TEXT,
    UNIQUE (account_id, code, fired_on)
);
CREATE INDEX IF NOT EXISTS idx_trade_bans_window ON trade_bans(account_id, banned_until);
"""

MIGRATIONS: dict[int, str] = {2: SCHEMA_V2, 3: SCHEMA_V3}
