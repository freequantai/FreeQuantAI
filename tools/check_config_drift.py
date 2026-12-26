# Copyright https://aquantai.hongsu.top/

"""核对 `config.yaml` 与 `research/config.py` 的数值是否一致。

这两份配置的职责不同，但数值必须相同：

- `research/config.py` 让第零阶段的结果**可复现**（它进配置指纹，改一个数旧结果全部不可比）；
- `config.yaml` 让回测与实盘**共用一套参数**（它不带指纹，改了要重跑 tests/ 并写轮次记录）。

如果两边数值悄悄分开，就会出现最难查的一类问题：回测按 0.30% 预算算出了一个净收益，
实盘按 config.yaml 的另一个数下单，而两份文件都"自洽"。所以这里把每一对能对上的数
逐条比一遍——不是抽查，是全表。

**比对范围是"能对上的"**：`config.yaml` 里有而研究侧根本没有的量（风控档位、交易规则、
界面与日志）这里不判，但会列出来。写清楚盲区，比假装全都覆盖了有用。

用法：
    python tools/check_config_drift.py                 以退出码表示是否一致（0 = 一致）
    python tools/check_config_drift.py --config x.yaml 指定配置文件
"""

from __future__ import annotations

import argparse
import importlib.util
import math
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import Settings, load_settings  # noqa: E402


# ---------------------------------------------------------------- 取值
def _load_research(path: Path) -> Any:
    """按文件路径加载 research/config.py。

    不走 `import research.config`：那会先把 `research/__init__.py` 执行掉，而它下面挂着
    取数与回测的一整套东西。核对参数不该为了读 40 个常数把 pandas 全载进来。
    """
    if not path.exists():
        raise FileNotFoundError(f"找不到研究侧配置 {path}")
    spec = importlib.util.spec_from_file_location("_research_config_for_drift", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} 无法作为模块加载")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dotted(obj: Any, path: str) -> Any:
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def _floats(value: Any) -> list[float]:
    return [float(v) for v in value]


def _dict_floats(value: Any) -> dict[str, float]:
    return {str(k): float(v) for k, v in dict(value).items()}


def _dict_int(value: Any) -> dict[str, int]:
    return {str(k): int(v) for k, v in dict(value).items()}


# (说明, config.yaml 的取值路径, 研究侧常量名, 归一化)。归一化是必要的：Python 侧是
# 元组、YAML 侧是列表，`(0.02, 0.98) != [0.02, 0.98]`，逐值比才有意义。
PAIRS: list[tuple[str, str, str, Callable[[Any], Any]]] = [
    # ---- 7.4 因子
    ("MOM 回看窗口", "strategy.mom_window", "MOM_WINDOW", int),
    ("MOM 跳过天数", "strategy.mom_skip", "MOM_SKIP", int),
    ("VOL 回看窗口", "strategy.vol_window", "VOL_WINDOW", int),
    ("LIQ 回看窗口", "strategy.liq_window", "LIQ_WINDOW", int),
    ("分位裁剪区间", "strategy.winsor", "WINSOR", _floats),
    ("因子权重", "strategy.factor_weights", "FACTOR_WEIGHTS", _dict_floats),
    ("因子方向", "strategy.factor_sign", "FACTOR_SIGN", _dict_int),
    ("缺失值中性分位", "strategy.neutral_rank", "NEUTRAL_RANK", float),
    ("最多容忍几个缺失因子", "strategy.max_missing_factors", "MAX_MISSING_FACTORS", int),
    # ---- 7.6 组合
    ("持仓只数", "strategy.n_hold", "N_HOLD", int),
    ("买入名次上限", "strategy.buy_rank", "BUY_RANK", int),
    ("卖出名次上限", "strategy.sell_rank", "SELL_RANK", int),
    ("替补名次上限", "strategy.sub_rank", "SUB_RANK", int),
    ("调仓周期", "strategy.rebalance_days", "REBALANCE_DAYS", int),
    ("强制换仓期", "strategy.time_stop_days", "TIME_STOP_DAYS", int),
    # ---- 7.8 择时
    ("择时极端档跌幅", "strategy.timing_extreme_drop", "TIMING_EXTREME_DROP", float),
    ("择时总仓位档位", "strategy.timing_tiers", "TIMING_TIERS", _floats),
    # ---- 7.9 成本
    ("单笔往返成本预算", "cost.round_trip_budget", "COST_ROUND_TRIP", float),
    # ---- 7.2 股票池
    ("最少上市天数", "universe.min_listed_days", "MIN_LISTED_DAYS", int),
    ("20 日均成交额下限", "universe.min_amount_20d", "MIN_AMOUNT_20D", float),
    ("价格下限", "universe.price_min", "PRICE_MIN", float),
    ("价格上限", "universe.price_max", "PRICE_MAX", float),
    ("60 日跌停次数上限", "universe.max_limitdown_60d", "MAX_LIMITDOWN_60D", int),
    # ---- 8.2 单笔金额
    ("单笔金额下限", "risk.amount_min", "POSITION_AMOUNT_MIN", float),
    ("单笔金额上限", "risk.amount_max", "POSITION_AMOUNT_MAX", float),
    # ---- 基准
    ("判定基准代码", "benchmark.code", "BENCHMARK_CODE", str),
    ("参考基准代码", "benchmark.alt_code", "BENCHMARK_ALT_CODE", str),
    ("基准中文名", "benchmark.names", "BENCHMARK_NAMES", lambda v: {str(k): str(x) for k, x in dict(v).items()}),
]


# ---------------------------------------------------------------- 比对
def _same(left: Any, right: Any) -> bool:
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if isinstance(left, float) or isinstance(right, float):
        try:
            return math.isclose(float(left), float(right), rel_tol=1e-9, abs_tol=1e-12)
        except (TypeError, ValueError):
            return False
    return left == right


def _show(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}:{_show(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_show(v) for v in value) + "]"
    return str(value)


def _pad(text: str, width: int) -> str:
    """按显示宽度补齐：中文占两列，`str.ljust` 会让整张表错位。"""
    width_of = lambda s: sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)  # noqa: E731
    return text + " " * max(0, width - width_of(text))


def compare(settings: Settings, research: Any) -> tuple[list[tuple[str, str, str, str]], list[str]]:
    """返回 (不一致项, 研究侧没有对应常量的 config 路径)。

    每条不一致是 (说明, config 路径, config 值, 研究侧值)，直接照原样印出来，
    不做"差不多"的判断——这几个数一个都不能差。
    """
    drift: list[tuple[str, str, str, str]] = []
    covered: set[str] = set()
    for label, path, name, norm in PAIRS:
        if not hasattr(research, name):
            continue                        # 研究侧没有这一项，属于盲区，下面统一列出
        covered.add(path)
        mine = norm(_dotted(settings, path))
        theirs = norm(getattr(research, name))
        if not _same(mine, theirs):
            drift.append((label, path, _show(mine), _show(theirs)))
    return drift, sorted(covered)


def _blind_spots(settings: Settings, covered: set[str]) -> list[str]:
    """config.yaml 里有、但研究侧没有对应常量的项。

    只列"策略与执行"这一侧（strategy / risk / cost / trading / universe / benchmark），
    时钟、账户、AI、界面这些本来就没有研究侧对应物，列出来只是噪音。
    """
    names = ("strategy", "risk", "cost", "trading", "universe", "benchmark")
    out: list[str] = []
    for section in names:
        value = getattr(settings, section, None)
        if value is None:
            continue
        for key in vars(value):
            path = f"{section}.{key}"
            if path not in covered:
                out.append(path)
    return sorted(out)


# ---------------------------------------------------------------- 入口
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_config_drift.py",
        description="核对 config.yaml 与 research/config.py 的数值一致性（第一阶段末）",
    )
    parser.add_argument("--config", default=None, help="配置文件路径，默认项目根的 config.yaml")
    parser.add_argument("--research", default=str(ROOT / "research" / "config.py"),
                        help="研究侧参数文件名，默认 research/config.py")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    research = _load_research(Path(args.research))
    drift, covered = compare(settings, research)
    blind = _blind_spots(settings, set(covered))

    print("-" * 78)
    # 不用 `↔`：它不在 GBK 里，默认的 Windows 控制台（cp936）会直接抛
    # UnicodeEncodeError，于是一个"核对通过"的工具在最常见的环境里跑不起来。
    print(f"配置一致性：{settings.source.name}  vs  {Path(args.research).name}")
    print(f"  可比对的项 {len(covered)} 个，逐项已核；研究侧无对应的项 {len(blind)} 个（见下）")
    print("-" * 78)
    if drift:
        print(f"发现 {len(drift)} 处不一致：")
        for label, path, mine, theirs in drift:
            print(f"  {label}（{path}）")
            print(f"    config.yaml        {mine}")
            print(f"    research/config.py {theirs}")
    else:
        print("一致：所有能对上的参数两边同值。")
    if blind:
        # 不判失败。但要印出来：这份核对证明的是"对上了的没分开"，
        # 不是"全部参数都没问题"。
        print(f"研究侧没有对应常量、因此未核对的项（{len(blind)}）：")
        print("  " + "、".join(blind))
    print("-" * 78)
    return 1 if drift else 0


if __name__ == "__main__":
    raise SystemExit(main())
