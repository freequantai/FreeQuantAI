#!/usr/bin/env bash
# Copyright https://aquantai.hongsu.top/

# 在一台干净的 Ubuntu（22.04 / 24.04）上把运行时装出来。可重复执行。
#
#   sudo bash deploy/cloud_bootstrap.sh [安装目录，默认 /opt/aquantai]
#
# 为什么不用系统自带 Python：这台机器的 3.10 装不了 requirements 里钉死的
# numpy 2.5.4（requires_python >= 3.12）。uv 装 3.12 只要几秒，比加 PPA 干净。
# 系统包一律不动——caddy / v2ray 那些跟本项目无关的服务不该被牵扯进来。
set -euo pipefail

ROOT="${1:-/opt/aquantai}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"

echo "== 目录 =="
mkdir -p "$ROOT"/{bin,logs,logs/paper,reports,data_store,research/cache}

echo "== uv =="
if [ ! -x /root/.local/bin/uv ]; then
  curl -LsSf https://astral.sh/uv/install.sh -o /tmp/uv_install.sh
  sh /tmp/uv_install.sh
fi
/root/.local/bin/uv --version

echo "== Python 3.12 =="
/root/.local/bin/uv python install 3.12

echo "== 虚拟环境 =="
cd "$ROOT"
if [ ! -x .venv/bin/python ]; then
  /root/.local/bin/uv venv --seed --python 3.12 .venv
fi
.venv/bin/python -V

echo "== 依赖（版本照 requirements.txt，一条不改）=="
.venv/bin/python -m pip install -q --disable-pip-version-check -r "$HERE/requirements.txt"

echo "== 时区 =="
timedatectl set-timezone Asia/Shanghai
date

echo "== 核对 =="
.venv/bin/python - <<'PY'
import pandas, numpy, pyarrow, streamlit
print("pandas", pandas.__version__, "numpy", numpy.__version__,
      "pyarrow", pyarrow.__version__, "streamlit", streamlit.__version__)
PY
df -h / | tail -1
free -m | head -2
