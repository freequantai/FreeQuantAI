<!-- Copyright https://aquantai.hongsu.top/ -->

# 上云：把纸面盘搬到一台 Linux 服务器

> **状态：2026-11-21 在一台 1 GB 机器上完整跑过一遍，验证全绿，当日全部撤回。**
> 撤回原因只有一个——内存不够（见下面第 0 节三条实测）。这份文件留着，是给下次
> 真有一台 ≥4 GB 机器时直接照做用的；搬过一遍的东西都已核过，不是设想。
> 详细记录与撤回清单见 `AQuantAI_2.0_V1.0.md` §20.10。

这套东西本来就在 Windows 上跑，搬过去要动的地方很少——`ProcessLock` 早就有
`fcntl` 分支，`keep_awake` 在非 Windows 上直接不挂，`_api_key()` 先读环境变量、
注册表只是 Windows 的兜底。真正要重新想的是三件事：**调度、密钥、出口 IP**。

本目录就是这三件事的成品，换机器时按顺序装一遍即可。

## 0. 这台机器够不够

| 项 | 要求 | 为什么 |
|---|---|---|
| 内存 | **≥ 4 GB** | `append_prices()` 是全表读改写：13.9M 行 read→concat→dedup→sort，实测峰值 **3,065 MB**；`paper_day --status` 也要 **1,893 MB**。1 GB 机器上要么被 OOM 杀，要么在 swap 上磨一小时 |
| 磁盘 | ≥ 20 GB 可用 | 生产数据 3.4 GB（库 2.9 GB + 行情 0.44 GB）+ venv ~0.7 GB + 备份 |
| CPU | 2 核 | 取数是 IO 等待，2 核足够 |
| Python | **3.12** | `requirements.txt` 钉的 numpy 2.5.4 写着 `requires_python >= 3.12`；Ubuntu 22.04 自带的 3.10 装不上 |

内存那条是实测出来的，不是估的（`logs/_mem_probe.py` / `_mem_check.py` / `_mem_status.py`）：

| 场景 | 峰值 | 1 GB 机器 |
|---|---|---|
| `append_prices()` 全表读改写 | 3,065 MB | 跑不了 |
| `paper_day.py --status` | 1,893 MB | 跑不了 |
| `main.py --check --deep` | 2,179 MB | 跑不了 |
| `main.py --check` | 662 MB | 能跑（已实测）|
| 界面单页 | < 300 MB | 能跑（12 页已逐页验过）|

**所以 1 GB 的机器只能当影子机**：它能证明库、行情、台账、界面都是好的，但拿它跑 19:00
就会每天被杀一次，还会把自己的进程送进 OOM killer 的候选名单——而同一台机器上
跑着 v2ray 与 caddy。`paper_day.sh` 与 cron 那一步要等升配后再启用。

## 1. 装运行时

```bash
sudo bash deploy/cloud_bootstrap.sh /opt/aquantai
```

脚本做五件事：建目录、装 uv、装 Python 3.12、建 venv 并按 `requirements.txt` 装依赖、
把时区设成 `Asia/Shanghai`（**必须**，否则 cron 的 19:00 是 UTC 的 19:00）。
已有的 caddy / v2ray 一律不碰。

## 2. 搬代码与数据

只搬生产需要的那几样，回测库（`data_store/bt_*`、`rand_*`，合起来 110 GB）留在家里：

```
/opt/aquantai/
├── app.py main.py config.yaml requirements.txt …      # 代码与小文件
├── core/ data/ database/ strategy/ trading/ tools/ tests/ research/*.py
├── data_store/aquant.db                2.9 GB   ← 台账与数据银行
├── data_store/paper.yaml                        ← 纸面盘配置（见第 3 步）
└── research/cache/prices.parquet       422 MB   ← 行情
    research/cache/{fundamentals,cashflow,index,universe,industry}.parquet
```

不要搬：`research/cache/_staging*`（取数暂存）、`prices.parquet.bak-caliber`（旧口径备份）、
`data_store/bt_*` 与 `rand_*`。

库要用 **SQLite 的 backup API** 做快照再传，不要直接拷文件——白天没人写不等于拷出来一定一致。

直连的 RTT 实测 554 ms，单条流的窗口撑不满链路：单流 0.35 MB/s、四路 0.99 MB/s。
传 3 GB 要用**并行分片**，别指望 scp 一条流。

## 3. 配置与密钥

```bash
cd /opt/aquantai
.venv/bin/python deploy/fix_paper_paths.py --root /opt/aquantai   # 只改那四个路径值
install -m 600 /dev/null /etc/aquantai.env    # paper_day.sh 会 source 它，先建个空文件
```

- 现在没有要填的密钥：`paper_day.sh` 只问本机 `127.0.0.1:8001` 的 freshness，不读任何 API Key。以后若要放，只能放 `/etc/aquantai.env`（0600），**不要写进 cron 命令行**（`ps` 里看得见）。
- 路径只改 `paths` 四个值，行尾注释与对齐一律保留：这份配置与回测配置的差异本身
  是被结算过的结论（9.3a / 10.3a），重排一次 yaml 就等于换了份配置。

## 4. 定时与界面

```bash
install -m 755 deploy/paper_day.sh /opt/aquantai/bin/paper_day.sh
crontab < deploy/crontab.txt          # 或照 crontab.txt 里的两行手贴
install -m 644 deploy/aquantai-ui.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now aquantai-ui
```

**先装界面，cron 等内存到位再装。** 界面是只读的、只要 300 MB；cron 那一行是真的写库的。
在 1 GB 机器上先装 cron 等于每天给自己写一条失败记录。

界面只绑 `127.0.0.1:8501`，从外面看走 SSH 隧道：

```bash
ssh -L 8501:127.0.0.1:8501 root@<服务器>
# 浏览器开 http://127.0.0.1:8501
```

这台机器的 iptables 是 ACCEPT 全通，绑 `0.0.0.0` 就是裸奔。

界面必须带 `AQUANT_CONFIG=/opt/aquantai/data_store/paper.yaml`。基线 `config.yaml`
与纸面盘那份差四项（`size_rule: floor`、`limit_orders: true`、
`corporate_action: dividend`、`slippage_rate: 0`），拿基线的参数去解释纸面盘的账，
调仓计划的预算格数会对不上。

## 5. 切换判据（先影子，后切换）

**只读验证**（不改任何东西）：

```bash
.venv/bin/python main.py --check --deep      # 全绿（--deep 要 2.2 GB，1 GB 机器会 OOM）
.venv/bin/python tools/paper_check.py --tail 5   # 五类对照：平账 / 末量 / 缺行与重复 / 池名次非空 / 性质与顺序
.venv/bin/python tools/paper_day.py --status     # 还差 0 个交易日（要 1.9 GB，1 GB 机器会 OOM）
```

这三条在**同一份库**上必须给出跟家里逐字相同的结论。

小内存机器上，把重命令套进 cgroup 再跑，别让我们的进程去跟 v2ray/caddy 抢 OOM 名额：

```bash
systemd-run --scope -p MemoryMax=700M -p MemorySwapMax=512M .venv/bin/python main.py --check
```

界面那一条别只看 `systemctl is-active`：Streamlit 的脚本按会话执行，没人连上去时 `app.py`
一行都没跑过。要证明每页都读得出来，用 AppTest 逐页跑（见 §20.10.3）：

```python
from streamlit.testing.v1 import AppTest
at = AppTest.from_file("/opt/aquantai/app.py", default_timeout=300); at.run()
for page in at.sidebar.radio[0].options:
    at.sidebar.radio[0].set_value(page); at.run()
    assert not at.exception, page
```

**切换纪律**：`ProcessLock` 是本机文件锁，不是分布式锁。两台机器各跑一份，
两边都会"成功"，同一个库会被两个进程同时写。所以：

1. 家里那台的任务要**删掉**（不是暂停——开机自启）
2. 再起云上的 cron
3. 连续 3 个交易日 `logs/paper/day_log.md` 每天有一行、`paper_check` 全绿，才算切完

**回滚**：把云上的 `day_log.md` 与家里那份逐日对照，任一天缺行就停掉 cron、把库换回来。

## 6. 换机器后的第一次取数

取数没有按出口 IP 记的日配额，也没有登录态：行情两段都打交易所自己的公开接口（沪市
云行情、深市报表），财务打巨潮。所以换机器的风险不是"新 IP 被限速/被拉黑"，而是"这个
IP 连不连得上那两个站、当天报表出全了没有"。

搬家后第一件事不是等 19:00，而是先证明取数通。两条都是只读命令，不带 `--write`：

```bash
.venv/bin/python -m data.sources.sse_daily --probe 600000            # 沪市云行情取一只，看字段
.venv/bin/python -m data.sources.exchange_day --day <最近交易日> --cache research/cache --compare
```

`--compare` 会把现场装配的结果与已落盘的证据逐列比一遍；非零差异先别切 19:00。

**财务那条线是另一个站**：`data.update_fin` 只走巨潮（`--source cninfo`），
不登录、不计配额。搬家后顺手跑一次
`.venv/bin/python -m data.update_fin --end-stat <最新报告期> --limit 5 --dry-run`
确认能拿到数即可。
