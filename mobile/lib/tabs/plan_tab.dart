// Copyright https://aquantai.hongsu.top/

/// 调仓计划：下一个调仓日会发生什么——卖什么、买什么、每行为什么。
///
/// 内容和桌面端「模拟交易」页首那张卡是同一份：接口 `/api/plan` 直接跑
/// `core/rebalance_plan.build()`，客户端**不重算任何一个数**——股数、预算、名次、
/// 卖出理由全都原样显示。在这里重算一次，第二天就会和桌面端对不上，而对不上的那一份
/// 没人会去核对。
///
/// 页面上没有"建议关注""预计补涨"这类话：这套策略只有调仓日的买卖与不动，
/// 多写一个档位就是没有回测过的一条路。
library;

import 'package:flutter/material.dart';

import '../api.dart';
import '../format.dart';
import '../reminder.dart';
import '../widgets.dart';

class PlanTab extends StatefulWidget {
  const PlanTab({super.key, required this.api, required this.tick});

  final ApiClient api;
  final int tick;

  @override
  State<PlanTab> createState() => _PlanTabState();
}

class _PlanTabState extends State<PlanTab> with WidgetsBindingObserver {
  bool _loading = true;
  ApiException? _error;
  Map<String, dynamic>? _plan;

  /// 原生那边的排期现状。`supported == false` 时整张卡只说一句"这台设备排不了"。
  ReminderStatus _reminder = ReminderStatus.unsupported;
  bool _reminderReady = false;
  bool _reminderBusy = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _load();
    _loadReminder();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  /// 从系统设置页回来（或刚点了权限弹窗）就重读一次——权限只能由用户在那边改，
  /// 改完这里不刷新的话，卡片会一直写着"没开"。
  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed && _reminderReady) {
      _loadReminder();
    }
  }

  @override
  void didUpdateWidget(covariant PlanTab old) {
    super.didUpdateWidget(old);
    if (old.tick != widget.tick ||
        old.api.baseUrl != widget.api.baseUrl ||
        old.api.token != widget.api.token) {
      _load();
    }
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final data = await widget.api.plan();
      if (!mounted) return;
      setState(() {
        _plan = data;
        _loading = false;
      });
      // 计划拿到了才有 next_day，才有得可排。失败时不重排——一次网络抖不应该
      // 把已经排好的两条闹钟删掉。
      if (_reminderReady) await _syncReminder();
    } on ApiException catch (error) {
      if (!mounted) return;
      setState(() {
        _error = error;
        _loading = false;
      });
    }
  }

  // --------------------------------------------------------------- 调仓日提醒

  Future<void> _loadReminder() async {
    final status = await const ReminderBridge().status();
    if (!mounted) return;
    setState(() {
      _reminder = status;
      _reminderReady = true;
    });
    if (status.enabled && _plan != null) await _syncReminder();
  }

  /// 按最新的 `next_day` 重排。开关状态以原生里存的那份为准，这里不会顺手把它改掉。
  Future<void> _syncReminder() async {
    final plan = _plan;
    if (plan == null) return;
    final slots = rebalanceSlots(nextDay: _nextDay(plan), now: DateTime.now());
    final status =
        await const ReminderBridge().sync(enabled: _reminder.enabled, slots: slots);
    if (!mounted) return;
    setState(() => _reminder = status);
  }

  Future<void> _toggleReminder(bool value) async {
    setState(() => _reminderBusy = true);
    var status = await const ReminderBridge().setEnabled(value);
    // 打开时顺手要一次通知权限：13 起不给，排上了也什么都看不到。
    if (value && !status.canNotify) {
      await const ReminderBridge().requestNotificationPermission();
      await Future<void>.delayed(const Duration(milliseconds: 500));
      status = await const ReminderBridge().status();
    }
    if (!mounted) return;
    setState(() {
      _reminder = status;
      _reminderBusy = false;
    });
    if (status.enabled) await _syncReminder();
  }

  /// 权限弹窗点了"不允许"、或系统已经不再弹，就只能把人送到设置页。
  Future<void> _fixNotify() async {
    await const ReminderBridge().requestNotificationPermission();
    await Future<void>.delayed(const Duration(milliseconds: 800));
    final status = await const ReminderBridge().status();
    if (!mounted) return;
    setState(() => _reminder = status);
    if (!status.canNotify) await const ReminderBridge().openNotificationSettings();
  }

  /// 接口给的是"按工作日估"的日期，解析失败就当没有——不拿今天顶上。
  DateTime? _nextDay(Map<String, dynamic> plan) {
    final raw = plan['next_day'];
    if (raw is! String || raw.isEmpty) return null;
    return DateTime.tryParse(raw);
  }

  @override
  Widget build(BuildContext context) {
    return RefreshIndicator(
      onRefresh: _load,
      child: AsyncBody(
        loading: _loading,
        error: _error,
        onRetry: _load,
        child: _plan == null ? const SizedBox.shrink() : _body(context),
      ),
    );
  }

  Widget _body(BuildContext context) {
    final plan = _plan!;
    final rule = sub(plan['rule']) ?? const <String, dynamic>{};
    final left = (plan['trading_days_left'] as num?)?.toInt() ?? -1;

    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
      children: [
        _headerCard(context, plan, rule, left),
        _reminderCard(context, plan, left),
        if (plan['missing'] != null) _banner(context, plan),
        _sellsCard(context, plan),
        _buysCard(context, plan, rule),
        _keepsCard(context, plan),
        _moneyCard(context, plan),
        _notesCard(context, plan),
      ],
    );
  }

  // ------------------------------------------------------------------ 页首

  Widget _headerCard(BuildContext context, Map<String, dynamic> plan,
      Map<String, dynamic> rule, int left) {
    final theme = Theme.of(context);
    final slotColor = left == 0 ? kWarn : theme.colorScheme.primary;
    return SectionCard(
      title: '调仓计划',
      trailing: Pill(_whenText(plan, left),
          color: slotColor, icon: left == 0 ? Icons.bolt : Icons.schedule),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            '${rule['rebalance_days'] ?? '—'} 个交易日调一次仓 / 名次越过 '
            '${rule['sell_rank'] ?? '—'} 或持有满 ${rule['time_stop_days'] ?? '—'} 日卖出 / '
            '每只按 总资产 ÷ ${rule['n_hold'] ?? '—'} 下单。只复述规则，不预测行情。',
            style: theme.textTheme.labelSmall
                ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
          ),
          const SizedBox(height: 12),
          Row(
            children: [
              Expanded(
                child: StatTile(
                  label: '计划卖出',
                  value: '${listOf(plan['sells']).length} 只',
                  sub: '回款 ${compactMoney(num_(plan['proceeds']))}',
                ),
              ),
              Expanded(
                child: StatTile(
                  label: '买入空位',
                  value: '${plan['slots'] ?? '—'} 个',
                  sub: '候选 ${listOf(plan['candidates']).length} 只',
                ),
              ),
              Expanded(
                child: StatTile(
                  label: '可动用',
                  value: compactMoney(num_(plan['available'])),
                  sub: '现金 ${compactMoney(num_(plan['cash']))}',
                ),
              ),
            ],
          ),
          const SizedBox(height: 10),
          Text(
            _anchorText(plan, left),
            style: theme.textTheme.labelSmall
                ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
          ),
        ],
      ),
    );
  }

  String _whenText(Map<String, dynamic> plan, int left) {
    if (left < 0) return '算不出来';
    if (left == 0) return '就是今天';
    return '还有 $left 个交易日';
  }

  /// 日期只是给人排期用的估算，所以永远和"还有几个交易日"一起出现。
  String _anchorText(Map<String, dynamic> plan, int left) {
    if (left < 0) {
      return '交易日历读不出来（行情缓存里没有日期），"还有几天"说不准；下面只剩账本上的事实。';
    }
    if (left == 0) {
      return '锚点 ${day(plan['day'] as String?)}：这一天卖单与买单都在开盘时挂出，成交情况看「持仓」页的未成交。';
    }
    final estimate = plan['next_day'] as String?;
    return '锚点 ${day(plan['day'] as String?)}（净值日与行情末日里较晚的那天）'
        '${estimate == null ? '' : '，约 $estimate——日期按工作日估的，未来交易日还没进缓存，准的是上面那个交易日数'}。';
  }

  // ------------------------------------------------------------------ 提醒

  /// 提醒卡只说两件事：排了哪两条（原生那边实际存着的），以及差哪一条权限。
  /// 时刻不在这里现算——现算的表格和系统里真正挂着的那两条一旦对不上，这张卡就成了误导。
  Widget _reminderCard(BuildContext context, Map<String, dynamic> plan, int left) {
    final theme = Theme.of(context);
    final hint = theme.textTheme.labelSmall
        ?.copyWith(color: theme.colorScheme.onSurfaceVariant);
    return SectionCard(
      title: '调仓日提醒',
      trailing: Switch(
        value: _reminder.enabled,
        onChanged: (!_reminder.supported || _reminderBusy)
            ? null
            : (value) => _toggleReminder(value),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (!_reminder.supported)
            Text('这台设备没有通知通道（测试环境或桌面端），提醒排不了。', style: hint)
          else if (!_reminder.enabled)
            Text(
              '开关关着：现在没有任何提醒。打开后会排在"调仓日前一天 '
              '${clock(kEveHour, kEveMinute)}"和"当天 ${clock(kDayHour, kDayMinute)}"各一条。',
              style: hint,
            )
          else if (_reminder.items.isEmpty)
            Text(_emptyText(plan, left), style: hint)
          else
            for (final slot in _reminder.items) _slotRow(context, slot),
          if (_reminder.supported) ...[
            const SizedBox(height: 6),
            Text(
              '时间按手机本地时间。每次打开 App 都会按最新的 next_day 重排；'
              '日期是接口按工作日估的，节假日可能差一天，所以前后各响一次。',
              style: hint,
            ),
            ..._warnings(context),
            Align(
              alignment: Alignment.centerRight,
              child: TextButton.icon(
                onPressed: () => const ReminderBridge().sendTest(),
                icon: const Icon(Icons.notifications_active_outlined, size: 16),
                label: const Text('发一条测试通知'),
                style: TextButton.styleFrom(
                  visualDensity: VisualDensity.compact,
                  padding: const EdgeInsets.symmetric(horizontal: 8),
                ),
              ),
            ),
          ],
        ],
      ),
    );
  }

  Widget _slotRow(BuildContext context, ReminderSlot slot) {
    final theme = Theme.of(context);
    final label = switch (slot.id) {
      kEveId => '前一天',
      kDayId => '当天',
      _ => '提醒',
    };
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 2),
      child: Row(
        children: [
          SizedBox(
            width: 50,
            child: Text(label,
                style: theme.textTheme.labelSmall
                    ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
          ),
          Text(monthDayHm(slot.at),
              style: mono(theme.textTheme.bodyMedium ?? const TextStyle())),
          const SizedBox(width: 8),
          Expanded(
            child: Text(slot.title,
                style: theme.textTheme.labelSmall
                    ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
                overflow: TextOverflow.ellipsis),
          ),
        ],
      ),
    );
  }

  /// 开着开关却一条都没排上，三种原因，各说各的，不合并成一句"暂无"。
  String _emptyText(Map<String, dynamic> plan, int left) {
    if (left == 0) {
      return '今天就是调仓日：这个周期的两条已经过去了，账本推进到下个调仓日会自动重排。';
    }
    if (_nextDay(plan) == null) {
      return '接口没给 next_day（交易日历读不出来），所以一条都没排——不拿今天顶上。';
    }
    return '两条时间都已经过去（有一阵没打开 App 了）：现在打开就会按最新日期重排。';
  }

  List<Widget> _warnings(BuildContext context) {
    final theme = Theme.of(context);
    final out = <Widget>[];

    Widget row(String text, Future<void> Function() onTap) {
      return Padding(
        padding: const EdgeInsets.only(top: 6),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Padding(
              padding: EdgeInsets.only(top: 2),
              child: Icon(Icons.report_gmailerrorred, size: 15, color: kWarn),
            ),
            const SizedBox(width: 6),
            Expanded(
              child: Text(text,
                  style: theme.textTheme.labelSmall?.copyWith(color: kWarn)),
            ),
            TextButton(
              onPressed: onTap,
              style: TextButton.styleFrom(
                visualDensity: VisualDensity.compact,
                minimumSize: Size.zero,
                padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                tapTargetSize: MaterialTapTargetSize.shrinkWrap,
              ),
              child: const Text('去开'),
            ),
          ],
        ),
      );
    }

    if (!_reminder.canNotify) {
      out.add(row('通知权限没开：排上了也不会显示。', _fixNotify));
    }
    if (!_reminder.canExact) {
      out.add(row(
        '没有精确闹钟权限：这两条会晚几分钟到十几分钟。',
        () => const ReminderBridge().openExactAlarmSettings(),
      ));
    }
    if (_reminder.batteryOptimized) {
      out.add(row(
        '电池优化还在管这个 App：国产 ROM 可能把闹钟压掉。',
        () => const ReminderBridge().openBatterySettings(),
      ));
    }
    return out;
  }

  Widget _banner(BuildContext context, Map<String, dynamic> plan) {
    final theme = Theme.of(context);
    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: kWarn.withValues(alpha: 0.12),
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: kWarn.withValues(alpha: 0.35)),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Icon(Icons.report_gmailerrorred, size: 18, color: kWarn),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              '${plan['missing']} 缺一项，下面的表就有一半是算不出来的。这里不拿 0 或"今天"顶上。',
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
            ),
          ),
        ],
      ),
    );
  }

  // ------------------------------------------------------------------ 卖出

  Widget _sellsCard(BuildContext context, Map<String, dynamic> plan) {
    final theme = Theme.of(context);
    final sells = listOf(plan['sells']);
    return SectionCard(
      title: '这天卖出 ${sells.length} 只',
      child: sells.isEmpty
          ? Text('没有卖出：持仓全在候选内或替补区，也没有满时间止损的票。',
              style: theme.textTheme.bodySmall)
          : Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                for (final row in sells) _sellRow(context, row),
              ],
            ),
    );
  }

  Widget _sellRow(BuildContext context, Map<String, dynamic> row) {
    final theme = Theme.of(context);
    final reason = (row['reason'] as String?)?.trim();
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 7),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text('${row['name'] ?? '（缺名称）'}　${row['code']}',
                        style: theme.textTheme.bodyMedium
                            ?.copyWith(fontWeight: FontWeight.w600)),
                    const SizedBox(height: 2),
                    Text(
                      '${row['advice'] ?? ''}　${_sellTiming(row)}',
                      style: theme.textTheme.labelSmall
                          ?.copyWith(color: kDown, fontWeight: FontWeight.w600),
                    ),
                  ],
                ),
              ),
              Column(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  Text('${qty(num_(row['sell_qty']))} 股',
                      style: mono(theme.textTheme.bodyMedium ?? const TextStyle())),
                  const SizedBox(height: 2),
                  Text(
                    '@ ${money(num_(row['price']), decimals: 3)}　≈ ${money(num_(row['amount']), decimals: 0)}',
                    style: theme.textTheme.labelSmall
                        ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
                  ),
                ],
              ),
            ],
          ),
          if (reason != null && reason.isNotEmpty) ...[
            const SizedBox(height: 4),
            Text(reason,
                style: theme.textTheme.labelSmall
                    ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
          ],
        ],
      ),
    );
  }

  /// 已经挂出去的卖单明天开盘就成交；其余要等到调仓日才挂。
  String _sellTiming(Map<String, dynamic> row) =>
      row['advice'] == '明日卖出' ? '明日开盘' : '调仓日开盘';

  // ------------------------------------------------------------------ 买入

  Widget _buysCard(BuildContext context, Map<String, dynamic> plan,
      Map<String, dynamic> rule) {
    final theme = Theme.of(context);
    final slots = (plan['slots'] as num?)?.toInt() ?? 0;
    final buys = listOf(plan['candidates']);
    return SectionCard(
      title: '这天买入（空位 $slots 个）',
      child: slots <= 0
          ? Text('没有空位：持仓加上已经挂出的买单，已经到上限 ${rule['max_holdings'] ?? '—'} 只。',
              style: theme.textTheme.bodySmall)
          : buys.isEmpty
              ? Text('没有候选：名次表是空的，或者候选里的票都已经持有 / 挂着买单。',
                  style: theme.textTheme.bodySmall)
              : Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    for (final row in buys) _buyRow(context, row),
                  ],
                ),
    );
  }

  Widget _buyRow(BuildContext context, Map<String, dynamic> row) {
    final theme = Theme.of(context);
    // 预算按 8.2 走通时接口给空串——那句"按整手预算"是桌面端的兜底话术，这里照旧。
    final why = (row['why'] as String?)?.trim();
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 7),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              SizedBox(
                width: 30,
                child: Text('${row['rank'] ?? '—'}',
                    style: mono(theme.textTheme.bodyMedium ?? const TextStyle())
                        .copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text('${row['name'] ?? '（缺名称）'}　${row['code']}',
                        style: theme.textTheme.bodyMedium
                            ?.copyWith(fontWeight: FontWeight.w600)),
                    const SizedBox(height: 2),
                    Text('${row['round'] ?? ''}　@ ${money(num_(row['price']), decimals: 3)}',
                        style: theme.textTheme.labelSmall
                            ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                  ],
                ),
              ),
              Column(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  Text('${qty(num_(row['qty']))} 股',
                      style: mono(theme.textTheme.bodyMedium ?? const TextStyle())),
                  const SizedBox(height: 2),
                  Text('≈ ${money(num_(row['amount']), decimals: 0)}',
                      style: theme.textTheme.labelSmall
                          ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                ],
              ),
            ],
          ),
          const SizedBox(height: 4),
          Text(why == null || why.isEmpty ? '按 8.2 的整手预算' : why,
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
        ],
      ),
    );
  }

  // ------------------------------------------------------------------ 持有

  Widget _keepsCard(BuildContext context, Map<String, dynamic> plan) {
    final theme = Theme.of(context);
    final keeps = listOf(plan['keeps']);
    return SectionCard(
      title: '持仓建议 ${keeps.length} 只',
      child: keeps.isEmpty
          ? Text('空仓：没有要留的票。', style: theme.textTheme.bodySmall)
          : Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                for (final row in keeps) _keepRow(context, row),
              ],
            ),
    );
  }

  Widget _keepRow(BuildContext context, Map<String, dynamic> row) {
    final theme = Theme.of(context);
    final reason = '${row['reason'] ?? ''}';
    // 有名次的票，依据里已经写了"名次 6 ≤ 40"；再摆一个名次标签就是同一件事说两遍。
    final showRank = row['rank'] != null && row['rank'] != 0 && !reason.startsWith('名次');
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 6),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(
                child: Text(
                  '${row['name'] ?? '（缺名称）'}　${row['code']}',
                  style: theme.textTheme.bodySmall?.copyWith(fontWeight: FontWeight.w600),
                  overflow: TextOverflow.ellipsis,
                ),
              ),
              if (showRank)
                Padding(
                  padding: const EdgeInsets.only(right: 6),
                  child: Text('名次 ${row['rank']}',
                      style: theme.textTheme.labelSmall
                          ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                ),
              Pill('${row['advice'] ?? '—'}',
                  color: _adviceColor('${row['advice'] ?? ''}')),
            ],
          ),
          const SizedBox(height: 3),
          Text(reason,
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
        ],
      ),
    );
  }

  /// 五档建议的配色：卖出与异常要显眼，持有各档只要区分得开。
  Color _adviceColor(String advice) {
    if (advice.startsWith('异常')) return kWarn;
    if (advice.startsWith('查数据')) return kWarn;
    if (advice.contains('卖出')) return kDown;
    if (advice.contains('候选内')) return const Color(0xFF30A46C);
    if (advice.contains('替补')) return const Color(0xFF6E56CF);
    return const Color(0xFF9AA4B2);
  }

  // ------------------------------------------------------------------ 资金

  Widget _moneyCard(BuildContext context, Map<String, dynamic> plan) {
    final shortfall = num_(plan['shortfall']) ?? 0;
    return SectionCard(
      title: '钱够不够',
      trailing: shortfall > 0 ? const Pill('差一截', color: kWarn) : null,
      child: Column(
        children: [
          KeyValue('可用现金', money(num_(plan['cash']))),
          KeyValue('卖出回款（估）', money(num_(plan['proceeds']))),
          KeyValue('可动用', money(num_(plan['available']))),
          KeyValue('买入需求（估）', money(num_(plan['need']))),
          if (shortfall > 0)
            KeyValue('差额', money(shortfall), color: kWarn)
          else
            KeyValue('差额', '够'),
        ],
      ),
    );
  }

  // ------------------------------------------------------------------ 说明

  Widget _notesCard(BuildContext context, Map<String, dynamic> plan) {
    final theme = Theme.of(context);
    final raw = plan['notes'];
    // 服务端那句"按**最近收盘价**估"是给桌面端（Streamlit 渲染 markdown）写的；
    // 这里是纯文本，星号留着就变成一串看得见的符号。
    final lines = raw is List
        ? raw.map((e) => '$e'.replaceAll('**', '')).toList()
        : const <String>[];
    final disclaimer = plan['disclaimer'] as String?;
    return SectionCard(
      title: '说明（每一条都要看）',
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          for (final line in lines)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 3),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('· ',
                      style: theme.textTheme.labelSmall
                          ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                  Expanded(
                    child: Text(line,
                        style: theme.textTheme.labelSmall
                            ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                  ),
                ],
              ),
            ),
          if (disclaimer != null) ...[
            const SizedBox(height: 8),
            Text(disclaimer,
                style: theme.textTheme.labelSmall?.copyWith(
                    color: theme.colorScheme.onSurface, fontWeight: FontWeight.w600)),
          ],
        ],
      ),
    );
  }
}
