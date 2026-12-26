# Copyright https://aquantai.hongsu.top/

"""配置加载与校验：`config.yaml` 是唯一入口。

第三章的硬要求是"费用参数、滑点参数、策略参数、风控阈值全部通过配置文件注入，
不允许写死在业务逻辑中"。所以这里不做"缺项就用默认值"这种容错——**缺任何一项
都直接启动失败**。理由很实际：一个静默的默认值会在半年后变成"为什么实盘的滑点
和回测不一样"，而那一刻没人记得默认值是多少。

同时做跨字段校验。单看每一项都对、合在一起矛盾的配置是这类系统最常见的错误，
例如"强制换仓期 = 调仓周期"（7.6：此时卖出缓冲区变成死代码）或"单票金额上限
和权重上限对不上"（8.1 与 8.2 必须描述同一件事）。

对应章节：
    第三章  技术选型（依赖与配置管理要求）
    7.6     组合构建
    8.1/8.2 权重区间与金额上下限
    8.3/8.3.5 集中度、相关性、波动率
    8.5     回撤降档
    10.4    费用模型
    5.0     AI 默认关闭
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any, Mapping

import yaml

__all__ = [
    "SettingsError",
    "Paths",
    "ClockConfig",
    "AccountConfig",
    "CostConfig",
    "StrategyConfig",
    "RiskConfig",
    "TradingRules",
    "UniverseConfig",
    "BenchmarkConfig",
    "AIConfig",
    "Settings",
    "load_settings",
    "DEFAULT_CONFIG_PATH",
]

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


class SettingsError(ValueError):
    """配置缺失或自相矛盾。消息里必须带字段路径，否则改的人得自己找。"""


# ---------------------------------------------------------------- 取值小工具
def _get(section: Mapping[str, Any], name: str, key: str) -> Any:
    if key not in section:
        raise SettingsError(f"{name}.{key} 未配置")
    value = section[key]
    if value is None:
        raise SettingsError(f"{name}.{key} 不能为空")
    return value


def _num(section: Mapping[str, Any], name: str, key: str) -> float:
    value = _get(section, name, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{name}.{key} 必须是数字，收到 {value!r}")
    return float(value)


def _int(section: Mapping[str, Any], name: str, key: str) -> int:
    value = _num(section, name, key)
    if value != int(value):
        raise SettingsError(f"{name}.{key} 必须是整数，收到 {value!r}")
    return int(value)


def _bool(section: Mapping[str, Any], name: str, key: str) -> bool:
    value = _get(section, name, key)
    if not isinstance(value, bool):
        raise SettingsError(f"{name}.{key} 必须是 true/false，收到 {value!r}")
    return value


def _str(section: Mapping[str, Any], name: str, key: str) -> str:
    value = _get(section, name, key)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{name}.{key} 必须是非空字符串，收到 {value!r}")
    return value.strip()


def _limit_sides(value: Any) -> str:
    """`trading.limit_orders_sides`：只认 both / buy / sell（10.3b）。

    不认识的写法**当场抛**。静默退回 both 的代价很具体：10.3b 是"只让卖侧走限价"，
    退回 both 就变成 10.3a 的重跑，而两次实验的年化都会是 9.00% 左右——看起来
    "复现了"，实际上什么也没验。
    """
    text = str(value).strip().lower()
    aliases = {"both": "both", "all": "both", "buy": "buy", "sell": "sell"}
    if text not in aliases:
        raise SettingsError(
            f"trading.limit_orders_sides 只能是 both / buy / sell，收到 {value!r}")
    return aliases[text]


def _corporate_action(value: Any) -> str:
    """`trading.corporate_action`：只认 sell / dividend（9.3a）。

    `sell` 是现行口径（除权前一日强制卖出）；`dividend` 是 2026-11-15 预登记的
    一次性实验（小事件按纯现金分红处理，大事件照旧卖）。写错**当场抛**——静默
    退回 `sell` 会让那一次实验变成"第二次重跑基线"，而且十六年跑完才发现，
    三小时白等（20.7.1 第 4、9 条同一个教训）。
    """
    text = str(value).strip().lower()
    aliases = {"sell": "sell", "dividend": "dividend", "div": "dividend"}
    if text not in aliases:
        raise SettingsError(
            f"trading.corporate_action 只能是 sell / dividend，收到 {value!r}")
    return aliases[text]


def _list(section: Mapping[str, Any], name: str, key: str) -> list:
    value = _get(section, name, key)
    if not isinstance(value, list) or not value:
        raise SettingsError(f"{name}.{key} 必须是非空列表，收到 {value!r}")
    return value


def _map(section: Mapping[str, Any], name: str, key: str) -> dict:
    value = _get(section, name, key)
    if not isinstance(value, dict) or not value:
        raise SettingsError(f"{name}.{key} 必须是非空映射，收到 {value!r}")
    return value


def _section(raw: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    if name not in raw:
        raise SettingsError(f"{name} 整节省略")
    value = raw[name]
    if not isinstance(value, dict):
        raise SettingsError(f"{name} 必须是映射，收到 {type(value).__name__}")
    return value


# ---------------------------------------------------------------- 各节
@dataclass(frozen=True)
class Paths:
    root: Path
    data_store: Path
    logs: Path
    reports: Path
    database: Path
    raw_cache: Path | None

    def ensure_dirs(self) -> None:
        for path in (self.data_store, self.logs, self.reports, self.database.parent):
            path.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class ClockConfig:
    timezone: str
    close_time: time
    open_time: time


@dataclass(frozen=True)
class AccountConfig:
    initial_cash: float
    cash_reserve_ratio: float


@dataclass(frozen=True)
class CostConfig:
    """10.4 的费用模型。所有费率都是"单边"口径，除了印花税只在卖出收。"""

    commission_rate: float
    commission_min: float
    stamp_tax_rate: float
    transfer_fee_rate: float
    slippage_rate: float
    round_trip_budget: float

    def buy_fee(self, amount: float) -> float:
        """买入费用：佣金（含最低收费）+ 过户费。滑点不在这里，它体现在成交价上。"""
        return max(self.commission_min, amount * self.commission_rate) + amount * self.transfer_fee_rate

    def sell_fee(self, amount: float) -> float:
        """卖出费用：佣金 + 印花税 + 过户费。"""
        return (
            max(self.commission_min, amount * self.commission_rate)
            + amount * self.stamp_tax_rate
            + amount * self.transfer_fee_rate
        )

    def round_trip(self, amount: float) -> dict[str, float]:
        """一笔来回的全部成本与占比，口径对齐 10.4 的表格。

        `buy_fee` / `sell_fee` 只含显性费用——滑点不进费率表，它体现在成交价上。
        但 10.4 的"合计 27.67 元 / 0.332%"把滑点（13.33 元，占总成本 48%）算进了合计，
        而"0.30% 预算比实算低 0.04pp"这个结论正是拿 0.332% 当分母比出来的。
        所以 `total` / `ratio` 取**全口径**（显性 + 滑点），显性部分单列成 `fees`：
        两个数都在这里，引用时不会各引各的。

        amount 按"买入额 = 卖出额 = amount"算，忽略持仓期间的盈亏——换标的的
        盈亏不改变这个比率，这也是 10.4 能把它写成一张固定表的原因。
        """
        buy = self.buy_fee(amount)
        sell = self.sell_fee(amount)
        fees = buy + sell
        slippage = 2.0 * amount * self.slippage_rate
        total = fees + slippage
        return {
            "buy_fee": buy,
            "sell_fee": sell,
            "fees": fees,
            "slippage": slippage,
            "total": total,
            "ratio": total / amount if amount > 0 else 0.0,
        }


@dataclass(frozen=True)
class StrategyConfig:
    factor_weights: dict[str, float]
    factor_sign: dict[str, int]
    mom_window: int
    mom_skip: int
    vol_window: int
    liq_window: int
    winsor: tuple[float, float]
    neutral_rank: float
    max_missing_factors: int
    n_hold: int
    buy_rank: int
    sell_rank: int
    sub_rank: int
    rebalance_days: int
    time_stop_days: int
    timing_enabled: bool
    timing_ma: int
    timing_extreme_drop: float
    timing_tiers: tuple[float, ...]
    # 7.6.1a：非调仓日因强制离场掉出的位置，下一个交易日允许补一个。默认关，
    # 所以不写这一项的旧配置行为完全不变；开它是 2026-11-14 登记的一次性实验，
    # 判据见规格 7.6.1a（必须在 8.2.1 有结论之后单独跑）。
    refill_after_exit: bool = False


@dataclass(frozen=True)
class RiskConfig:
    weight_min: float
    weight_max: float
    amount_min: float
    amount_max: float
    max_holdings: int
    max_per_industry_1: int
    max_per_industry_2: int
    max_chinext_per_industry_1: int
    corr_window: int
    corr_max: float
    vol_window: int
    vol_warn: float
    vol_force_cut: float
    vol_recover: float
    event_drop_main: float
    event_drop_chinext: float
    drawdown_enabled: bool
    drawdown_tiers: tuple[float, ...]
    drawdown_name_caps: tuple[int, ...]
    data_anomaly_drop: float
    allow_leverage: bool
    allow_drawdown_relax: bool
    # 8.2.1：手数取整规则。`floor` = 第 2 步原文（向下取整），`nearest` = 在
    # 权重区间内取最接近目标金额的一档。默认 `floor`，所以不写这一项的旧配置
    # 行为完全不变；`nearest` 是 2026-11-14 登记的一次性实验，判据见 8.2.1。
    size_rule: str = "floor"


@dataclass(frozen=True)
class BenchmarkConfig:
    """16.4 / 门 3 的基准。code 参与判定，alt_code 只并排印出（缺 2011 年）。"""

    code: str
    alt_code: str
    names: dict[str, str]


@dataclass(frozen=True)
class TradingRules:
    board_lot: int
    price_tick: float
    t_plus: int
    main_limit: float
    chinext_limit: float
    star_limit: float
    bse_limit: float
    st_limit: float
    limit_tolerance: float
    limit_ban_days: int
    # 10.3a：把"开盘价 ± 滑点"换成可成交限价单。默认关，所以不写这一项的旧配置
    # 行为完全不变。开它是 2026-11-15 预登记的一次性实验，判据见规格 10.3a
    # （必须排在 8.2.1 与 7.6.1a 之后）。开的时候 `cost.slippage_rate` 要同时设 0，
    # 否则省下的 8bp 与配置里的 8bp 互相抵消，读数恒等于零。
    limit_orders: bool = False
    # 10.3b：限价只用在**哪几侧**——`both`（缺省，与 10.3a 逐字节相同）、`buy`、
    # `sell`。留成字符串而不是两个布尔，是为了让配置里只出现一处改动（一个键），
    # 而不是"开一个、关一个"两处；误写的值直接报错，不静默退回 both（那会把一次
    # 实验悄悄变成另一次实验的复制品）。
    limit_orders_sides: str = "both"
    # 9.3a：跨除权日的处理方式。`sell` = 现行（前一交易日收盘强制卖出）；`dividend` =
    # 小事件（除权参考价 ÷ 前收 ≥ 0.95）按纯现金分红计入、股数不变，大事件照旧卖。
    # 缺省 `sell`，所以不写这一项的旧配置逐字节不变。
    corporate_action: str = "sell"


@dataclass(frozen=True)
class UniverseConfig:
    boards: tuple[str, ...]
    min_listed_days: int
    min_amount_20d: float
    price_min: float
    price_max: float
    max_limitdown_60d: int
    debt_ratio_max: float


@dataclass(frozen=True)
class AIConfig:
    enabled: bool
    provider: str
    shadow_days: int


@dataclass(frozen=True)
class Settings:
    version: int
    source: Path
    paths: Paths
    clock: ClockConfig
    account: AccountConfig
    cost: CostConfig
    strategy: StrategyConfig
    risk: RiskConfig
    trading: TradingRules
    universe: UniverseConfig
    benchmark: BenchmarkConfig
    ai: AIConfig
    ui: dict[str, Any] = field(default_factory=dict)
    logging: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def execution_caliber(self) -> dict[str, Any]:
        """这套配置**实际要跑**的执行口径。

        这四项直接落在撮合与除权的代码路径上，而它们各自都有缺省值：不写就退回基线。
        所以"这份配置跑的是哪一套"必须能被一句话问出来、也必须出现在每一次写账的
        抬头里——一条账本里混进两套口径，事后从净值上看不出来。
        """
        return {
            "slippage_rate": float(self.cost.slippage_rate),
            "limit_orders": bool(self.trading.limit_orders),
            "limit_orders_sides": str(self.trading.limit_orders_sides),
            "corporate_action": str(self.trading.corporate_action),
        }

    def caliber_line(self) -> str:
        """一行可读口径：`滑点 0 / 限价单 开（both）/ 除权 dividend`。"""
        cal = self.execution_caliber()
        return (f"滑点 {cal['slippage_rate']:g} / "
                f"限价单 {'开' if cal['limit_orders'] else '关'}（{cal['limit_orders_sides']}）/ "
                f"除权 {cal['corporate_action']}")


# ---------------------------------------------------------------- 加载
def load_settings(path: str | Path | None = None) -> Settings:
    """读 YAML、逐节解析、跨字段校验。任何一处不对都抛 `SettingsError`。"""
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    config_path = config_path.resolve()
    if not config_path.exists():
        raise SettingsError(f"配置文件不存在：{config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # 缩进错位是 YAML 最常见的坑，必须原样报出来
        raise SettingsError(f"{config_path.name} 解析失败：{exc}") from exc
    if not isinstance(raw, dict):
        raise SettingsError(f"{config_path.name} 顶层必须是映射")

    root = config_path.parent

    def resolve(value: str) -> Path:
        candidate = Path(value)
        return candidate if candidate.is_absolute() else (root / candidate).resolve()

    p = _section(raw, "paths")
    raw_cache = p.get("raw_cache")
    paths = Paths(
        root=root,
        data_store=resolve(_str(p, "paths", "data_store")),
        logs=resolve(_str(p, "paths", "logs")),
        reports=resolve(_str(p, "paths", "reports")),
        database=resolve(_str(p, "paths", "database")),
        raw_cache=resolve(raw_cache) if isinstance(raw_cache, str) and raw_cache.strip() else None,
    )

    c = _section(raw, "clock")
    clock = ClockConfig(
        timezone=_str(c, "clock", "timezone"),
        close_time=_parse_time(_str(c, "clock", "close_time"), "clock.close_time"),
        open_time=_parse_time(_str(c, "clock", "open_time"), "clock.open_time"),
    )
    if clock.open_time >= clock.close_time:
        raise SettingsError("clock.open_time 必须早于 clock.close_time")

    a = _section(raw, "account")
    account = AccountConfig(
        initial_cash=_num(a, "account", "initial_cash"),
        cash_reserve_ratio=_num(a, "account", "cash_reserve_ratio"),
    )

    cs = _section(raw, "cost")
    cost = CostConfig(
        commission_rate=_num(cs, "cost", "commission_rate"),
        commission_min=_num(cs, "cost", "commission_min"),
        stamp_tax_rate=_num(cs, "cost", "stamp_tax_rate"),
        transfer_fee_rate=_num(cs, "cost", "transfer_fee_rate"),
        slippage_rate=_num(cs, "cost", "slippage_rate"),
        round_trip_budget=_num(cs, "cost", "round_trip_budget"),
    )

    s = _section(raw, "strategy")
    winsor = _list(s, "strategy", "winsor")
    if len(winsor) != 2 or not (0.0 <= float(winsor[0]) < float(winsor[1]) <= 1.0):
        raise SettingsError(f"strategy.winsor 必须是 (低, 高) 且 0 ≤ 低 < 高 ≤ 1，收到 {winsor!r}")
    strategy = StrategyConfig(
        factor_weights={k: float(v) for k, v in _map(s, "strategy", "factor_weights").items()},
        factor_sign={k: int(v) for k, v in _map(s, "strategy", "factor_sign").items()},
        mom_window=_int(s, "strategy", "mom_window"),
        mom_skip=_int(s, "strategy", "mom_skip"),
        vol_window=_int(s, "strategy", "vol_window"),
        liq_window=_int(s, "strategy", "liq_window"),
        winsor=(float(winsor[0]), float(winsor[1])),
        neutral_rank=_num(s, "strategy", "neutral_rank"),
        max_missing_factors=_int(s, "strategy", "max_missing_factors"),
        n_hold=_int(s, "strategy", "n_hold"),
        buy_rank=_int(s, "strategy", "buy_rank"),
        sell_rank=_int(s, "strategy", "sell_rank"),
        sub_rank=_int(s, "strategy", "sub_rank"),
        rebalance_days=_int(s, "strategy", "rebalance_days"),
        time_stop_days=_int(s, "strategy", "time_stop_days"),
        timing_enabled=_bool(s, "strategy", "timing_enabled"),
        timing_ma=_int(s, "strategy", "timing_ma"),
        timing_extreme_drop=_num(s, "strategy", "timing_extreme_drop"),
        timing_tiers=tuple(float(x) for x in _list(s, "strategy", "timing_tiers")),
        # 可选开关，缺省 false。写成字符串比较是为了容忍 yaml 里手写的 "false"。
        refill_after_exit=(str(s.get("refill_after_exit", "false")).strip().lower()
                           in {"true", "1", "yes"}),
    )

    r = _section(raw, "risk")
    risk = RiskConfig(
        weight_min=_num(r, "risk", "weight_min"),
        weight_max=_num(r, "risk", "weight_max"),
        amount_min=_num(r, "risk", "amount_min"),
        amount_max=_num(r, "risk", "amount_max"),
        max_holdings=_int(r, "risk", "max_holdings"),
        max_per_industry_1=_int(r, "risk", "max_per_industry_1"),
        max_per_industry_2=_int(r, "risk", "max_per_industry_2"),
        max_chinext_per_industry_1=_int(r, "risk", "max_chinext_per_industry_1"),
        corr_window=_int(r, "risk", "corr_window"),
        corr_max=_num(r, "risk", "corr_max"),
        vol_window=_int(r, "risk", "vol_window"),
        vol_warn=_num(r, "risk", "vol_warn"),
        vol_force_cut=_num(r, "risk", "vol_force_cut"),
        vol_recover=_num(r, "risk", "vol_recover"),
        event_drop_main=_num(r, "risk", "event_drop_main"),
        event_drop_chinext=_num(r, "risk", "event_drop_chinext"),
        drawdown_enabled=_bool(r, "risk", "drawdown_enabled"),
        drawdown_tiers=tuple(float(x) for x in _list(r, "risk", "drawdown_tiers")),
        drawdown_name_caps=tuple(int(x) for x in _list(r, "risk", "drawdown_name_caps")),
        data_anomaly_drop=_num(r, "risk", "data_anomaly_drop"),
        allow_leverage=_bool(r, "risk", "allow_leverage"),
        allow_drawdown_relax=_bool(r, "risk", "allow_drawdown_relax"),
        # 可选键：缺省为 `floor`（8.2 第 2 步原文），所以旧配置不需要改。
        size_rule=str(r.get("size_rule", "floor")).strip(),
    )

    t = _section(raw, "trading")
    trading = TradingRules(
        board_lot=_int(t, "trading", "board_lot"),
        price_tick=_num(t, "trading", "price_tick"),
        t_plus=_int(t, "trading", "t_plus"),
        main_limit=_num(t, "trading", "main_limit"),
        chinext_limit=_num(t, "trading", "chinext_limit"),
        star_limit=_num(t, "trading", "star_limit"),
        bse_limit=_num(t, "trading", "bse_limit"),
        st_limit=_num(t, "trading", "st_limit"),
        limit_tolerance=_num(t, "trading", "limit_tolerance"),
        limit_ban_days=_int(t, "trading", "limit_ban_days"),
        # 可选键，缺省 false（10.3a）。字符串比较是为了容忍手写的 "false"。
        limit_orders=(str(t.get("limit_orders", "false")).strip().lower()
                      in {"true", "1", "yes"}),
        # 可选键，缺省 both（10.3b）。只在 limit_orders 打开时有意义；写错直接抛，
        # 不猜——一个拼错的 "seil" 静默当成 both，会让 10.3b 变成 10.3a 的重跑。
        limit_orders_sides=_limit_sides(t.get("limit_orders_sides", "both")),
        # 可选键，缺省 sell（9.3a）。同样不猜：拼错就抛，而不是悄悄跑成基线。
        corporate_action=_corporate_action(t.get("corporate_action", "sell")),
    )

    u = _section(raw, "universe")
    universe = UniverseConfig(
        boards=tuple(_list(u, "universe", "boards")),
        min_listed_days=_int(u, "universe", "min_listed_days"),
        min_amount_20d=_num(u, "universe", "min_amount_20d"),
        price_min=_num(u, "universe", "price_min"),
        price_max=_num(u, "universe", "price_max"),
        max_limitdown_60d=_int(u, "universe", "max_limitdown_60d"),
        debt_ratio_max=_num(u, "universe", "debt_ratio_max"),
    )

    b = _section(raw, "benchmark")
    bm_names = _map(b, "benchmark", "names")
    benchmark = BenchmarkConfig(
        code=_str(b, "benchmark", "code"),
        alt_code=_str(b, "benchmark", "alt_code"),
        names={str(k): str(v) for k, v in bm_names.items()},
    )

    ai_raw = _section(raw, "ai")
    ai = AIConfig(
        enabled=_bool(ai_raw, "ai", "enabled"),
        provider=_str(ai_raw, "ai", "provider"),
        shadow_days=_int(ai_raw, "ai", "shadow_days"),
    )

    settings = Settings(
        version=_int(raw, "<root>", "version"),
        source=config_path,
        paths=paths,
        clock=clock,
        account=account,
        cost=cost,
        strategy=strategy,
        risk=risk,
        trading=trading,
        universe=universe,
        benchmark=benchmark,
        ai=ai,
        ui=dict(raw.get("ui") or {}),
        logging=dict(raw.get("logging") or {}),
        raw=dict(raw),
    )
    _validate(settings)
    return settings


def _parse_time(value: str, field_path: str) -> time:
    try:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError) as exc:
        raise SettingsError(f"{field_path} 必须是 HH:MM，收到 {value!r}") from exc


# ---------------------------------------------------------------- 跨字段校验
def _validate(s: Settings) -> None:
    st, rk, tr = s.strategy, s.risk, s.trading

    # 7.4：每个进合成的因子都必须有方向，否则合成时会悄悄按 +1 处理。
    missing = sorted(set(st.factor_weights) - set(st.factor_sign))
    if missing:
        raise SettingsError(f"factor_sign 缺少 {missing} 的方向（7.4.1）")
    extra = sorted(set(st.factor_sign) - set(st.factor_weights))
    if extra:
        raise SettingsError(f"factor_sign 里有不进合成的因子 {extra}，方向无处可用")
    if any(v not in (-1, 1) for v in st.factor_sign.values()):
        raise SettingsError("factor_sign 的取值只能是 +1 或 -1")
    if sum(st.factor_weights.values()) <= 0:
        raise SettingsError("factor_weights 之和必须为正")

    # 7.6：强制换仓期必须大于调仓周期，相等时卖出缓冲区变成死代码。
    if st.time_stop_days <= st.rebalance_days:
        raise SettingsError(
            f"time_stop_days({st.time_stop_days}) 必须大于 rebalance_days({st.rebalance_days})，"
            "否则卖出缓冲区失效（7.6）"
        )
    if st.buy_rank <= st.n_hold:
        raise SettingsError(f"buy_rank({st.buy_rank}) 必须大于 n_hold({st.n_hold})")
    if not (st.buy_rank < st.sell_rank):
        raise SettingsError(f"buy_rank({st.buy_rank}) 必须小于 sell_rank({st.sell_rank})")
    if not (st.sub_rank < st.sell_rank):
        raise SettingsError(f"sub_rank({st.sub_rank}) 必须落在 sell_rank({st.sell_rank}) 之内")
    if st.max_missing_factors < 0 or st.max_missing_factors >= len(st.factor_weights):
        raise SettingsError("max_missing_factors 必须小于因子个数，否则等于不剔除")
    if not 0.0 < st.neutral_rank < 1.0:
        raise SettingsError("neutral_rank 必须落在 (0, 1)")

    # 7.8：档位必须是逐级下降的正数。
    tiers = st.timing_tiers
    if any(not 0.0 < x <= 1.0 for x in tiers):
        raise SettingsError(f"timing_tiers 必须是 (0, 1] 内的正数，收到 {tiers}")
    if list(tiers) != sorted(tiers, reverse=True):
        raise SettingsError(f"timing_tiers 必须从高到低，收到 {tiers}")

    # 8.1 / 8.2：权重区间与金额上下限必须描述同一件事。
    if not 0.0 < rk.weight_min < rk.weight_max:
        raise SettingsError(f"weight_min({rk.weight_min}) 必须小于 weight_max({rk.weight_max}) 且都为正")
    if not 0.0 < rk.amount_min < rk.amount_max:
        raise SettingsError(f"amount_min({rk.amount_min}) 必须小于 amount_max({rk.amount_max})")
    cash = s.account.initial_cash
    for name, amount, weight in (
        ("amount_min", rk.amount_min, rk.weight_min),
        ("amount_max", rk.amount_max, rk.weight_max),
    ):
        if abs(amount / cash - weight) > 0.005:
            raise SettingsError(
                f"{name}({amount:,.0f}) / initial_cash({cash:,.0f}) = {amount / cash:.3%}，"
                f"与 weight{'min' if name.endswith('min') else 'max'}({weight:.3%}) 不一致（8.1/8.2）"
            )
    if rk.max_holdings != st.n_hold:
        raise SettingsError(f"max_holdings({rk.max_holdings}) 必须等于 n_hold({st.n_hold})")
    # 8.2.1：只认两个取值，写错就启动失败，不允许落到"未定义行为"。
    if rk.size_rule not in ("floor", "nearest"):
        raise SettingsError(
            f"size_rule({rk.size_rule!r}) 只能是 'floor'（8.2 第 2 步原文）或 'nearest'（8.2.1）")

    # 8.3 / 8.3.5：波动率阈值必须按固定倍数关系排列。
    if not rk.vol_recover < rk.vol_warn < rk.vol_force_cut:
        raise SettingsError(
            f"vol_recover({rk.vol_recover}) < vol_warn({rk.vol_warn}) < "
            f"vol_force_cut({rk.vol_force_cut}) 必须成立（8.3.5）"
        )
    if not 0.0 < rk.corr_max <= 1.0:
        raise SettingsError("corr_max 必须落在 (0, 1]")

    # 8.5：五档必须严格递增，且档位数与持仓上限一一对应。
    dd = rk.drawdown_tiers
    if list(dd) != sorted(dd) or len(set(dd)) != len(dd):
        raise SettingsError(f"drawdown_tiers 必须严格递增，收到 {dd}")
    if any(not 0.0 < x < 1.0 for x in dd):
        raise SettingsError("drawdown_tiers 必须是 (0, 1) 内的小数，例如 0.15")
    if len(rk.drawdown_name_caps) != len(dd):
        raise SettingsError("drawdown_name_caps 必须与 drawdown_tiers 等长（8.5 五档）")
    if list(rk.drawdown_name_caps) != sorted(rk.drawdown_name_caps, reverse=True):
        raise SettingsError("drawdown_name_caps 必须随档位加深而不增（越深持有越少）")

    # 20.4：这两条是明令禁止的做法，配置里一旦打开就不许启动。
    if rk.allow_leverage:
        raise SettingsError("allow_leverage 不允许打开（19.5 两融门槛 50 万不可达，20.4）")
    if rk.allow_drawdown_relax:
        raise SettingsError("allow_drawdown_relax 不允许打开（20.4：回撤后放宽门槛把没赚钱换成亏钱）")

    # 第九章：涨跌停幅度必须与板块一致，容差必须小于最小幅度。
    for name, limit in (
        ("main_limit", tr.main_limit),
        ("chinext_limit", tr.chinext_limit),
        ("star_limit", tr.star_limit),
        ("bse_limit", tr.bse_limit),
        ("st_limit", tr.st_limit),
    ):
        if not 0.0 < limit < 1.0:
            raise SettingsError(f"trading.{name} 必须是 (0, 1) 内的小数，收到 {limit}")
    if tr.limit_tolerance >= tr.st_limit:
        raise SettingsError("limit_tolerance 必须小于最小的涨跌停幅度（ST 5%）")
    if tr.board_lot <= 0 or tr.board_lot % 10 != 0:
        raise SettingsError("board_lot 必须是 10 的正整数倍（100 股整手，第九章）")
    if tr.t_plus < 1:
        raise SettingsError("t_plus 至少为 1（A 股 T+1）")

    # 7.2
    if s.universe.price_min >= s.universe.price_max:
        raise SettingsError("universe.price_min 必须小于 price_max")
    if not s.universe.boards:
        raise SettingsError("universe.boards 不能为空")

    # 16.4 / 门 3：基准代码必须是六位数字，且判定基准要在 names 里有中文名——
    # 报告里印一串"000905"没人看得懂，而看懂基准是看懂超额的第一步。
    for name, code in (("code", s.benchmark.code), ("alt_code", s.benchmark.alt_code)):
        if not (len(code) == 6 and code.isdigit()):
            raise SettingsError(f"benchmark.{name} 必须是六位数字代码，收到 {code!r}")
    if s.benchmark.code not in s.benchmark.names:
        raise SettingsError(f"benchmark.names 缺少判定基准 {s.benchmark.code} 的中文名")

    # 5.0：AI 要打开就必须有 Key，否则它会在半夜静默失败。
    if s.ai.enabled and not _has_api_key(s.ai.provider):
        raise SettingsError(
            f"ai.enabled=true 但没有找到 {s.ai.provider.upper()} 的 API Key；"
            "Key 只从环境变量读（第十五章）。确认不需要 AI 就把它设回 false。"
        )


def _has_api_key(provider: str) -> bool:
    import os

    env_name = {"qwen": "DASHSCOPE_API_KEY", "glm": "ZHIPU_API_KEY"}.get(provider.lower())
    return bool(env_name and os.environ.get(env_name, "").strip())
