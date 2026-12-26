# Copyright https://aquantai.hongsu.top/

"""生成演练用的配置：独立库、真缓存、报告写到 reports/。

演练不能写在 `data_store/aquant.db` 上——那里面有第三阶段四天的真实账户和
16 年历史，重放会把成交叠上去。所以另起一个库，只借缓存里的真行情。

用法：
    python tools/make_demo_config.py            # 40 日无人值守演练 → sched_demo
    python tools/make_demo_config.py resume     # 中断恢复演练 → resume_drill
    python tools/make_demo_config.py replay2026 --isolated
                                                 # 一整个实验目录（库/备份/报告全隔开）

`--isolated` 的意义：一次跨整年的复盘会产出 200 多份报告和几十份备份。与上一次
实验混在同一个 `reports/daily` 里，事后就没法说清"这份报告属于哪个账户"——
文件名只有日期，而两个实验会覆盖同一批交易日。
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

sys.stdout.reconfigure(encoding="utf-8")
PROJECT = Path(__file__).resolve().parent.parent

# `resume` 那一份必须是全新的空库：恢复演练要杀掉进程再重启，库里有别的历史就说不清
# "被跳过的是不是上一次跑过的"。
NAME = sys.argv[1] if len(sys.argv) > 1 else "sched_demo"
ISOLATED = "--isolated" in sys.argv[2:]
raw = yaml.safe_load((PROJECT / "config.yaml").read_text(encoding="utf-8"))
if ISOLATED:
    store = PROJECT / "data_store" / NAME
    raw["paths"] = {
        "data_store": str(store),
        "logs": str(PROJECT / "logs"),
        "reports": str(PROJECT / "reports" / NAME),
        "database": str(store / "aquant.db"),
        "raw_cache": str(PROJECT / "research" / "cache"),
    }
else:
    raw["paths"] = {
        "data_store": str(PROJECT / "data_store"),
        "logs": str(PROJECT / "logs"),
        "reports": str(PROJECT / "reports"),
        "database": str(PROJECT / "data_store" / f"{NAME}.db"),
        "raw_cache": str(PROJECT / "research" / "cache"),
    }
target = PROJECT / "data_store" / f"{NAME}.yaml"
target.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
print(target)

# **隔离库是空的。** 行情可以由 `--fetch` 从缓存补，财报不能——`fundamental_pit`
# 只由 `--load-fundamentals` 写。2026 年那次整年回放就漏了这一步：208 个交易日
# 的隔离库里 `fundamental_pit` 是 0 行，7.4.3 / 7.4.4 两条硬性剔除全年静默失效，
# 40 笔买入里 11 笔是规格明令不买的，而当时的日志一个字都没提。
# 所以这里把"下一步必须做什么"直接印出来，而不是等它变成一份看不出来的成绩单。
if ISOLATED:
    print("\n隔离库还需要两步才有决策资格（顺序不能颠倒）：")
    print(f"  python main.py --config {target} --load-fundamentals")
    print(f"  python main.py --config {target} --check")
    print("--check 里『财务』一项必须是就绪。它是空的时引擎会整天跳过（不出名单），"
          "不会再交出一份没做过硬性剔除的排名。")
