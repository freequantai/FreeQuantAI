# Copyright https://aquantai.hongsu.top/

"""第九章 A 股交易规则：涨跌停、整手、T+1、停牌、成交可能性、除权。

这一层全是**纯函数**，不碰数据库、不碰 DataPortal。理由与 `strategy/factors.py` 相同：
交易规则是"给定价格与持仓，答案唯一"的东西，掺进 IO 之后就只能靠回测间接验证。
它们同时也是回测与实盘共用的那一份实现——2.2 要求两条路径不是"两套逻辑对齐"，
而是"同一段代码"，所以这里不许出现 `if backtest:`。

## 口径上最容易错的三处

1. **涨跌停用原始价，不用后复权价。** `close` 是后复权（2010 年 000001 的 `close`
   是 919.63，`close_raw` 是 23.71），拿后复权价算 10% 会得到"每天都涨停"。
   本模块所有价格参数都叫 `prev_close_raw` / `close_raw`，名字里带 `raw` 是为了让
   传错的人当场看出来（6.1.1 第 5 条）。
2. **板块不同，涨跌幅不同。** 用 10% 给创业板算涨停，会把 10%～20% 的涨幅误判成
   "涨停买不到"，直接丢掉一批信号（9.1）。比例从 `settings.trading` 取，不写死。
3. **容差是"最多一个最小变动单位"。** 交易所的限价按 0.01 元取整（10.03 元的跌停价
   是 9.03，对应 -9.97%），所以判定必须留一条缝；但缝不能开大——开大了会把
   "差一分钱没封住"的票当成封死，凭空制造卖不出去的仓位。这里取
   `min(limit_tolerance × 前收, price_tick)`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping

import pandas as pd

__all__ = [
    "BOARD_MAIN", "BOARD_CHINEXT", "BOARD_STAR", "BOARD_BSE",
    "board_of", "limit_ratio", "limit_ratios", "round_tick", "limit_prices",
    "at_limit_up", "at_limit_down", "stops_at_limit", "lots_for", "notional",
    "FillDecision", "decide_fill", "exrights_ratio", "sellable_qty",
    "DataCaliberError",
]


class DataCaliberError(ValueError):
    """传进来的开盘价与 `prev_close_raw` 不是同一口径。

    2026 段行情把后复权价写进了 `open`，于是"开盘价 ÷ 昨收"算出 2.2 倍，每一只带
    分红的票都被判成"开盘涨停"——228 张买单、86% 的买单，一声不响。这种事不能靠
    "不成交"来表达：不成交是一个合法结果，口径错误不是。所以判据取一个真实行情
    不可能越过的界（涨停价的 3 倍），越过就抛。
    """

BOARD_MAIN = "主板"
BOARD_CHINEXT = "创业板"
BOARD_STAR = "科创板"
BOARD_BSE = "北交所"

# 2020-08-24：创业板注册制首批上市，涨跌幅由 10% 变 20%，ST 一并适用 20%。
# 这一天之前的 300/301 是 10%（ST 5%），之后是 20%（没有 5% 这一档）。
# 数据从 2010 年开始，整段都落在这条分界的某一侧，不分时代就会错一头（9.1）。
CHINEXT_REFORM = pd.Timestamp("2020-08-24")


# ====================================================================== 板块
def board_of(code: str) -> str:
    """按代码前缀判板块。与 `universe` 底表的 `board` 列同口径（数据源标的也是这个）。

    前缀表是**兜底**：底表拿不到时才用它。两者不一致时以底表为准——
    底表是数据源给的，前缀是我们的推断，推断在 2015 年那批借壳改名上会出错。
    """
    c = str(code).strip()
    if c.startswith(("300", "301")):
        return BOARD_CHINEXT
    if c.startswith(("688", "689")):
        return BOARD_STAR
    if c.startswith(("8", "4", "920")):
        return BOARD_BSE
    return BOARD_MAIN


def limit_ratio(code: str, trading, *, is_st: bool = False,
                board: str | None = None) -> float:
    """该标的的涨跌幅比例（9.1 的表）。ST 的主板是 5%，创业板 ST 仍是 20%。"""
    name = board or board_of(code)
    if name == BOARD_STAR:
        return float(trading.star_limit)
    if name == BOARD_BSE:
        return float(trading.bse_limit)
    if name == BOARD_CHINEXT:
        return float(trading.chinext_limit)
    return float(trading.st_limit) if is_st else float(trading.main_limit)


def limit_ratios(code: str, trading, *, board: str | None = None,
                 when=None) -> tuple[float, ...]:
    """该标的在 `when` 这一天**可能**的涨跌停比例（9.1）。前缀定不了 ST，所以主板给两档。

    `is_st` 参数一直存在，但**没有任何调用方知道该传什么**：源端没有历史 ST 标记，
    用今天的名字回填十年前是未来函数（7.2）。所以那条分支一直是死路——主板 ST 的
    5% 带在撮合层等于不存在：`000638` 的 −5% 跌停开盘被判定"能卖"，+5% 涨停开盘
    被判定"能买"。

    交易所的限价是 `round(前收 × (1 ± r), 2)`，所以**价格自己会说它在哪个带上**。
    候选只负责把范围收窄到"这个板块在这个时代允许的那几档"，认定交给 `stops_at_limit`。

    时代是真实存在的分界，不能省：**2020-08-24 创业板注册制**之后涨跌幅由 10% 变 20%，
    且 ST 也一并适用 20%（5% 那条带从此不存在）；科创板自开设就是 20%，ST 同样 20%。
    不分时代的话两个方向都会错：改革前 300 的 −10% 跌停一天都认不出（2010–2020 实测
    15,501 行），改革后又把 300 的普通 −5% 交易日误认成跌停（实测 6,432 行）。

    `when` 为空按**现行制度**给（实盘/不带日期的调用），回测必须传日期。
    """
    name = board or board_of(code)
    if name == BOARD_STAR:
        return (float(trading.star_limit),)
    if name == BOARD_BSE:
        return (float(trading.bse_limit),)
    if name == BOARD_CHINEXT:
        if when is None or pd.Timestamp(when) >= CHINEXT_REFORM:
            return (float(trading.chinext_limit),)
        return (float(trading.main_limit), float(trading.st_limit))
    main_ratio, st_ratio = float(trading.main_limit), float(trading.st_limit)
    return (main_ratio,) if main_ratio == st_ratio else (main_ratio, st_ratio)


# ====================================================================== 价格
def round_tick(value: float | None, tick: float = 0.01) -> float | None:
    """四舍五入到最小变动单位（9.1 的 `round(·, 2)`）。

    不用 Python 的 `round`：它是"银行家舍入"（`round(2.675, 2)` 得 2.67），
    而交易所的限价是四舍五入。差一分钱会让涨停价算低 1 分，于是封死的票被判成
    "能成交"——这是回测虚高的经典来源之一。

    **限价不走这条函数，走 `_limit_price()`。** `floor(x/tick + 0.5) * tick` 对
    "刚好落在半个 tick 上"的数是错的：`floor(1644.9999999999998 + 0.5)` 得 1644，
    而交易所要的是 1645。原因是 `prev × (1 ± r)` 这一步就已经在 float 里带上了误差
    （14.95 × 1.1 实际算成 16.444999999999999），`+0.5` 再也补不回来。这一分钱会让
    "16.45 元开盘"在一根合规的 bar 上被判成越界（实测 2015 年那一遍回放就炸在这里）。
    """
    if value is None or not math.isfinite(float(value)):
        return None
    decimals = max(0, -int(math.floor(math.log10(tick)))) if tick < 1 else 0
    steps = math.floor(abs(float(value)) / tick + 0.5)
    return round(math.copysign(steps * tick, float(value)), decimals)


def _limit_price(prev_close_raw: float, ratio: float, *, up: bool,
                 tick: float = 0.01) -> float:
    """交易所的限价：`前收 × (1 ± r)` 按 tick 四舍五入。

    **两件事都在十进制上做，缺一件就错一分钱：**

    1. 前收先归到最小变动单位。行情在 parquet 里是 float32，14.95 存成
       14.949999809265137；乘 1.1 得 16.44499978，落在半分的**下侧**，四舍五入得
       16.44，而交易所的涨停价是 16.45。这根 bar 一开盘就是 16.45，于是 6.1.1 的
       口径闸门把它判成"坏数据"——2015 年那一遍十六年回放就是在这里炸的。
       前收是分位报价，尾差不是信息，不能进乘法。
    2. 乘法本身用 `Decimal`。`14.95 × 1.1` 在 double 里是 16.444999999999999，
       `floor(x/0.01 + 0.5)` 同样落到 1644。

    也不再用 `steps × tick` 回乘：`1644 × 0.01` 在 double 里是 16.439999999999998，
    闸门拿它去加一个 tick 会得到 16.449999999999999，比真值小一丝。
    """
    step = Decimal(str(float(tick)))
    prev = (Decimal(str(float(prev_close_raw))) / step).quantize(
        Decimal(1), rounding=ROUND_HALF_UP)
    rate = Decimal(str(float(ratio)))
    scaled = prev * ((Decimal(1) + rate) if up else (Decimal(1) - rate))
    steps = scaled.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return float(steps * step)


def limit_prices(prev_close_raw: float, ratio: float,
                 tick: float = 0.01) -> tuple[float | None, float | None]:
    """涨停价、跌停价。`prev_close_raw` 必须是**未复权**的前收盘价。

    除权除息日的前收盘价要用交易所公布的除权参考价（9.1 第二段），数据里就是
    `prev_close_raw` 这一列——它不等于前一交易日的收盘价，那正是除权的信号，
    见 `exrights_ratio()`。
    """
    if prev_close_raw is None or not math.isfinite(float(prev_close_raw)) or prev_close_raw <= 0:
        return None, None
    prev = float(prev_close_raw)
    return (_limit_price(prev, ratio, up=True, tick=tick),
            _limit_price(prev, ratio, up=False, tick=tick))


def stops_at_limit(price: float | None, prev_close_raw: float | None, ratio: float, *,
                   up: bool, tick: float = 0.01, limit_tolerance: float = 0.0015) -> bool:
    """价格是否**正好停在**该比例的限价上（两侧都卡）。

    `at_limit_up` / `at_limit_down` 是单侧的，单独用没问题——价格不可能越过涨停价。
    但候选带有多档时（主板 10% 与 5%）单侧就不成立：10% 的涨停价当然也 ≥ 5% 的涨停价，
    单侧判会把每一笔 10% 涨停都说成"5% 带涨停"。所以要判"停在"而不是"高于"。
    """
    if price is None or prev_close_raw is None:
        return False
    if not (math.isfinite(float(price)) and math.isfinite(float(prev_close_raw))):
        return False
    up_price, down_price = limit_prices(prev_close_raw, ratio, tick)
    target = up_price if up else down_price
    if target is None:
        return False
    tol = _tolerance(prev_close_raw, limit_tolerance, tick)
    return abs(float(price) - target) <= tol + 1e-9


def _tolerance(prev_close_raw: float, limit_tolerance: float, tick: float) -> float:
    """容差的价格口径：比例容差 × 前收，但最多一个最小变动单位。"""
    return min(float(limit_tolerance) * abs(float(prev_close_raw)), float(tick))


def at_limit_up(open_price: float | None, prev_close_raw: float | None, ratio: float, *,
                tick: float = 0.01, limit_tolerance: float = 0.0015) -> bool:
    up, _ = limit_prices(prev_close_raw, ratio, tick)
    if up is None or open_price is None or not math.isfinite(float(open_price)):
        return False
    tol = _tolerance(prev_close_raw, limit_tolerance, tick)
    return float(open_price) >= up - tol


def at_limit_down(open_price: float | None, prev_close_raw: float | None, ratio: float, *,
                  tick: float = 0.01, limit_tolerance: float = 0.0015) -> bool:
    _, down = limit_prices(prev_close_raw, ratio, tick)
    if down is None or open_price is None or not math.isfinite(float(open_price)):
        return False
    tol = _tolerance(prev_close_raw, limit_tolerance, tick)
    return float(open_price) <= down + tol


# ====================================================================== 整手
def lots_for(amount: float, price: float, lot: int = 100) -> int:
    """8.2 第 2 步：`floor(金额 ÷ 价格 ÷ 100)` 手。价格非正或金额不足返回 0。"""
    if price is None or not math.isfinite(float(price)) or float(price) <= 0:
        return 0
    if amount is None or not math.isfinite(float(amount)) or float(amount) <= 0:
        return 0
    return int(math.floor(float(amount) / float(price) / int(lot)))


def notional(lots: int, price: float, lot: int = 100) -> float:
    """手数 → 金额（元，两位小数）。"""
    return round(int(lots) * int(lot) * float(price), 2)


# ====================================================================== 成交可能性
@dataclass(frozen=True)
class FillDecision:
    """9.2 那张表的判定结果。`reason` 非空即"不能成交"，要原样写进日志。"""

    fillable: bool
    price: float | None = None
    reason: str = ""
    limited: bool = False          # 滑点后越界，按涨跌停价成交（10.3 末段）
    at_limit: str | None = None    # "UP" / "DOWN"，判定依据，写进 risk_events


def _bar_value(bar: Mapping[str, Any] | None, name: str) -> float | None:
    if bar is None:
        return None
    value = bar.get(name) if hasattr(bar, "get") else getattr(bar, name, None)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if not math.isfinite(number) else number


def decide_fill(side: str, bar: Mapping[str, Any] | None, *,
                prev_close_raw: float | None,
                ratio: float,
                slippage_rate: float,
                tick: float = 0.01,
                limit_tolerance: float = 0.0015,
                lot: int = 100,
                ratios: tuple[float, ...] | None = None,
                limit_price: float | None = None) -> FillDecision:
    """9.2：给定**成交日**的开盘价，判定能不能成交、成交价是多少。

    调用方传入的 `bar` 必须是成交那一天（T+1）的行情，不是产生信号那一天（T）的。
    10.3 那句"不能使用 T 日收盘后才能知道的信息，以 T 日收盘价假设成交"说的就是这件事。

    买入（9.2 前两行）：开盘价贴在涨停价上，无论是"全天未打开"还是"开盘后打开"，
    都**不按开盘价成交**，处置是放弃这一只、顺延到下一位候选。所以两行在代码里是
    同一个判断——区分它们需要分时数据，而分时数据在日线口径下不存在。
    卖出（后两行）：开盘价贴在跌停价上判"卖单失效"，顺延次日重试（7.7.4）。

    停牌用"没有 bar 或成交量为 0"判定，与 `strategy/universe.py` 的 `is_suspended`
    同一口径（10.3、7.7.4）。

    `ratios` 是**候选带**（见 `limit_ratios()`）：主板有 10% 与 5% 两档，命中任何一档
    都算贴住限价。不给就退化成 `(ratio,)`，与旧行为一致。之所以要候选而不是单选：
    5% 带的主板股票在 10% 的口径下"永远不在涨停上"，于是**开盘涨停还能买进、跌停
    还能卖出**——那不是保守或激进的问题，是把两笔不可能的成交记进了账本。

    `limit_price`（10.3a，默认 `None` = 旧行为）给了就改判成可成交限价单：
    **开盘价已经优于限价就按开盘价成交，否则日内触及限价才按限价成交，两者都没有
    就是没成交**，滑点不参与。它只替换"成交价"，不替换上面第一层"能不能成交"的
    判定——开盘涨停照样买不到、开盘跌停照样卖不掉，否则限价单就成了绕过 9.2 的
    后门。
    """
    side = str(side).upper()
    if side not in ("BUY", "SELL"):
        raise ValueError(f"side 只能是 BUY/SELL，收到 {side!r}")

    bands = tuple(dict.fromkeys(ratios or (ratio,)))
    # 滑点夹取用**最宽**的那一档：宽带只会把价格夹在更外的位置，不会凭空制造越界。
    wide = max(bands)

    open_price = _bar_value(bar, "open")
    volume = _bar_value(bar, "volume")
    if bar is None or open_price is None:
        return FillDecision(False, reason="停牌：当日没有行情（10.3）")
    if volume is not None and volume <= 0:
        return FillDecision(False, reason="停牌：当日成交量为 0（10.3）")
    if open_price <= 0:
        return FillDecision(False, reason=f"开盘价异常：{open_price!r}（9.2 数据有效性）")

    up, down = limit_prices(prev_close_raw, wide, tick)
    if up is None:
        return FillDecision(False, reason="缺少前收盘价，涨跌停算不出来（9.1）")
    if open_price > up + tick + 1e-9:
        raise DataCaliberError(
            f"开盘价 {open_price:.2f} 高于涨停价 {up:.2f} 一个最小变动单位以上："
            f"这样的成交在交易所不存在，只能是这根 bar 的 open 与 prev_close_raw"
            f"不是同一口径（6.1.1 第 5 条）")

    if side == "BUY":
        hit = next((r for r in bands
                    if stops_at_limit(open_price, prev_close_raw, r, up=True, tick=tick,
                                      limit_tolerance=limit_tolerance)), None)
        if hit is not None:
            up_hit, _ = limit_prices(prev_close_raw, hit, tick)
            return FillDecision(False, reason=f"开盘涨停（{open_price:.2f} ≥ {up_hit:.2f}，"
                                             f"{hit:.0%} 带），"
                                             "放弃并顺延下一位候选（9.2）", at_limit="UP")
        if limit_price is not None:
            return _fill_at_limit("BUY", bar, open_price, float(limit_price), down, up, tick)
        price, limited = _apply_slippage(open_price, 1.0 + float(slippage_rate), down, up, tick)
        return FillDecision(True, price=price, limited=limited)

    hit = next((r for r in bands
                if stops_at_limit(open_price, prev_close_raw, r, up=False, tick=tick,
                                  limit_tolerance=limit_tolerance)), None)
    if hit is not None:
        _, down_hit = limit_prices(prev_close_raw, hit, tick)
        return FillDecision(False, reason=f"开盘跌停（{open_price:.2f} ≤ {down_hit:.2f}，"
                                         f"{hit:.0%} 带），"
                                         "卖单失效、顺延次日（9.2 / 7.7.4）", at_limit="DOWN")
    if limit_price is not None:
        return _fill_at_limit("SELL", bar, open_price, float(limit_price), down, up, tick)
    price, limited = _apply_slippage(open_price, 1.0 - float(slippage_rate), down, up, tick)
    return FillDecision(True, price=price, limited=limited)


def _fill_at_limit(side: str, bar: Mapping[str, Any], open_price: float, limit_price: float,
                   down: float | None, up: float | None, tick: float) -> FillDecision:
    """10.3a：可成交限价单的成交价与成败。

    买方 `开盘价 ≤ 限价` → 按**开盘价**成交（挂单在开盘集合竞价里就成了，拿到的就是
    开盘价，不是限价）；否则 `最低价 ≤ 限价` → 按**限价**成交；否则没成交。卖方镜像。

    这个顺序不能反。反过来先按限价成交，等于假设"每一笔都刚好买到自己挂的价"，
    那会把开盘就成交的单子一律记成更差的价（买方更低、卖方更高），凭空造出收益。
    """
    low, high = _bar_value(bar, "low"), _bar_value(bar, "high")
    if side == "BUY":
        if open_price <= limit_price + 1e-9:
            price, limited = _apply_slippage(open_price, 1.0, down, up, tick)
            return FillDecision(True, price=price, limited=limited)
        if low is not None and low <= limit_price + 1e-9:
            price, limited = _apply_slippage(limit_price, 1.0, down, up, tick)
            return FillDecision(True, price=price, limited=limited)
        return FillDecision(False, reason=f"限价 {limit_price:.2f} 未触及（10.3a）："
                                         f"开盘 {open_price:.2f} 高于限价，"
                                         f"当日最低 {low if low is None else round(float(low), 2)}")
    if open_price >= limit_price - 1e-9:
        price, limited = _apply_slippage(open_price, 1.0, down, up, tick)
        return FillDecision(True, price=price, limited=limited)
    if high is not None and high >= limit_price - 1e-9:
        price, limited = _apply_slippage(limit_price, 1.0, down, up, tick)
        return FillDecision(True, price=price, limited=limited)
    return FillDecision(False, reason=f"限价 {limit_price:.2f} 未触及（10.3a）："
                                     f"开盘 {open_price:.2f} 低于限价，"
                                     f"当日最高 {high if high is None else round(float(high), 2)}")


def _apply_slippage(open_price: float, factor: float, down: float | None,
                    up: float | None, tick: float) -> tuple[float, bool]:
    """10.3：`成交价 = 开盘价 × (1 ± 滑点率)`，按 0.01 取整且不得越出涨跌停区间。

    **越界时要夹住并标记 `limited`，不能直接放弃。** 开盘价紧贴涨停（只差一分钱）时，
    加 0.08% 滑点必然越界；把它当成"买不到"是把执行假设塞进了撮合，而真实世界里
    那一笔就是按涨停价成交的。
    """
    raw = float(open_price) * float(factor)
    price = round_tick(raw, tick)
    if price is None:
        return float(open_price), False
    limited = False
    if up is not None and price > up:
        price, limited = up, True
    if down is not None and price < down:
        price, limited = down, True
    return price, limited


# ====================================================================== 除权
def exrights_ratio(prev_close_raw: float | None, prior_close_raw: float | None,
                   tick: float = 0.01) -> float | None:
    """除权除息日的调整比例，没有事件时返回 None。

    判据是"交易所给的昨收（除权参考价）≠ 前一交易日的实际收盘价"。比例的
    含义是**每一元市值变成了多少**：`10 派 3 元 + 10 送 2 股`之后，参考价大约是
    原价的 0.7 倍，比例就取 0.7。

    第一阶段的处理是**不允许持仓跨越除权日**（9.3 末段）：检测到事件就在前一交易日
    收盘强制卖出，而不是拿一个只知道总比例、不知道"多少是现金、多少是股份"的数
    去改持仓。用总比例改股数会把现金分红当成送股——两者对成本与后续盈亏的影响
    完全不同，而且错得看不出来。完整调整需要每股分红与送转比例，当前数据源没有。
    """
    if prev_close_raw is None or prior_close_raw is None:
        return None
    try:
        ref, prior = float(prev_close_raw), float(prior_close_raw)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(ref) and math.isfinite(prior)) or ref <= 0 or prior <= 0:
        return None
    if abs(ref - prior) <= float(tick) / 2:
        return None
    return ref / prior


# 9.3a：小除权的边界。`k = 除权参考价 ÷ 前收 ≥ 0.95` 视为"分红不超过股价 5%"，
# 可以按纯现金处理（送转比例取 0）。再往下就分不清那 5% 以上有多少是股份，
# 只能照旧强制卖出——分不出就不猜，是这条规则的整个理由。
DIVIDEND_MIN_RATIO = 0.95


def cash_dividend(prev_close_raw: float | None, prior_close_raw: float | None, *,
                  tick: float = 0.01,
                  min_ratio: float = DIVIDEND_MIN_RATIO) -> float | None:
    """小除权事件按纯现金处理，返回**每股分红**；大事件或没有事件返回 None。

    交易所给的除权参考价就是答案的一半：

        ref = (P - 现金分红) ÷ (1 + 送转比例)

    一个方程两个未知数，解不开。所以只在"送转比例取 0 也不会错太多"的区间里
    才用它——`ref ÷ P ≥ 0.95`，即分红不超过股价 5%，此时每股分红 = `P − ref`
    （两者都取整到 0.01，所以这个差是精确的，不是估计）。

    十六年实测（`logs/_exrights_k.py`，`bt_band_a` 的 69 张除权强制卖出）：
    82.6% 落在这一侧，中位 `k = 0.9887`（约 1.1% 的一次普通现金分红）。
    """
    ratio = exrights_ratio(prev_close_raw, prior_close_raw, tick=tick)
    if ratio is None or ratio >= 1.0 or ratio < float(min_ratio):
        return None
    return round(float(prior_close_raw) - float(prev_close_raw), 4)


def sellable_qty(qty: int, sellable: int, buy_date: date | str | None, day: date | str,
                 t_plus: int = 1) -> int:
    """T+1：今天买的今天不能卖。`buy_date` 为空（从库里恢复的老仓位）视为可卖。

    用自然日差不等于交易日差，但 T+1 只要求"下一个日历日之后"，周五买入、周一是
    自然日差 3，判定仍然是可卖——方向正确。反过来（节假日）只会让判定更宽松，
    而"更宽松"在卖出侧意味着可能少一次卖单失效，这一点记在 9.3 的余量里。
    """
    if buy_date is None:
        return int(qty)
    stamp = pd.Timestamp(buy_date).date()
    if (pd.Timestamp(day).date() - stamp).days >= max(1, int(t_plus)):
        return int(qty)
    return min(int(sellable), int(qty))
