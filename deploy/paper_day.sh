#!/usr/bin/env bash
# Copyright https://aquantai.hongsu.top/

# 19:00 那次纸面盘推进的入口。cron 只调这一行，参数与 Windows 那台完全一致。
#
# 与家里的差别只有两处：解释器换成 .venv，密钥从 /etc/aquantai.env 读——
# 不用注册表，也不把 key 写进 cron 的命令行（`ps` 里看得见）。
set -u
cd "${AQUANT_ROOT:-/opt/aquantai}" || exit 1
set -a; . /etc/aquantai.env; set +a
exec .venv/bin/python tools/paper_day.py --skip-if-done
