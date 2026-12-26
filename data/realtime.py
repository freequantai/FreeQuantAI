# Copyright https://aquantai.hongsu.top/

"""腾讯行情快照（`qt.gtimg.cn`）：**只给看盘用，不进决策链。**

三条边界，写在这里是因为它们决定了这个模块以后只能长成什么样：

1. **不进决策链。** 账本、名次、成交、限价全部来自交易所日线。两种源端的"前收"
   可能是两个数（除权日各按各的口径），拿实时价去算 10.3a 的限价，那一天的账本就与
   回测对不上了。这里只负责把 `数量 × 现价` 算给人看。
2. **不落盘。** 不写库、不写 parquet、不写台账：它没有历史，截下来也无法复现
   （16.5 的"同一段样本"要求），所以只能是一个瞬时读数。
3. **失败要说出来。** 一批掉了不该让整页空白：`fetch()` 返回 `(quotes, errors)`，
   页面把 errors 显示成一行警告——"少了几只"与"全都拿到了"必须长得不一样。

字段口径（2026-11-17 用 `sh600519 / sz300210 / bj430047 / sh000905` 实测，88 段）：

| 下标 | 含义 | 下标 | 含义 |
|---|---|---|---|
| 1 | 名称 | 30 | 快照时间 `YYYYMMDDHHMMSS` |
| 2 | 代码 | 31 / 32 | 涨跌 / 涨跌幅 % |
| 3 | 现价（停牌或未开盘为 0） | 33 / 34 | 最高 / 最低 |
| 4 | 昨收 | 36 / 37 | 成交量（手）/ 成交额（万元）|
| 5 | 今开 | 38 | 换手率 % |
| 6 | 成交量（手） | 39 / 46 | 市盈率 TTM / 市净率 |
| 9–18 | 买五档（价、量 ×5） | 47 / 48 | 涨停价 / 跌停价（无限制为 -1）|
| 19–28 | 卖五档（价、量 ×5） | 49 | 量比 |
| 29 | 最近逐笔 | 51 | 均价 |

**指数与个股同码**：`000905` 既是中证 500（`sh000905`）也是厦门港务（`sz000905`），
`000001` 既是上证指数（`sh000001`）也是平安银行（`sz000001`）。所以指数必须由调用方
显式声明（`index_codes=`），不能靠前缀猜。
"""
from __future__ import annotations

import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Sequence

QT_URL = "http://qt.gtimg.cn/q="
MAX_CHUNK = 60          # 实测一次 120 只也能回，留一半余量：这是别人的公共服务
TIMEOUT = 5.0


class QuoteError(RuntimeError):
    """整批一条都没回来。页面要能把它显示成一行红字，而不是一张空表。"""


@dataclass(frozen=True)
class Quote:
    """一只票在某一刻的读数。`price == 0` 表示停牌或还没开盘。"""

    code: str
    name: str
    price: float
    prev_close: float
    open: float
    high: float
    low: float
    volume: float
    amount: float          # 万元
    turnover: float        # %
    pe: float
    pb: float
    limit_up: float | None
    limit_down: float | None
    avg: float
    change: float
    change_pct: float
    stamp: datetime | None

    @property
    def suspended(self) -> bool:
        return self.price <= 0

    @property
    def mark(self) -> float:
        """可用来算市值的价：停牌/未开盘退回昨收。

        这里**不许**用 0：一只停牌票会让"实时市值"当天少掉一整个仓位，
        看起来像跌停，其实是没成交。
        """
        return self.prev_close if self.price <= 0 else self.price

    @property
    def vs_prev_pct(self) -> float | None:
        if self.prev_close <= 0 or self.price <= 0:
            return None
        return (self.price - self.prev_close) / self.prev_close * 100.0


def board_symbol(code: str, *, index: bool = False) -> str:
    """代码 → 行情前缀。表与 `strategy/universe.py` 的板块判定同一张。"""
    c = str(code).strip()
    if index:
        return "sh" + c
    if c.startswith(("8", "4", "920")):
        return "bj" + c
    if c.startswith(("6", "9")):        # 60x/68x 与沪市 B 股 900xxx
        return "sh" + c
    return "sz" + c


def _num(parts: Sequence[str], i: int) -> float:
    try:
        return float(parts[i])
    except (IndexError, ValueError):
        return 0.0


def _opt_num(parts: Sequence[str], i: int) -> float | None:
    """涨停/跌停价用 -1 表示"没有限制"，不能把它当成一个价格显示。"""
    value = _num(parts, i)
    return None if value < 0 else value


def _stamp(text: str) -> datetime | None:
    text = text.strip()
    if len(text) != 14 or not text.isdigit():
        return None
    try:
        return datetime.strptime(text, "%Y%m%d%H%M%S")
    except ValueError:
        return None


def parse_pairs(text: str) -> dict[str, Quote]:
    """按 **symbol** 键解析：`sh000905` 与 `sz000905` 是两只不同的东西，
    只有 symbol 分得开（代码分不开）。"""
    out: dict[str, Quote] = {}
    for line in text.split(";"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        symbol, _, value = line.partition("=")
        body = value.strip().strip('"')
        if not body:
            continue
        quote = _quote_of(body)
        if quote is not None:
            out[symbol.replace("v_", "").strip()] = quote
    return out


def _quote_of(body: str) -> Quote | None:
    parts = body.split("~")
    if len(parts) < 40:
        return None
    code = parts[2].strip()
    if not code:
        return None
    return Quote(
        code=code,
        name=parts[1].strip(),
        price=_num(parts, 3),
        prev_close=_num(parts, 4),
        open=_num(parts, 5),
        high=_num(parts, 33),
        low=_num(parts, 34),
        volume=_num(parts, 36),
        amount=_num(parts, 37),
        turnover=_num(parts, 38),
        pe=_num(parts, 39),
        pb=_num(parts, 46),
        limit_up=_opt_num(parts, 47),
        limit_down=_opt_num(parts, 48),
        avg=_num(parts, 51),
        change=_num(parts, 31),
        change_pct=_num(parts, 32),
        stamp=_stamp(parts[30]),
    )


def parse_text(text: str) -> dict[str, Quote]:
    """按 **代码** 索引，给"我只关心这几只股票"的场景用。

    宽容两件事：不存在的代码回 `v_sz999999=""`（空串跳过），字段数不足的行跳过。
    指数不要用这个函数——它与个股同码（`000905` / `000001`），必须用 `parse_pairs`。
    """
    return {q.code: q for q in parse_pairs(text).values()}


def latest_stamp(quotes: dict[str, Quote]) -> datetime | None:
    """这一批读数里最新的一笔快照时间。页面用它说"几点的价"。"""
    stamps = [q.stamp for q in quotes.values() if q.stamp is not None]
    return max(stamps) if stamps else None


def fresh_note(stamp: datetime | None, now: datetime) -> str | None:
    """这一帧到底是不是"现在"。返回 None 表示不是现在的，其余一律要用话说出来。

    收盘后、午休、周末、假期打开页面，"每 3 秒刷新"刷的都是同一个数。不说清，
    人就会把它当成还在走的盘——这比没有这一页更危险。
    """
    if stamp is None:
        return "行情里没有时间戳，无法确认这一帧是什么时候的。"
    if stamp.date() < now.date():
        return (f"最新一笔快照是 {stamp:%Y-%m-%d %H:%M:%S}，不是今天；"
                "这是上一个交易日的定格，不是现在的价。")
    if (now.hour, now.minute) >= (15, 0):
        return (f"现在 {now:%H:%M}，已收盘：这一帧是今日收盘定格"
                f"（{stamp:%H:%M:%S}），价格不再变化。")
    if (11, 30) <= (now.hour, now.minute) < (13, 0):
        return (f"午间休市：最新一笔是 {stamp:%H:%M:%S}，13:00 之后才会再变。")
    return None


def http_get(query: str, timeout: float = TIMEOUT) -> str:
    """一次请求。**必须按 GBK 解**：这个接口回的是 GBK，按 UTF-8 解出来是问号。"""
    req = urllib.request.Request(QT_URL + query, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode("gbk", errors="replace")


def _chunks(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def fetch(codes: Sequence[str], *, index_codes: Sequence[str] = (), chunk: int = MAX_CHUNK,
          timeout: float = TIMEOUT, getter=None) -> tuple[dict[str, Quote], list[str]]:
    """取一批快照。返回 `（按代码索引的读数（指数按 symbol），出错说明）`。

    一个批次失败不影响其它批次，但**没有任何一批回来**时抛 `QuoteError`：那是"通道坏了"，
    与"这只票今天没成交"是两件事，页面上的处理完全不同。

    读数的键：股票用 **6 位代码**，指数用 **symbol**（`sh000905`）。因为指数与个股同码
    （`000905` 既是中证500 也是厦门港务），用代码做键时两者会互相覆盖——一只持仓
    会显示成 6283.01，看得见但错得离谱。
    """
    getter = getter or http_get
    stock_codes = [str(c) for c in codes]
    idx_codes = [str(c) for c in index_codes]
    symbols = list(dict.fromkeys(
        [board_symbol(c) for c in stock_codes]
        + [board_symbol(c, index=True) for c in idx_codes]))

    quotes: dict[str, Quote] = {}
    errors: list[str] = []
    groups = list(_chunks(symbols, max(1, int(chunk))))
    ok = 0
    for i, group in enumerate(groups, start=1):
        try:
            text = getter(",".join(group), timeout)
        except Exception as exc:                    # noqa: BLE001 - 断网/超时/被限流都算
            errors.append(f"第 {i}/{len(groups)} 批（{len(group)} 只）失败："
                          f"{type(exc).__name__}: {exc}")
            continue
        ok += 1
        for symbol, quote in parse_pairs(text).items():
            # symbol 与"代码本会映射到的那个 symbol"一致 → 按代码存；否则（指数）按 symbol 存。
            quotes[quote.code if symbol == board_symbol(quote.code) else symbol] = quote

    if groups and ok == 0:
        raise QuoteError("；".join(errors) or "一个批次都没有回来")

    wanted = stock_codes + [board_symbol(c, index=True) for c in idx_codes]
    missing = [c for c in wanted if c not in quotes]
    if missing:
        head = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
        errors.append(f"{len(missing)} 只没有回报（退市/代码不存在/当日无行情）：{head}")
    return quotes, errors
