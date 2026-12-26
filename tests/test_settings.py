# Copyright https://aquantai.hongsu.top/

"""配置层：真实 config.yaml 必须能加载，坏配置必须在启动时失败。

两个理由让它单独占一个文件：

1. 第三章把"参数全部走配置"定成硬要求，那么**配置能不能加载**就是程序能不能
   启动的第一道门——`main.py --check` 只是把这一条包了个壳。这里先钉住壳里的东西。
2. 跨字段校验必须逐条钉。单看每一项都对、合起来矛盾的配置（例如
   `time_stop_days == rebalance_days`）不会让任何一行代码抛错，只会让某个机制
   悄悄变成死代码——那种错要等到半年后"为什么卖出缓冲区没生效"才被发现。
   下面每一条 `pytest.raises` 都对应一种那样的组合。
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import time

import pytest
import yaml

from core.settings import DEFAULT_CONFIG_PATH, Settings, SettingsError, load_settings


@pytest.fixture(scope="module")
def real() -> Settings:
    return load_settings(DEFAULT_CONFIG_PATH)


@pytest.fixture()
def raw() -> dict:
    """真实配置的原始 dict。每个用例拿到的都是干净的一份。"""
    return yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


def _load(raw: dict, tmp_path) -> Settings:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return load_settings(path)


# ---------------------------------------------------------------- 真实配置
def test_real_config_loads_and_carries_the_spec_numbers(real):
    assert real.version == 1
    assert real.account.initial_cash == pytest.approx(50_000.0)      # 8.1
    assert real.strategy.n_hold == 6                                  # 第 3 轮
    assert real.risk.max_holdings == 6
    assert real.strategy.rebalance_days == 20 and real.strategy.time_stop_days == 30   # 7.6
    assert real.clock.close_time == time(15, 0)                       # 10.3：收盘后出信号
    assert real.benchmark.code == "000905"
    assert real.benchmark.names["000905"] == "中证500"
    # 两条默认关闭的开关。它们不是"还没填"，是**决定过**不打开：
    # 8.5.3 实测回撤降档会锁死路径，5.0 要求 AI 全程可关。
    assert real.risk.drawdown_enabled is False
    assert real.ai.enabled is False
    assert real.risk.drawdown_tiers == (0.15, 0.20, 0.25, 0.30)
    assert real.risk.drawdown_name_caps == (3, 1, 1, 0)               # 最后一档只卖不买


def test_settings_are_immutable(real):
    # 运行期改参数等于"这一轮和上一轮不是同一套假设"，事后无从归因。
    with pytest.raises(FrozenInstanceError):
        real.strategy.n_hold = 8
    with pytest.raises(FrozenInstanceError):
        real.risk.drawdown_tiers = (0.1,)


def test_cost_reproduces_the_10_4_table(real):
    rt = real.cost.round_trip(8_333.0)
    assert rt["fees"] == pytest.approx(14.33, abs=0.01)        # 佣金 10 + 印花税 4.17 + 过户 0.17
    assert rt["slippage"] == pytest.approx(13.33, abs=0.01)    # 0.08% 单边 × 2
    assert rt["total"] == pytest.approx(27.67, abs=0.01)       # 10.4 的合计
    assert rt["ratio"] == pytest.approx(0.00332, abs=1e-5)     # 0.332%

    # 7.9 的预算是 0.30%，比实算低 0.04pp。这个差额是**记账**，不是待修正的 bug：
    # 修它就得改全部历史结果。所以这里把它写成断言，防止有人"顺手"把预算改成 0.332%。
    assert real.cost.round_trip_budget == pytest.approx(0.0030)
    assert rt["ratio"] - real.cost.round_trip_budget == pytest.approx(0.00032, abs=5e-5)


def test_minimum_commission_dominates_small_tickets(real):
    # 8,333 元的来回在 5 元最低佣金上折出 0.12%——这正是第 3 轮把单票金额
    # 从 12,500 降到 8,333 时要付的代价（19.4）。
    small = real.cost.round_trip(1_000.0)
    assert small["buy_fee"] == pytest.approx(5.0 + 0.01)       # 佣金触底 + 过户费
    large = real.cost.round_trip(100_000.0)
    assert large["buy_fee"] == pytest.approx(30.0 + 1.0)       # 万三已经超过最低收费


def test_relative_paths_are_resolved_against_the_config_file(real):
    # 相对路径按**配置文件所在目录**解析，不按当前工作目录——否则从 tests/ 里
    # 跑一次就可能建出一个 tests/data_store 的库。
    assert real.paths.root == DEFAULT_CONFIG_PATH.parent
    assert real.paths.database.is_absolute()
    assert real.paths.database.name == "aquant.db"
    assert real.paths.raw_cache is not None
    assert real.paths.raw_cache.resolve() == (
        real.paths.root / "data_store" / "cache").resolve()


def test_ensure_dirs_creates_the_output_dirs(raw, tmp_path):
    settings = _load(raw, tmp_path)
    settings.paths.ensure_dirs()
    for path in (settings.paths.data_store, settings.paths.logs, settings.paths.reports):
        assert path.is_dir()
        assert path.is_relative_to(tmp_path)


# ---------------------------------------------------------------- 缺项
@pytest.mark.parametrize(
    "section",
    ["paths", "clock", "account", "cost", "strategy", "risk", "trading", "universe", "benchmark", "ai"],
)
def test_every_section_is_mandatory(raw, tmp_path, section):
    raw.pop(section)
    with pytest.raises(SettingsError, match=section):
        _load(raw, tmp_path)


def test_missing_key_names_the_field(raw, tmp_path):
    raw["strategy"].pop("n_hold")
    with pytest.raises(SettingsError, match=r"strategy\.n_hold"):
        _load(raw, tmp_path)


def test_null_value_is_treated_as_missing(raw, tmp_path):
    raw["risk"]["weight_max"] = None
    with pytest.raises(SettingsError, match=r"risk\.weight_max"):
        _load(raw, tmp_path)


def test_flag_written_as_string_is_refused(raw, tmp_path):
    # YAML 里写 `enabled: "false"` 得到的是字符串，不是布尔——它会一路为真。
    raw["ai"]["enabled"] = "false"
    with pytest.raises(SettingsError, match=r"ai\.enabled"):
        _load(raw, tmp_path)


def test_missing_file_and_broken_yaml_are_settings_errors(tmp_path):
    with pytest.raises(SettingsError, match="不存在"):
        load_settings(tmp_path / "nope.yaml")

    broken = tmp_path / "broken.yaml"
    broken.write_text("paths: [unclosed\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="解析失败"):
        load_settings(broken)


# ---------------------------------------------------------------- 跨字段：策略（7.6）
def test_time_stop_must_exceed_the_rebalance_cycle(raw, tmp_path):
    # 相等时"强制换仓"永远轮不到，卖出缓冲区变成死代码——7.6 专门强调过这一点。
    raw["strategy"]["time_stop_days"] = raw["strategy"]["rebalance_days"]
    with pytest.raises(SettingsError, match="卖出缓冲区"):
        _load(raw, tmp_path)


def test_rank_order_must_hold(raw, tmp_path):
    raw["strategy"]["buy_rank"] = 130          # 买入池比卖出池还宽
    with pytest.raises(SettingsError, match="buy_rank"):
        _load(raw, tmp_path)


def test_every_composited_factor_needs_a_direction(raw, tmp_path):
    raw["strategy"]["factor_sign"].pop("LIQ")
    with pytest.raises(SettingsError, match="LIQ"):
        _load(raw, tmp_path)


def test_direction_without_a_weight_is_refused(raw, tmp_path):
    raw["strategy"]["factor_sign"]["VOL"] = -1
    with pytest.raises(SettingsError, match="VOL"):
        _load(raw, tmp_path)


def test_max_missing_factors_cannot_defeat_the_rule(raw, tmp_path):
    # 两个因子时 max_missing=2 等于"永远不剔除"，7.5.3 的规则就没意义了。
    raw["strategy"]["max_missing_factors"] = 2
    with pytest.raises(SettingsError, match="max_missing_factors"):
        _load(raw, tmp_path)


# ---------------------------------------------------------------- 跨字段：风控（8.1/8.2/8.3/8.5）
def test_amount_and_weight_must_describe_the_same_position(raw, tmp_path):
    raw["risk"]["amount_max"] = 7_000.0        # 7,000 / 50,000 = 14%，与 18% 对不上
    with pytest.raises(SettingsError, match="8.1/8.2"):
        _load(raw, tmp_path)


def test_changing_initial_cash_alone_also_breaks_consistency(raw, tmp_path):
    # 这条是上一条的另一半：把本金改成 10 万而不动金额上下限，
    # 权重就变成了 5.3%～9%——单看每项都"合理"，合起来与 8.1 矛盾。
    raw["account"]["initial_cash"] = 100_000.0
    with pytest.raises(SettingsError, match="8.1/8.2"):
        _load(raw, tmp_path)


def test_holdings_count_must_agree_with_n_hold(raw, tmp_path):
    raw["risk"]["max_holdings"] = 8
    with pytest.raises(SettingsError, match="max_holdings"):
        _load(raw, tmp_path)


def test_volatility_thresholds_must_be_ordered(raw, tmp_path):
    raw["risk"]["vol_warn"] = 0.40
    with pytest.raises(SettingsError, match="vol_recover"):
        _load(raw, tmp_path)


def test_drawdown_ladder_must_get_deeper(raw, tmp_path):
    raw["risk"]["drawdown_tiers"] = [0.20, 0.15, 0.25, 0.30]
    with pytest.raises(SettingsError, match="drawdown_tiers"):
        _load(raw, tmp_path)


def test_name_caps_must_not_increase_with_depth(raw, tmp_path):
    # 越深的档位反而允许持有更多只，等于"回撤了反而加仓"。
    raw["risk"]["drawdown_name_caps"] = [1, 3, 1, 0]
    with pytest.raises(SettingsError, match="drawdown_name_caps"):
        _load(raw, tmp_path)


def test_ladder_lengths_must_match(raw, tmp_path):
    raw["risk"]["drawdown_name_caps"] = [3, 1, 1]
    with pytest.raises(SettingsError, match="等长"):
        _load(raw, tmp_path)


@pytest.mark.parametrize(
    "flag, hint",
    [("allow_leverage", "19.5"), ("allow_drawdown_relax", "20.4")],
)
def test_the_two_204_bans_cannot_be_turned_on(raw, tmp_path, flag, hint):
    # 20.4 明令禁止的两条。写进配置的唯一作用是让代码有地方拒绝它，
    # 而不是留一个"改一下就生效"的开关。
    raw["risk"][flag] = True
    with pytest.raises(SettingsError, match=hint):
        _load(raw, tmp_path)


# ---------------------------------------------------------------- 跨字段：交易与基准
def test_limit_tolerance_stays_below_the_tightest_limit(raw, tmp_path):
    raw["trading"]["limit_tolerance"] = 0.05   # 与 ST 的 5% 相等 → 每天都会被判成涨跌停
    with pytest.raises(SettingsError, match="limit_tolerance"):
        _load(raw, tmp_path)


def test_open_must_precede_close(raw, tmp_path):
    raw["clock"]["open_time"] = "15:30"
    with pytest.raises(SettingsError, match="open_time"):
        _load(raw, tmp_path)


def test_bad_clock_format_is_reported_with_its_path(raw, tmp_path):
    raw["clock"]["close_time"] = "15点"
    with pytest.raises(SettingsError, match=r"clock\.close_time"):
        _load(raw, tmp_path)


def test_benchmark_needs_a_readable_name(raw, tmp_path):
    # 报告里印一串"000905"没人看得懂，而看懂基准是看懂超额的第一步（16.4）。
    raw["benchmark"]["names"].pop("000905")
    with pytest.raises(SettingsError, match="中文名"):
        _load(raw, tmp_path)


def test_benchmark_code_must_be_six_digits(raw, tmp_path):
    raw["benchmark"]["alt_code"] = "852"
    with pytest.raises(SettingsError, match="六位"):
        _load(raw, tmp_path)


# ---------------------------------------------------------------- AI（5.0）
def test_ai_cannot_be_enabled_without_a_key(raw, tmp_path, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    raw["ai"]["enabled"] = True
    with pytest.raises(SettingsError, match="API Key"):
        _load(raw, tmp_path)


def test_ai_can_be_enabled_when_the_key_exists(raw, tmp_path, monkeypatch):
    # 反向用例：校验不能严到"永远打不开"。Key 只从环境变量读，不落进 config.yaml。
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-placeholder")
    raw["ai"]["enabled"] = True
    assert _load(raw, tmp_path).ai.enabled is True
