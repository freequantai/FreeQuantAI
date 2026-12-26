<!-- Copyright https://aquantai.hongsu.top/ -->

# AQuantAI 手机端（Android）交付说明

> 统一数据入口：`https://aquantai.hongsu.top/`。App 默认连接该入口；下文的本地地址与 Tailscale 地址仅作内网调试路径保留。

这是一份**只读**的手机客户端：桌面端仍然只有一个写者（`paper_step`，19:30 窗口），
手机只负责“看清楚现在是什么状态”，不提供任何下单、改参、改账的入口。

```
Android App (Flutter)  ──HTTP+token──>  tools/mobile_api.py (Starlette)
                                              │  file:…?mode=ro + PRAGMA query_only
                                              ▼
                                       data_store/aquant.db（真实账本）
```

两条链路必须分清：

| 组件 | 位置 | 作用 | 能不能写 |
|---|---|---|---|
| `tools/mobile_api.py` | 桌面/服务器 | 把账本读成 JSON | 不能（双重只读） |
| `mobile/` | 手机 | 五个页签展示（总览 / 计划 / 持仓 / 运行 / 报告）；计划页带调仓日闹钟（本地排期，不联网） | 不能（没有写接口） |

## 一、接口

全部是 `GET`，鉴权用 `X-Auth-Token: <token>` 或 `Authorization: Bearer <token>`。

| 路径 | 返回什么 |
|---|---|
| `/api/health` | `{"ok":true}`，**免鉴权**，给 App 做连接测试 |
| `/api/summary` | 账户、最新净值、当日涨跌、峰值与当前回撤、仓位、数据截止日 |
| `/api/positions` | 持仓（含名称，来自服务库 `universe.parquet`；取不到名称时为 `null`，不影响其它字段） |
| `/api/equity?days=120` | 净值序列 + **逐日回撤**（每天用当时的峰值作分母，不是拿最新峰值套历史） |
| `/api/trades?limit=30` | 最近成交 |
| `/api/orders?state=pending` | 委托与未成交原因（`pending` / `all`） |
| `/api/watchlist?limit=10` | 最新交易日的名次前 N |
| `/api/status` | 19:00 数据链、影子比对、纸面盘最后一行、账本文件与备份 |
| `/api/report` | 最近一份日报的元数据与摘要；**停更会照实说**（`stale_days`） |
| `/api/plan` | 调仓计划：还有几个交易日、这天卖什么（带名次/持有天数依据）、买什么（带整手预算）、持仓建议、钱够不够；**算法与桌面端「模拟交易」页首同一份**（`core/rebalance_plan.build`） |

统一信封：成功 `{"data":…, "meta":{"read_only":true, …}}`；失败 `{"error":{"code","message"}}`。

错误码：

| 码 | 含义 |
|---|---|
| `MOBILE-401` | 没带 token / token 不对 |
| `MOBILE-400` | 参数不合法（例如 `days` 不是整数） |
| `MOBILE-404` | 路径不存在 |
| `MOBILE-405` | 非 GET 请求（这个接口不接受任何写方法） |
| `MOBILE-503` | 账本打不开（缺失或被占用）；`/api/plan` 另有一种：接口进程没带 `config.yaml`，那时**照实 503**，不拿默认参数凑一张表 |

### `/api/plan` 的三条约定

1. **一处口径**：日历、卖出、候选、整手预算全部调 `core/rebalance_plan.build()`，与桌面端
   「模拟交易」页首那张卡是**同一份代码**。接口只做两件事——从库里凑入参、把算不出来的地方
   写进 `notes` / `missing`。手机上不重算任何规则，两边因此不会各说一套。
2. **每一行都带理由**。卖出行的 `reason` 来自 `holding_advice.advise()`（例：
   “名次 1229 越过 120（缓冲区），卖单在下一个调仓日挂出”）；买入行的 `why` 来自 8.2 的整手预算，
   预算顺利时它本来就该是空串，App 这时补一句“按 8.2 的整手预算”，不编理由。
3. **算不出来就说算不出来**：没有 `config.yaml` → 503 并写明原因；日历读不到 →
   `trading_days_left = -1`、`next_day = null`、`missing` 里写“交易日历”，而 `day` 仍是锚点日，
   该卖的照旧列出来。删掉缓存目录也不会得到一张“看起来正常”的空表。

金额统一截到分（`18.67 × 600` 的浮点尾巴留在服务端）；`rule` 带回 9 个策略数（20/120/30/6/8.2 的上下限等）
方便对照；`disclaimer` 与桌面端共用 `core.rebalance_plan.DISCLAIMER` 这一个常量。

## 二、起服务（桌面端）

```powershell
# 生成一次 token（写进 data_store/mobile_token.txt，别提交到仓库）
python -c "import secrets;print(secrets.token_urlsafe(32))" > data_store/mobile_token.txt

# 起接口：始终只监听 127.0.0.1；公网入口 https://aquantai.hongsu.top/ 由反代转发到这里
.\py.cmd tools\mobile_api.py --port 8788 --token-file data_store\mobile_token.txt

# 仅内网调试：让 Tailscale 自己把端口接到 tailnet 上（不需要管理员，也不碰局域网）
& "C:\Program Files\Tailscale\tailscale.exe" serve --bg --http=8788 http://127.0.0.1:8788
& "C:\Program Files\Tailscale\tailscale.exe" serve status
```

- 没有 token 时进程**拒绝启动**（退出码 2）。这个接口后面是持仓与净值，不做匿名模式。
- 监听非 `127.0.0.1` 时会打印一条提醒：确认是组网而不是把端口摊到公网。
- 访问审计写在 `logs/mobile_api.jsonl`，**不记 token**（日志经常被复制粘贴出去）。

### 装成常驻任务（推荐，已装好）

```powershell
.\py.cmd tools\mobile_api_task.py install    # 建并启用任务 AQuantAIMobileAPI
.\py.cmd tools\mobile_api_task.py verify     # 只读核对任务设置
.\py.cmd tools\mobile_api_task.py remove     # 删任务（不影响已在跑的进程）
```

- 启动器 `tools/mobile_api_scheduled.cmd`（纯 ASCII + CRLF，避免 GBK 控制台吃字符），
  日志 `data_store/logs/mobile-api.log`
- 触发方式：登录时启动一次 + 每 60 秒重复；`IgnoreNew`（已有实例就忽略）、无执行时限、
  不受电池限制、`LeastPrivilege`
- **实测自动拉起**：09:10:27 杀掉整个 python 进程树 → 09:11:15 端口自己回来（新 PID），
  日志里只有两条 `starting` 头，说明每分钟的重复触发没有叠出多余实例
- 限制：用的是 `InteractiveToken`，**注销后不跑**（和 :8000 / :8001 / :8502 三个常驻服务一致）。
  电脑休眠或关机时手机自然连不上，这是预期行为，不是故障

### 为什么用 `tailscale serve` 而不是 `--host 0.0.0.0`

实测过两条路，选了后者：

| | `--host 0.0.0.0` | `tailscale serve` |
|---|---|---|
| python 监听面 | 所有网卡（含 WLAN） | 只有 `127.0.0.1` |
| 防火墙 | Tailscale 网卡是 **Private** 类别，现有 python 放行规则只覆盖 Public，**必须提权加规则** | 流量由 Tailscale 服务（SYSTEM）接，**不用动防火墙** |
| 访问地址 | `http://100.x.y.z:8788` | `http://<机器名>.<tailnet>.ts.net:8788` |

两个必须知道的副作用：

1. **只有 MagicDNS 名能用，IP 会 404**。`serve` 按 Host 路由，`http://100.92.229.3:8788/api/health`
   返回 404；`http://piano.tail0200e3.ts.net:8788/api/health` 才通（桌面端已实测 200 + 真实数据）。
2. **审计日志里的来源地址全变成 `127.0.0.1`**。`_audit()` 记的是 `request.client.host`，
   经过 `serve` 代理后远端地址就丢了。单人用可以接受；哪天要按来源审计，得换回直连 + 防火墙规则。

关掉转发：`tailscale serve --http=8788 off`。

## 三、装到手机

1. 安装 APK 后默认连接统一入口 `https://aquantai.hongsu.top/`，无需在手机上安装 Tailscale。
2. 首次打开点右上角“连接”，填入与桌面端 `data_store/mobile_token.txt` 相同的 token 即可。
3. 若走内网调试，再按上一节启动 Tailscale 转发，把 APK 入口覆盖为 MagicDNS 地址。
4. App 右上角的“连接”按钮可以随时改地址和 token，不用重装（**只对本次运行有效**，重启回落到 APK 里烧的地址）。

> 模拟器里访问 `.ts.net` 会报 `NET-000 No address associated with hostname`：模拟器的
> DNS 走宿主机 NAT 解析器，绕过了 Windows 的 MagicDNS 规则。真机上 Tailscale 自带 VPN DNS，
> 不受这个限制 —— 但这也意味着**模拟器验不了 tailnet 这条路**，只能真机验。

> 默认入口是 HTTPS，不需要明文流量。`AndroidManifest.xml` 里的
> `usesCleartextTraffic="true"` 只保留给内网 HTTP 调试路径；如果不再使用本地明文调试，可关掉。

## 四、构建 APK

```powershell
# 默认：统一数据入口 https://aquantai.hongsu.top/
.\mobile\build_apk.ps1

# 仅内网调试时才覆盖入口
.\mobile\build_apk.ps1 http://piano.tail0200e3.ts.net:8788
```

产物：`mobile\build\app\outputs\flutter-apk\app-release.apk`（当前 **46.3 MB**，含 arm/arm64/x86_64 三个 ABI）。

工具链（本机实测版本）：

| 组件 | 版本/位置 |
|---|---|
| Flutter / Dart | 3.50.2 / 3.14.2，`D:\tools\flutter-sdk\flutter` |
| JDK | 21.0.12.1+1（`ReVa\jdk-21.0.12.1+1`） |
| Android SDK | `D:\tools\android-sdk`：platform 36、build-tools 36.0.0、platform-tools 37.0.3 |
| NDK | 28.2.13676358（r28c）——**Flutter 3.50 强制要求**，见下 |
| Gradle / AGP / Kotlin | 9.5.0 / 9.3.1 / 2.4.20 |

依赖与镜像（都写进脚本或 gradle 配置里了，换机器照抄即可）：

- gradle wrapper → `mirrors.huaweicloud.com`（官方 0.32 MB/s，镜像 2.35 MB/s）
- maven → 阿里云 `google`/`public` 优先，`google()`/`mavenCentral()` 兜底
- Flutter 引擎构件 → `FLUTTER_STORAGE_BASE_URL=https://storage.flutter-io.cn`
  （`storage.googleapis.com/download.flutter.io` 在这条线上会被 reset）

## 五、验证记录（模拟器实测，2026-12-05）

AVD：`aquant33`（android-33 / default / x86_64，1080×2340 @440dpi，2 GB RAM，WHPX 加速），
`emulator-check accel` 报 `WHPX(10.0.26200) is installed and usable`，冷启动约 70 秒。

截图在 `logs/shots/`：`01_overview`、`02_holdings`、`03_runtime`、`04_reports`。

界面数字与库里的数**逐个对得上**（同一个 `aquant.db`，2026-12-04 收盘）：

| 项 | App 显示 | 接口/库 |
|---|---|---|
| 总资产 | 68,494.74 | 68,494.74 |
| 当日 | −3,598.00（−4.99%） | −3,598.00 / −4.9908% |
| 累计 | +36.99% | +36.9895% |
| 交易日 / 天数 | 2026-12-04 / 229 天 | 同 |
| 峰值 / 当前回撤 | 72,463.44 / −5.48% | 同 |
| 最深回撤 | −13.61% | 2026-11-26 那次 |
| 持仓 | 6 只，市值 5.97 万 | 59,660 |
| 影子比对 | 6/20 | 6 个不同交易日 |
| 日报 | 当时：停更 339 天（2025-12-31）；**当天下午修好生成链，现读 2026-12-04** | 同（`stale_days=2`，就是周末两天） |

### 计划页实测（2026-12-06，模拟器 + 真实账本）

同一条 `/api/plan`、同一个 `aquant.db`（净值日与名次表都是 2026-12-04）：

| 项 | App 显示 | 接口原值 |
|---|---|---|
| 还有几个交易日 | 还剩 12 个交易日 | `trading_days_left = 12`（`calendar_days = 4109` 个交易日） |
| 锚点 / 估算日期 | 2026-12-04 → 约 2026-12-22 | `day = 2026-12-04`、`next_day = 2026-12-22` |
| 计划卖出 | 2 只，回款 2.09 万 | 300698 600 股 @18.670 ≈ 11,202（名次 1229）＋301390 300 股 @32.400 ≈ 9,720（名次 1691）；`proceeds = 20922.00` |
| 买入空位 | 2 个，候选 2 只 | `slots = 2`；000096 1,700 股 @6.490 ≈ 11,033、605177 700 股 @15.940 ≈ 11,158 |
| 可动用 | 2.98 万（现金 8,835） | `available = 29756.74` = `cash 8834.74` + `proceeds` |
| 钱够不够 | 够 | `need = 22191.00`、`shortfall = 0.00` |
| 持仓建议 | 4 只（1 只候选内 + 3 只无行情） | 300419 名次 6 ≤ 40；另三只当天不在股票池，按 7.7 等满 30 日 |

截图（模拟器 1080×2340）：`logs/shots/012_plan_top.png`（页首 + 卖出与理由）、
`013_plan_buys.png`（买入与 8.2 预算、持仓建议）、`014_plan_money.png`（钱够不够 + 说明 + 免责句）。

**真机复核（2026-12-06 11:10，荣耀 X50，5G + Tailscale）**：重装后五个页签齐全，
「计划」页读数与上表逐项一致（12 个交易日、2 卖 2 买、可动用 29,756.74、够），
截图 `logs/shots/015_phone_plan_top.png`、`016_phone_plan_money.png`。

配色只是把引擎自己的五档建议分开：异常 / 查数据 → 橙，含“卖出” → 跌绿，候选内 → 绿，替补 → 紫，
其余 → 灰（`_adviceColor`）。**手机上不做二次判断，也不写“建议买入”这类话**——表里的每一行
都是引擎的结论加引擎自己的理由。

### 调仓日提醒实测（2026-12-06，模拟器 Android 13 / API 33）

需求原话是"调仓日前一天就开始通知，连续两天通知"。落地成**两条系统闹钟**：
`next_day` 前一天 20:00、当天 08:30（手机本地时间）。时刻由 Dart 算（`mobile/lib/reminder.dart`），
排期与投递在原生（`Reminder.kt`，`AlarmManager.setAlarmClock` + `ReminderReceiver`）。

| 检查项 | 证据 |
|---|---|
| 开关打开 → 要通知权限 | 系统弹 "Allow AQuantAI to send you notifications?"，允许后卡片上"通知权限没开"那行自动消失 |
| 卡片显示的两条 | 前一天 `12-21 20:00` / 当天 `12-22 08:30`，读数直取原生里挂着的排期，不在 Dart 侧重算 |
| 系统里真的挂着 | `dumpsys alarm`：两条 `RTC_WAKEUP window=0 exactAllowReason=permission`，`triggerTime` = `2026-12-21 20:00:00.000` / `2026-12-22 08:30:00.000` |
| 通知长什么样 | `dumpsys notification`：`id=2201 channel=rebalance importance=4 category=alarm`；通知栏 "AQuantAI / 调仓日提醒（测试）" |
| 重启后还在 | `adb reboot` 后两条闹钟由 `BootReceiver` 按 SharedPreferences 复原，时刻一模一样 |
| 缺权限会说 | 没有精确闹钟权限时卡片写"会晚几分钟到十几分钟"并提供入口；被电池优化管着时也单列一行 |

截图：`logs/shots/017_reminder_off.png`（关着 + 两条缺权限提示）、`018_reminder_on.png`（两条时刻）、
`019_reminder_permission.png`（系统权限弹窗）、`020_reminder_notification.png`（通知栏）。

**只排"还没到"的那条**：把过去的时刻设进 AlarmManager 会立刻触发，等于一打开开关就收到一条"明天是调仓日"。
两条都过去就一条不排，卡片上分行说清是"今天就是调仓日"、"接口没给 next_day"、还是"有阵没打开 App"。

**日期是估的**：`next_day` 是 `core/rebalance_plan.next_day_estimate` 按工作日数出来的，节假日会差一天。
所以文案里写"（约）"，并且前后各响一次——正好盖住估早一天的情况。

**真机复核（2026-12-06 13:33，荣耀 X50 / Android 15 / SDK 35）**

| 检查项 | 证据 |
|---|---|
| 覆盖安装 | `adb install -r` → `Success`，账号与设置都在；这次是**无线调试**装的（USB 那条路坏了，见下） |
| 计划页读数 | 还有 12 个交易日、约 2026-12-22，MagicDNS 通路正常 |
| 打开开关 → 权限 | 系统弹「是否允许“AQuantAI”发送通知?」→ 始终允许；`POST_NOTIFICATIONS: granted=true (USER_SET)` |
| 卡片两条 | 前一天 `12-21 20:00` / 当天 `12-22 08:30` |
| 系统里挂着 | `RTC_WAKEUP window=0 exactAllowReason=allow-listed` 两条，`Next wake from idle` 就是 12-21 那条 |
| 该报的才报 | 精确闹钟被这个 ROM 直接放行、App 本来就在 `deviceidle` 白名单里，所以两行警告都没出现——卡片只报真实缺的那条 |
| 到点真响 | **没验**，要等 12-21 20:00；不改系统时间作假（会打乱手机时间与账本对齐） |

截图：`logs/shots/021_phone_reminder_off.png`（关着 + 缺通知权限）、`022_phone_permission.png`（系统弹窗）、
`023_phone_reminder_on.png`（开关打开 + 两条时刻 + 无警告）。

**USB 装不上时改走无线调试**（这次就是这么装的）：

```powershell
adb mdns services                 # 看手机的局域网 IP 与两个端口（配对 / 连接）
# 手机上：开发者选项 → 无线调试 → 使用配对码配对设备（屏幕上的 IP:端口不一定可用）
adb pair 192.168.3.23:41363 <6 位配对码>
adb connect 192.168.3.23:41059
adb -s 192.168.3.23:41059 install -r mobile\build\app\outputs\flutter-apk\app-release.apk
```

### 真机实测（2026-12-06，荣耀 X50）

设备：`ALI-AN00` / 荣耀 X50，**Android 15（SDK 35）/ arm64-v8a**，走 **5G + Tailscale**（不在同一个 Wi-Fi）。

装机与验证步骤（全部实测过）：

```powershell
$d = "APLMUT4104003354"   # adb 序列号
adb -s $d install -r D:\tools\_dl\tailscale-android-1.106.4.apk
adb -s $d install -r D:\tools\_dl\AQuantAI-app-release.apk
# 关掉 ROM 的后台清理（否则锁屏会把 VPN 掐掉）
adb -s $d shell "dumpsys deviceidle whitelist +com.tailscale.ipn"
adb -s $d shell "dumpsys deviceidle whitelist +cn.aquant.mobile"
```

结果：

- `tailscale status` 两台都在：`piano 100.92.229.3 windows` / `x50 100.90.240.91 android`
- 手机 `ping piano.tail0200e3.ts.net` → `100.92.229.3`，**MagicDNS 在真机上正常**（模拟器做不到这点）
- 手机 `curl http://piano.tail0200e3.ts.net:8788/api/health` → `{"ok":true,...}`（跨网 5G）
- 四个页签数字与桌面端一致；日报那里当时显示 **停更 340 天**（比模拟器那天多了一天，正常）。
  「计划」页当初还没加，后来 11:10 重装补验过，见上一节。日报的**生成**当天下午才修好
  （原来没有任何一条链在写它，见规格 20.9.11），修完 `/api/report` 读的是 2026-12-04、
  `stale_days = 2`——这两天是周末，不是停更。
- 截图：`logs/shots/08_phone_overview.png`、`09_phone_holdings.png`、`010_phone_runtime.png`、`011_phone_reports.png`

装的时候撞到的一个前提：手机默认只以「充电 + 自带 `Honor Suite` 虚拟光驱」形态出现，
adb 和 MTP 都读不到。要在 **设置 → 关于手机 → 连点版本号 7 次 → 开发人员选项 → USB 调试** 打开，
并把通知栏的 USB 用途切成「传输文件」，才会出现 `APLMUT4104003354 device`。

## 六、排错清单（都是这次真踩到的）

| 现象 | 原因 | 处理 |
|---|---|---|
| `Android sdkmanager did not install NDK 28.2.13676358` | Flutter 3.50 的 `forceNdkDownload()` **无条件**要求 NDK，没有开关 | 装 NDK r28c 到 `<sdk>/ndk/28.2.13676358`（见 `logs/_sdk_install.py`） |
| `Package ndk not found. Package 28.2… not found.` | `sdkmanager.bat --install "ndk;28.2…"` 的 `;` 被当成参数分隔符 | 不用 sdkmanager，直接下官方 zip |
| `android sdk install ndk@…` 什么都不做 | 新 CLI 要先 `android init` | 同上 |
| `avdmanager: "emulator" package must be installed!` | 手装 SDK 只有 `source.properties`，已装版本读成 `unknown` | 手写 AVD（`logs/_avd_manual.py`），不经过 avdmanager |
| `Could not GET …download.flutter.io/…pom > Connection reset` | 引擎 maven 构件被墙 | `FLUTTER_STORAGE_BASE_URL=https://storage.flutter-io.cn` |
| `.ps1` 报“字符串缺少终止符” | PowerShell 5.1 按 GBK 读无 BOM 的 UTF-8，中文字节吃掉后面的引号 | 带中文的 `.ps1` 必须存 UTF-8 **带 BOM**（`logs/_fix_ps1_bom.ps1`） |
| `flutter build` 被一句 `sdkmanager is deprecated` 打断 | `$ErrorActionPreference="Stop"` + `2>&1` 把 warning 当成终止错误 | 调用段降成 `Continue`，只看退出码 |
| zip 下完却判“损坏” | 仓库索引里的 `Content-Length` 会过期 | 判据只认 `zipfile.testzip()`（`logs/_dl_fetch.py`） |
| `adb devices` 只有模拟器，PC 上只多出 `Honor Suite` 光盘 | 手机停在「充电 + 虚拟光驱」形态，USB 调试没开 | 开发者选项里开 USB 调试，USB 用途切「传输文件」 |
| `Invoke-RestMethod` 取回来的中文全是乱码 | 响应头没有 `charset`，Windows PowerShell 5.1 默认按 ISO-8859-1 解码 | 接口统一返回 `application/json; charset=utf-8`（`tools/mobile_api.py` 里的 `Json` 类），客户端再看也不会乱 |
| 直接调 `mobile_api.plan(con, paths)` 报 `cannot convert dictionary update sequence` | 直连的 `sqlite3.connect` 没设 `row_factory`，`one()` / `rows()` 拿回的是 tuple | 先 `con.row_factory = sqlite3.Row`，与 `read_only()` 打开时一致 |
| 改完 `tools/mobile_api.py` 重启任务却没生效 | `Stop-ScheduledTask` 不会杀掉已经脱离的监听进程 | 先按 PID 杀 `LocalAddress -eq '127.0.0.1'` 且 `:8788` 的属主再 `Start-ScheduledTask`；**别按端口盲杀**，tailscaled 也在 8788 上听 tailnet 地址 |
| `tools/mobile_api.py` 开头多出一个 `\ufeff` | PowerShell 5.1 的 `Set-Content -Encoding utf8` **总是**写 BOM | 改 `.py` 用编辑器或 `[IO.File]::WriteAllText`；已写进去的用 Python 读出来再 `lstrip('\ufeff')` 存回 |
| `adb devices` 一直是 `offline`，`reconnect` / `kill-server` 都救不回来 | 手机侧的 USB 会话卡死（这次是插着线时重开过 USB 调试），主机把自己那份 adb 服务重启一百次也没用 | 物理拔插一次，或在通知栏把 USB 用途从「传输文件」切成「仅充电」再切回来，让 USB 重新枚举；换了主机密钥后手机会再弹一次「允许 USB 调试」 |
| `adb install` 报 `INSTALL_FAILED_ABORTED: User rejected permissions` | 屏幕熄着，荣耀的「安全模式提醒 → 允许本次安装 → 按压指纹」三连没人应答 | 先 `adb shell input keyevent KEYCODE_WAKEUP` 和 `adb shell svc power stayon true`，再装，然后按手机提示点「允许本次安装」并验指纹 |
| `adb devices` 只有模拟器，但设备管理器里 `ADB Interface` 一切正常（`WINUSB`、无错误码、MTP 也在） | 这个接口被 `winusb.inf` 的 `USB\MS_COMP_WINUSB → WINUSB.NT` 段接走了，而**这一段不写 `DeviceInterfaceGUIDs`**；同一份 INF 里 `USB\Class_ff&SubClass_42&Prot_01 → ADB.NT` 那一段才写 `{F72FE0D4-…}`。adb 按 GUID 枚举，于是静默跳过，`ADB_TRACE=usb` 只有一行 `Initializing libadbusbconnection` | 把这个接口改绑到 ADB 段：设备管理器 → 该节点（显示为 `WinUsb Device`）→ 更新驱动 → 浏览 → 从列表选 → 厂商 `WinUsb Device` 下选 **`ADB Device`** → 下一步。或跑 `logs/_fix_adb_usb.ps1`（管理员，把两个 GUID 直接写进 `Device Parameters` 再重启设备节点）。**脚本这条路 2026-12-06 实测通过**：写完 `DeviceClasses\{F72FE0D4-…}` 下立刻出现 `MI_02` 记录，`adb devices` 列出 `APLMUT4104003354 device`；注意此时 `InfSection` 仍是 `WINUSB.NT`，所以判据是 GUID 与接口记录，不是 InfSection。`kill-server`、换端口、`ADB_LIBUSB=0`、杀 adb 进程都无效 |
| 插着线，但设备列表里连 `ADB Interface` 都没有，`MI_02` 变成了 `HDB Interface` | 手机的 **USB 调试被关掉**了：荣耀这时暴露的是自家 HDB（HiSuite 协议）+ MTP + 虚拟光驱，`Class_ff&SubClass_42&Prot_01` 一个都没有，此时改驱动没有意义 | 手机 `开发人员选项 → USB 调试` 打开、USB 用途选「传输文件」。打开后接口会重新出现（可能换到 `MI_02` 或 `MI_03`），再跑一次 `logs/_fix_adb_usb.ps1`——脚本已改成按接口类别找，不写死 `MI_02` |
| `adb pair` 报 `protocol fault (couldn't read status message): No error` | 用了 Tailscale 地址（`100.90.240.91:41509`），配对服务只在手机那条 Wi-Fi 网段上应答 | `adb mdns services` 取局域网 IP 与端口（本次 `192.168.3.23:41363`），`adb pair` 一次就 `Successfully paired`；连接用 mdns 里的 `_adb-tls-connect` 端口（`41059`） |
| App 报 `请求超时 / NET-000`，但 `tailscale status` 两边都 `Online`、tx/rx 还在涨 | 两端 DERP 中继路径假死（本次桌面侧 DERP 延迟全部 1.16 s，`tailscale ping x50` 回 `no reply`） | 桌面端 `tailscale down` → `tailscale up`，再 `tailscale ping x50`；本次恢复后是 `pong … via DERP(hkg) in 750–810ms`，App 重开即读到数 |
| App 显示 `连不上 http://piano.tail0200e3.ts.net:8788（No address associated with hostname）NET-000` | 这台手机**没装 Tailscale 或没登录**：MagicDNS 名在普通网络里解析不出来，而 APK 里烧的就是这个名字 | 装 `tailscale-android`（`D:\tools\_dl\tailscale-android-1.106.4.apk`）并登录同一个 tailnet，回 App 点「重试」。`adb shell pm list packages tailscale` 为空就是这条 |
| 同一台电脑接了**第二台**同型号手机，`adb devices` 又空了 | `DeviceInterfaceGUIDs` 是写在**设备实例**（`MI_02\<端口路径>`）上的，换一台手机就是另一个实例、另一份注册表 | 对这台再跑一次 `logs/_fix_adb_usb.ps1`（2026-12-06 就踩到：换了一台同叫 `ALI-AN00` 的荣耀 X50，序列号从 `APLMUT4104003354` 变 `APLMUT4104012931`，接口又变回 `WinUsb Device`）。第一台那份 GUID 仍留着，插回来不用再修 |
| 「报告」页一直是一个旧日期，`/api/report` 也照实说停更 339 天 | **没有任何一条链在写日报**：唯一写入点 `_task_daily_report` 挂在 `main.py --schedule` 那套调度上，而每天在跑的是 `paper_day → paper_step`。两种状态在日志上都长成"成功" | 写入放进 `paper_step`（19:30，本来就握着写者锁），收尾补最近 5 个交易日缺的，另加 `--reports` 手动补；日报失败只留一行日志、不改当日退出码。见规格 20.9.11 |
| 调仓日提醒开着，一条时刻都没显示 | 三种互不相同的原因：通知权限没给（13+）、精确闹钟没给（14+ 默认不给）、或两天的时刻都已经过去 | 卡片按行点出是哪一条并给"去开"入口（权限被拒会自动再送一次系统设置页）；`next_day` 为 `null` 时压根不排 |
| `dumpsys alarm` 里搜不到 `aquant` | 开关是关的，或者装完还没打开过 App（`next_day` 是打开后才拿到的） | 先把开关打开再看。注意 `dumpsys alarm` 只能证明"挂上了"，证明不了"到点一定响"——那是电池策略的事 |
| 手机重启后提醒没了 | `RECEIVE_BOOT_COMPLETED` 没声明 / `BootReceiver` 不在 manifest 里（AlarmManager 只认 PendingIntent，重启后系统里那两条就没了） | 两条都已在 `AndroidManifest.xml` 里；验证办法就是 `adb reboot` 后重看 `dumpsys alarm`（本次实测两条都回来了） |

## 七、已知限制（照实说）

1. **已在一台真机上跑通**（荣耀 X50 / Android 15 / 5G + Tailscale，见第五节真机实测），
   但只在这一台、这一个 ROM 上验过；其他机型（尤其续航策略激进的）可能还要额外加白名单。
   **模拟器验不了 tailnet 这条路**，因为它解析不了 `.ts.net`。
2. **日报的生成链 2026-12-06 修好了**（`tools/paper_step.py`，见规格 20.9.11）：原来
   唯一的写入点挂在 `main.py --schedule` 那套调度上，而每天在跑的是 `paper_day → paper_step`，
   于是最新一份停在 2025-12-31。现在每天 19:30 那天写完顺手写一份，收尾再补最近 5 个
   交易日里缺的，另有 `--reports` 手动补。**但 2026 年那 200 多个交易日的历史日报不补**：
   渲染器的持仓与成本不是 as-of 的，补出来会是一份"日期旧、内容新"的文件，比空着更糟。
   「报告」页只如实展示接口读到的最后一份，`stale_days` 照实给。
3. **账本没有自动备份**：“运行”页会直接标出来。
4. release APK 目前用 **debug 签名**（Flutter 模板默认）：够自己装，不能上架；要上架得配自己的 keystore。
5. APK 46 MB 是因为打进了三个 ABI；只给自己手机用可以加 `--split-per-abi` 或 `--target-platform android-arm64` 压到 ~20 MB。
6. 常驻服务已装成计划任务 `AQuantAIMobileAPI`（登录自启 + 分钟级自愈），但**注销后不跑**；
   另外 `tailscale serve` 的转发配置是持久的，重启后不用重新注册。
7. **“计划”页已在真机上验过**（2026-12-06 11:10，荣耀 X50 / 5G + Tailscale，见第五节末尾）；
   但那次是本机 USB 装着、桌面端刚在 11:08 重启过 Tailscale 之后。**手机能不能读到数，取决于 tailnet 这条路**：
   本次就撞到两边都显示 `Online`、数据通路却是死的（`tailscale ping` 回 `no reply`），
   修法是桌面端 `tailscale down` → `up`。App 那个时候显示的是「读不到数据 / 请求超时」，不是旧数字。
8. `/api/plan` 冷启动要读一次 `prices.parquet` 建交易日历（约 0.3 秒，之后按文件 mtime 缓存 10 分钟）；
   每天 19:00 行情入库后第一次打开会稍慢，这是预期，不是卡死。
9. **调仓日提醒只在"打开过 App"之后才准**：两条时刻来自 `/api/plan` 的 `next_day`，App 不打开就不更新；
   连着两个周期不开，第二个周期的两条不会自己排上，下次打开才补。它也**只响一次**，不是循环闹铃
   （循环要前台服务 + 音频焦点）。默认是**关**的，装完不主动弹权限、不主动响。
   已在模拟器（Android 13）与真机（荣耀 X50 / Android 15）上验到"两条闹钟确实挂在系统里"：
   权限弹窗、两条时刻、测试通知、重启后复原（模拟器）都过了。**"到点真响"还没验**——要等 12-21 20:00，
   改系统时间能提前触发但会把手机时间搞乱，不做。换别的 ROM（续航策略更激进的）可能还要额外加白名单，
   卡片里那个"电池优化"入口就是为这个留的。
