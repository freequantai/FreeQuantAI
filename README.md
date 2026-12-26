<!-- Copyright https://aquantai.hongsu.top/ -->

# FreeQuantAI

> **免责声明：本站数据只提供开源研究，不对任何投资提供建议。**

FreeQuantAI（AQuantAI 2.0 独立版）是一套面向 A 股的量化研究、策略回测与纸面交易系统。
项目覆盖从数据获取、时点化数据访问、因子与组合构建、交易规则与风险控制，到回测、
每日纸面盘推进、只读监控界面和 Android 手机端的完整链路。

- 官方仓库：<https://github.com/freequantai/FreeQuantAI>
- 统一入口：<https://aquantai.hongsu.top/>
- 许可证：[MIT](LICENSE)

---

## 目录

- [核心特性](#核心特性)
- [系统架构](#系统架构)
- [技术栈](#技术栈)
- [项目结构](#项目结构)
- [环境准备](#环境准备)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [数据准备](#数据准备)
- [运行主流程](#运行主流程)
- [策略回测](#策略回测)
- [纸面盘每日推进](#纸面盘每日推进)
- [只读监控界面](#只读监控界面)
- [手机端与只读 API](#手机端与只读-api)
- [部署与定时任务](#部署与定时任务)
- [测试](#测试)
- [安全与数据说明](#安全与数据说明)
- [文档](#文档)
- [许可证](#许可证)

---

## 核心特性

### 1. 数据层

- **行情数据**：通过交易所公开接口增量获取，沪市使用上交所云行情，深市使用深交所报表；
  后复权价格由本地按前收自滚生成（`data/sources/hfq.py`）。
- **财务数据**：通过巨潮资讯网获取三表摘要、股本结构与定期报告公告，在本地计算 TTM 归母净利、
  负债率、BPS、股本及现金流比率（`data/sources/cninfo_fin.py`）。
- **增量与幂等**：`data.update` / `data.update_fin` 根据缓存自身的数据末日计算缺口；
  没有新数据时零成本退出，写回采用临时文件 + 原子替换，避免半截 parquet 污染缓存。
- **取数证据**：每次真正落盘的行情批次会写入证据 JSON（取数参数、行数、失败/无数据统计、
  批次摘要与判定结果），方便追溯数据来源。
- **时点化访问**：所有策略与回测读取统一经过 `core.data_portal.DataPortal(as_of=...)`，
  超出 as-of 的数据窗口直接抛 `LookaheadError`，避免未来函数与幸存者偏差。

### 2. 策略与研究

- 多因子研究框架：MOM、LIQ、VOL、VAL、QLT 等因子实现、横截面排名、方向配置与加权合成
  （`strategy/factors.py`、`strategy/composite.py`）。
- 逐日股票池与行业中性约束；股票池按上市/退市区间时点化判定，不依赖最新快照。
- 参数全部由 `config.yaml` 注入，不在业务逻辑中写死；配置文件缺项会在启动校验时报错。
- 研究目录 `research/` 保留第零阶段实验脚本与可复核的结果摘要，详见规格文档。

### 3. 交易与回测

- 纸面交易引擎按日循环：昨日挂单撮合 → 现金/持仓过账 → 收盘生成新单 → 风控检查 → 交易限制处理。
- 支持 A 股核心规则：T+1、100 股整手、主板/创业板/科创板/北交所涨跌停、停牌、
  佣金最低收费、印花税、过户费、滑点、除权除息处理等。
- 风控覆盖持仓权重上下限、单票金额上下限、行业集中度、相关性、波动率降档、事件止损、
  数据异常保护等，并写入风险事件表。
- 回测与实盘共用同一套引擎函数，只替换时钟与数据源；回测支持随机对照、打乱排名、
  区间分段和 Markdown 报告输出。

### 4. 运行与展示

- **纸面盘编排**：`tools/paper_day.py` 一条命令完成“补行情 → 推账本 → 记录运行日志”，
  带文件锁、防睡眠、窗口内幂等跳过与补数截止时间保护。
- **只读监控界面**：`app.py` 使用 Streamlit 展示配置、数据覆盖、账户、净值、持仓、
  调仓计划和日报，使用 SQLite 只读连接，界面上不存在任何写路径。
- **手机端**：`tools/mobile_api.py` 提供带 token 的只读 JSON API；`mobile/` 是基于 Flutter
  的 Android 客户端，支持净值、计划、持仓、运行状态、报告五个页签以及调仓日提醒。
- **部署脚本**：提供 Windows 计划任务、Linux systemd/cron、云主机初始化脚本与部署说明。

### 5. 质量保障

- 配置漂移检查、数据泄漏抽检、账户对账、纸面盘一致性检查等工具。
- 完整的 Python 测试套件与 Flutter 测试；所有依赖版本在 `requirements.txt` 中钉死。

---

## 系统架构

```text
┌─────────────────────────────┐
│ 交易所公开行情 / 巨潮财务    │
│ data/sources/*              │
└──────────────┬──────────────┘
               │ data.update / data.update_fin
               ▼
┌─────────────────────────────┐
│ Parquet 缓存                 │
│ data_store/cache/*.parquet  │
└──────────────┬──────────────┘
               │ DataPortal(as_of=...)
               ▼
┌─────────────────────────────┐
│ 因子 / 股票池 / 综合打分      │
│ strategy/*                  │
└──────────────┬──────────────┘
               │ 每日信号 / 调仓计划
               ▼
┌─────────────────────────────┐       ┌──────────────────────────┐
│ 交易引擎 / 回测              │──────▶│ SQLite 账本               │
│ trading/*、tools/*          │       │ data_store/aquant.db     │
└─────────────────────────────┘       └────────────┬─────────────┘
                                                    │ 只读
                     ┌──────────────────────────────┼──────────────────────────────┐
                     ▼                              ▼                              ▼
             app.py (Streamlit)          tools/mobile_api.py              tools/paper_check.py
             只读监控界面                 只读 JSON API + token            一致性检查 / 对账
                                                    │
                                                    ▼
                                           mobile/ (Flutter Android)
                                           默认入口 https://aquantai.hongsu.top/
```

---

## 技术栈

| 类别 | 组件 / 版本 |
|---|---|
| 语言 | Python 3.12 |
| 数据处理 | pandas 3.1.1、numpy 2.5.4、pyarrow 26.0.1 |
| 存储 | SQLite（WAL 模式）、Parquet |
| 配置 | PyYAML 6.0.3 |
| 时区 | tzdata 2026.6（Asia/Shanghai） |
| 监控界面 | Streamlit 1.67.0、Plotly 7.1.0 |
| 手机端 API | Starlette 1.11.2、uvicorn 0.58.0、requests 2.34.2 |
| 手机端 App | Flutter / Dart（Android） |
| 测试 | pytest 9.0.1、flutter_test |

> 依赖版本固定是有意为之：第三方库升级可能改变计算结果，升级任何版本都应重新运行测试并核对结果。

---

## 项目结构

```text
FreeQuantAI/
├── app.py                     # Streamlit 只读监控界面
├── main.py                    # 主入口：自检、股票池、因子、泄漏检查、交易、调度
├── config.yaml                # 基线配置（所有策略/风控/费用参数）
├── bt_fin2026.yaml            # 回测/实验配置
├── bt16_fin2026.yaml          # 回测/实验配置
├── bt_probe.yaml              # 回测/实验配置
├── sim_2025.yaml              # 模拟盘配置
├── requirements.txt           # Python 依赖（版本钉死）
├── py.cmd                     # Windows 下调用 .venv Python 的便捷包装
├── pytest.ini                 # pytest 配置
├── AQuantAI_2.0_V1.0.md      # 完整设计与实现规格（含历史决策与踩坑记录）
├── LICENSE                    # MIT License
├── core/                      # 配置、时钟、DataPortal、调度器、日报、调仓计划、风控建议
├── data/                      # 缓存读写、行情/财务增量更新、实时行情与数据源适配
│   ├── cache.py               # Parquet 表缓存与原子替换
│   ├── update.py              # 行情增量更新（交易所公开数据）
│   ├── update_fin.py          # 财务增量更新（巨潮三表摘要）
│   ├── realtime.py            # 实时行情（腾讯行情接口）
│   └── sources/               # 上交所、深交所、巨潮等数据源
├── database/                  # SQLite 连接、模型与仓储层
├── strategy/                  # 因子、合成打分、股票池、逐日策略引擎
├── trading/                   # 账户、撮合、交易规则、风控、每日交易引擎
├── tools/                     # 运行脚本与运维工具
│   ├── paper_day.py           # 纸面盘每日一键入口
│   ├── paper_step.py          # 推进账本单步
│   ├── paper_check.py         # 纸面盘一致性检查
│   ├── run_backtest.py        # 回测运行与报告
│   ├── mobile_api.py          # 手机端只读 JSON API
│   ├── mobile_api_task.py     # 安装/核对/删除 Windows API 常驻任务
│   └── ...                    # 下单票据、调仓计划、对账、配置检查、实验工具
├── research/                  # 第零阶段研究脚本、因子实验、输出摘要
├── tests/                     # Python 测试套件
├── mobile/                    # Flutter Android 客户端（只读）
│   ├── lib/                   # Dart 源码（五个页签、API 客户端、提醒）
│   ├── test/                  # Flutter 测试
│   ├── android/               # Android 工程配置
│   └── build_apk.ps1          # APK 构建脚本
├── deploy/                    # Windows / Linux 部署脚本与说明
│   ├── README.md              # Linux 上云部署说明
│   ├── cloud_bootstrap.sh     # 云主机环境初始化
│   ├── paper_day.sh           # Linux 纸面盘入口
│   ├── crontab.txt            # Linux 定时任务示例
│   ├── aquantai-ui.service    # systemd 只读界面服务
│   ├── hide_task_windows.ps1  # Windows 计划任务窗口隐藏工具
│   └── _task_backup/          # Windows 任务定义备份
└── docs/
    └── android_app.md         # Android 客户端接口、构建与排错说明
```

> 运行时产物（`data_store/`、`logs/`、`reports/`、`research/cache/`、`.env`、数据库与缓存文件）
> 已在 `.gitignore` 中排除，不会提交到仓库。

---

## 环境准备

### 前置条件

- Python **3.12**（`requirements.txt` 中的 numpy/pandas 版本依赖 3.12）
- Windows 10/11、Linux 或 macOS
- 如需构建 Android App：Flutter SDK、Android SDK、JDK 21
- 建议至少 4 GB 可用内存用于全量行情写回/纸面盘检查；低内存环境避免运行 `--check --deep`

### 安装依赖

```bash
git clone https://github.com/freequantai/FreeQuantAI.git
cd FreeQuantAI
```

Windows：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Linux / macOS：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Windows 下也可以使用仓库自带的 `py.cmd`（等价于 `.venv\Scripts\python.exe -u ...`）：

```powershell
.\py.cmd main.py --check
```

### 环境变量

复制示例文件并按需填写：

```bash
cp .env.example .env
```

`.env` 只用于本地开发，已被 `.gitignore` 忽略。API Key 只能通过环境变量读取，禁止写入配置文件或提交到仓库。
未配置任何 Key 时 AI 层保持关闭（`config.yaml` 中 `ai.enabled: false`），不影响主流程运行。

---

## 快速开始

```bash
# 1. 启动自检
python main.py --check

# 2. 深度检查（会读取更多配置、库结构与缓存，低内存机器慎用）
python main.py --check --deep

# 3. 准备交易日历 / 缓存 / 数据库后，按需运行后续流程
python main.py --build-universe --days 250
```

首次运行前请先完成下一节的数据准备。项目不会随仓库分发行情、财务、账本数据库或运行日志。

---

## 配置说明

`config.yaml` 是系统的唯一配置入口，`core/settings.py` 会做严格校验：缺少必需项即启动失败。
主要配置段：

| 配置段 | 作用 |
|---|---|
| `paths` | 运行目录、数据库、行情缓存路径（默认 `data_store/aquant.db`、`data_store/cache`） |
| `clock` | 时区与开收盘时间（默认 `Asia/Shanghai`、`15:00` / `09:30`） |
| `account` | 初始资金、现金储备说明 |
| `cost` | 佣金、最低佣金、印花税、过户费、滑点与往返成本预算 |
| `strategy` | 因子权重与方向、窗口、排名阈值、持仓数、调仓周期、时间止损、择时开关 |
| `risk` | 权重/金额上下限、持仓数、行业集中度、相关性、波动率阈值、事件止损、回撤档位 |
| `trading` | 整手股数、最小价位、T+1、各板块涨跌停、涨跌停判定容差、禁买天数 |
| `benchmark` | 基准指数（默认中证 500 `000905`，并列出中证 1000 作为对照） |
| `universe` | 股票池板块范围、上市天数、成交额、价格、跌停次数、负债率过滤条件 |
| `ai` | AI 增强层开关与供应商（默认关闭） |
| `ui` / `logging` | 界面标题、刷新间隔、日志级别与日志文件 |

不同环境和实验可以使用独立 YAML 配置，通过 `--config <文件>` 指定。
生产纸面盘使用 `data_store/paper.yaml`（不在仓库中，需要按部署环境准备）；基线 `config.yaml` 与纸面盘配置的差异会影响成交与预算口径，请勿混用。

---

## 数据准备

仓库不包含数据缓存，首次使用需要自行获取：

### 1. 行情数据（交易所公开数据）

```bash
python -m data.update --end 2026-12-26 --source exchange --config config.yaml
```

常用参数：

- `--end YYYY-MM-DD`：补到指定交易日
- `--limit N`：只处理前 N 只股票（试跑用）
- `--dry-run`：只统计缺口，不写回
- `--cache DIR`：覆盖配置中的 `paths.raw_cache`
- `--config FILE`：指定配置文件

说明：

- 当前行情通道只有 `exchange`，缺口由缓存自身的数据末日决定，重复执行是幂等的。
- 交易所通道一次处理一个交易日；遇到多日缺口时需按交易日逐日补齐（必要时用循环脚本）。
- 取数过程中会写入 `evidence/` 证据文件，实际写入采用原子替换。

### 2. 财务数据（巨潮三表摘要）

```bash
python -m data.update_fin --end-stat 2026-12-31 --source cninfo --config config.yaml
```

常用参数：

- `--end-stat YYYY-MM-DD`：目标报告期（季末日期，如 `2026-03-31`、`2026-06-30`、`2026-09-30`、`2026-12-31`）
- `--limit N`、`--dry-run`、`--cache DIR`、`--config FILE`
- `--rebuild-cashflow`：按新口径从可复算的最早报告期重建现金流数据（通常只需执行一次）

### 3. 数据源自检（只读）

```bash
# 沪市云行情取一只样本，检查字段
python -m data.sources.sse_daily --probe 600000

# 对比指定交易日现场装配结果与已落盘证据
python -m data.sources.exchange_day --day 2026-12-25 --cache data_store/cache --compare
```

> 首次建库需要覆盖的日期越多，耗时越长。建议先用 `--limit` / `--dry-run` 验证链路，
> 再执行完整更新。

---

## 运行主流程

`main.py` 统一提供以下子流程（按需组合）：

```bash
# 自检与深度检查
python main.py --check
python main.py --check --deep

# 构建股票池（可指定区间/天数）
python main.py --build-universe --days 250 --start 2024-01-01 --end 2026-12-26

# 导入财务快照 / 因子计算 / 泄漏检查
python main.py --load-fundamentals
python main.py --factors
python main.py --leak-check --samples 500 --seed 7

# 运行模拟交易并核对账户
python main.py --trade
python main.py --reconcile

# 查看某日任务安排或按调度运行
python main.py --tasks --date 2026-12-26
python main.py --schedule
python main.py --schedule --once --wait
```

常用选项：

- `--config FILE`：指定配置文件，默认 `config.yaml`
- `--json`：自检/检查结果以 JSON 输出
- `--dry-run`：交易流程只计算不写库
- `--only close_data,screen`：调度时只执行指定任务
- `--fetch`：调度任务发现缺口时自动拉取数据（默认只提示）

---

## 策略回测

在完成数据准备并初始化数据库后，可通过 `tools/run_backtest.py` 运行回测：

```bash
python tools/run_backtest.py \
  --config config.yaml \
  --start 2010-01-01 \
  --end 2025-12-31 \
  --out reports/backtest.md
```

常用参数：

| 参数 | 说明 |
|---|---|
| `--config FILE` | 配置文件，默认 `config.yaml` |
| `--db FILE` | 覆盖配置中的数据库路径，便于并行保存多组回测 |
| `--start` / `--end` | 回测起止日期 |
| `--every N` | 每隔 N 个交易日抽样一行结果 |
| `--prepare-from SOURCE` | 从已有数据库复制一份干净账本再回测 |
| `--report-only` | 只根据已有结果重新生成报告 |
| `--out FILE` | 输出 Markdown 报告（UTF-8） |
| `--shuffle-seed N` | 随机打乱排名做对照组（固定种子可复现） |
| `--random-count N` | 生成 N 个随机组合对照 |

仓库还包含若干实验配置：`bt_fin2026.yaml`、`bt16_fin2026.yaml`、`bt_probe.yaml`、`sim_2025.yaml`。
回测前请确认配置中的数据库路径和缓存路径符合本机环境。

---

## 纸面盘每日推进

生产纸面盘推荐只通过 `tools/paper_day.py` 运行，它会依次执行：

1. 获取取数锁（`logs/paper/paper_day.lock`），防止窗口重试与人工补跑并发写缓存；
2. 调用 `python -m data.update --source exchange` 补齐行情缓存；
3. 调用 `tools/paper_step.py` 推进账本（账本写入有自己的调度锁）；
4. 在 `logs/paper/day_log.md` 写入一行运行日志。

```bash
# 只查看当前状态（还差几个交易日）
python tools/paper_day.py --status

# 每日标准入口：补行情并推进到今天
python tools/paper_day.py --skip-if-done --source exchange

# 行情已补好，只推进账本
python tools/paper_day.py --no-fetch

# 只推进到指定日期（演练/回放）
python tools/paper_day.py --until 2026-12-25 --no-fetch
```

说明：

- 默认配置路径是 `data_store/paper.yaml`（生产配置，不在仓库中）；**不要**随意改成 `config.yaml`，两者口径不同。
- 取数失败且未到截止时间（默认 `23:15`）时会以退出码 `3` 安静退出，等待下一次窗口重试；
  超过截止时间会记录失败。
- 退出码：`0` 成功（含“没有新的一天”）、`1` 状态异常/推进失败、`2` 配置被拒、`3` 等待取数。
- 常用配套检查：

```bash
python tools/paper_check.py --tail 5
python tools/order_ticket.py --help
```

---

## 只读监控界面

启动 Streamlit 界面（只读）：

```bash
python -m streamlit run app.py
```

默认读取 `config.yaml`。如果查看纸面盘账本，可指定对应配置：

```bash
# Linux / macOS
AQUANT_CONFIG=data_store/paper.yaml python -m streamlit run app.py

# PowerShell
$env:AQUANT_CONFIG = "data_store\paper.yaml"; python -m streamlit run app.py
```

界面使用 SQLite 只读连接（`mode=ro` + `PRAGMA query_only`），用于展示配置、数据覆盖、
账户与净值、持仓、调仓计划、运行状态和日报；不会提供任何下单或改账入口。

---

## 手机端与只读 API

### 1. 启动只读 API

先准备 token 文件（不要提交到 Git）：

```bash
python -c "import secrets, pathlib; pathlib.Path('data_store').mkdir(exist_ok=True); pathlib.Path('data_store/mobile_token.txt').write_text(secrets.token_urlsafe(32), encoding='ascii')"

# 默认只监听 127.0.0.1:8788；没有 token 时进程拒绝启动
python tools/mobile_api.py --port 8788 --token-file data_store/mobile_token.txt
```

如需局域网/组网访问，可显式指定监听地址（确认网络边界后再开放）：

```bash
python tools/mobile_api.py --host 0.0.0.0 --port 8788 --token-file data_store/mobile_token.txt
```

接口全部为 `GET`，用 `X-Auth-Token: <token>` 或 `Authorization: Bearer <token>` 鉴权：

| 路径 | 说明 |
|---|---|
| `/api/health` | 免鉴权健康检查 |
| `/api/summary` | 账户、最新净值、当日涨跌、峰值/回撤、仓位、数据截止日 |
| `/api/positions` | 当前持仓（含名称，来自 `universe.parquet`） |
| `/api/equity?days=120` | 净值序列与逐日回撤 |
| `/api/trades?limit=30` | 最近成交 |
| `/api/orders?state=pending|all` | 委托与未成交原因 |
| `/api/watchlist?limit=10` | 最新交易日名次前 N |
| `/api/status` | 纸面盘最后一行、账本文件与备份、日报状态 |
| `/api/report` | 最近一份日报元数据与摘要（停更会如实返回 `stale_days`） |
| `/api/plan` | 下一个调仓日计划：卖出/买入、理由、整手预算、持仓建议 |

### 2. Android App

`mobile/` 是 Flutter 只读客户端，包含总览、计划、持仓、运行、报告五个页签，以及调仓日提醒。

- 默认数据入口：`https://aquantai.hongsu.top/`（可在 App「连接」页临时覆盖地址与 token）
- 构建 APK：

```powershell
# 默认使用统一数据入口
.\mobile\build_apk.ps1

# 如需覆盖入口地址（例如内网调试）
.\mobile\build_apk.ps1 http://<host>:8788
```

`mobile/build_apk.ps1` 中的 Android SDK、JDK、Flutter 路径为本机路径，换机器构建前请先按实际安装位置修改。
详细的接口说明、Tailscale 调试方式、构建与排错记录见 [docs/android_app.md](docs/android_app.md)。

---

## 部署与定时任务

- **Windows**：使用 `deploy/hide_task_windows.ps1` 隐藏任务窗口，`tools/mobile_api_task.py` 管理手机 API 常驻任务；
  纸面盘任务以 `paper_day.py --skip-if-done --source exchange` 为入口，建议设置 19:00–23:00 的重试窗口。
- **Linux**：参考 [deploy/README.md](deploy/README.md)，包含 `cloud_bootstrap.sh`（Python 3.12 + venv + Asia/Shanghai）、
  `paper_day.sh`、`crontab.txt`、`aquantai-ui.service`。云主机部署需要至少 4 GB 内存（全量行情写回峰值可达约 3 GB），
  1 GB 机器仅适合只读界面影子验证。
- **公网入口**：手机端统一入口为 `https://aquantai.hongsu.top/`，由反向代理转发到本机只读 API；
  如使用内网调试，可按 `docs/android_app.md` 使用 Tailscale/WireGuard。

---

## 测试

运行 Python 测试：

```bash
pytest
```

运行 Flutter 测试（需要 Flutter SDK）：

```bash
cd mobile
flutter test
```

说明：部分测试依赖本机生产配置或实验配置（如 `data_store/paper.yaml`、`data_store/bt_band*.yaml`），
在仓库默认未包含这些运行时文件时会自动跳过；如需完整覆盖，请按部署环境准备对应配置。

---

## 安全与数据说明

- **不提交密钥**：`.env`、`*.key`、API Key、token 文件均已排除；密钥只从环境变量读取。
- **只读边界**：Streamlit 界面与手机 API 均使用只读数据库连接；手机 API 必须携带 token。
- **运行数据不入库**：`data_store/`、`logs/`、`reports/`、`research/cache/`、SQLite 数据库与 parquet 缓存均在 `.gitignore` 中。
- **网络请求**：行情与财务取数会访问交易所、巨潮资讯网及行情接口；请遵守各数据源的使用规则并自行评估网络与频率限制。
- **投资风险**：本项目仅用于开源研究与技术验证，不构成任何投资建议；历史回测收益不代表未来表现。

---

## 文档

- [AQuantAI_2.0_V1.0.md](AQuantAI_2.0_V1.0.md)：系统设计、章节式规格、历史事故记录与设计决策
- [docs/android_app.md](docs/android_app.md)：Android 客户端接口、构建、Tailscale 调试与排错清单
- [deploy/README.md](deploy/README.md)：Linux 云主机部署与切换说明

---

## 许可证

本项目采用 [MIT License](LICENSE) 开源。

Copyright (c) 2026 freequantai — <https://aquantai.hongsu.top/>
