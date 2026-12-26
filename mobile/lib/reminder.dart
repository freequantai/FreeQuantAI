// Copyright https://aquantai.hongsu.top/

/// 调仓日提醒：把「下一个调仓日」换算成两条系统通知的时刻，并交给原生闹钟去排。
///
/// 为什么是两条：需求就是"前一天开始通知，连续两天"。两条也顺手盖住了一件事——
/// `next_day` 是**按工作日估**的（交易日历只到行情末日，节假日它不知道），差一天很常见，
/// 前一天晚上 + 当天早上连着提醒，就算估歪了一天也总有一条落在真正的调仓日上。
///
/// 为什么不在这里判断"今天是不是调仓日"：那是服务端的事（`trading_days_left`）。
/// 这里只做一件事——把一个日期换成两个时刻；换不出来的（没有 `next_day`）就一条都不排，
/// 不拿"今天"顶上。
library;

import 'dart:convert';

import 'package:flutter/services.dart';

/// 前一天晚上的钟点：19:30 那条链路刚跑完，这一天的计划是齐的。
const int kEveHour = 20;
const int kEveMinute = 0;

/// 当天早上的钟点：9:30 开盘之前。
const int kDayHour = 8;
const int kDayMinute = 30;

/// 两条通知的固定 id：重排时覆盖同一条，不会堆出两串旧提醒。
const int kEveId = 1001;
const int kDayId = 1002;

String _two(int value) => value.toString().padLeft(2, '0');

/// `20:00`
String clock(int hour, int minute) => '${_two(hour)}:${_two(minute)}';

/// `2026-12-22`
String ymd(DateTime at) => '${at.year}-${_two(at.month)}-${_two(at.day)}';

/// `12-21 20:00`
String monthDayHm(DateTime at) =>
    '${_two(at.month)}-${_two(at.day)} ${_two(at.hour)}:${_two(at.minute)}';

class ReminderSlot {
  const ReminderSlot({
    required this.id,
    required this.at,
    required this.title,
    required this.body,
  });

  final int id;
  final DateTime at;
  final String title;
  final String body;

  Map<String, Object> toJson() => {
        'id': id,
        'at': at.millisecondsSinceEpoch,
        'title': title,
        'body': body,
      };
}

/// 两条通知的时刻表。已经过去的那条不排——排上去会立刻触发一次，等于一打开 App 就
/// 收到"明天是调仓日"，说不清是提醒还是误报。
List<ReminderSlot> rebalanceSlots({
  required DateTime? nextDay,
  required DateTime now,
}) {
  if (nextDay == null) return const [];
  final day = DateTime(nextDay.year, nextDay.month, nextDay.day);
  // 用 DateTime(y, m, d - 1) 而不是减 24 小时：d = 1 时它会自动退到上个月最后一天，
  // 也不怕夏令时（国内没有，但这个函数不该依赖这一点）。
  final eve = DateTime(day.year, day.month, day.day - 1, kEveHour, kEveMinute);
  final morning = DateTime(day.year, day.month, day.day, kDayHour, kDayMinute);

  final slots = <ReminderSlot>[];
  if (eve.isAfter(now)) {
    slots.add(ReminderSlot(
      id: kEveId,
      at: eve,
      title: '明天是调仓日（约）',
      body: '${ymd(day)} 是估算的调仓日。打开 App 看这天卖什么、买什么；'
          '日期按交易日历估，节假日可能差一天。',
    ));
  }
  if (morning.isAfter(now)) {
    slots.add(ReminderSlot(
      id: kDayId,
      at: morning,
      title: '今天是调仓日（约）',
      body: '${ymd(day)}：卖单与买单在开盘时挂出，成交情况看「持仓」页的未成交。',
    ));
  }
  return slots;
}

/// 原生那边的一张现状表。`supported == false` 表示这台设备上没有这条通道
/// （比如 `flutter test`、或桌面端跑 Flutter），界面照实说"不支持"，不假装排上了。
class ReminderStatus {
  const ReminderStatus({
    this.supported = false,
    this.enabled = false,
    this.canNotify = false,
    this.canExact = false,
    this.batteryOptimized = false,
    this.items = const [],
  });

  final bool supported;
  final bool enabled;
  final bool canNotify;
  final bool canExact;
  final bool batteryOptimized;
  final List<ReminderSlot> items;

  static const ReminderStatus unsupported = ReminderStatus();

  /// 三条都满足才叫"会准时响"；差一条都要在界面上写出来是哪一条。
  bool get healthy => canNotify && canExact && !batteryOptimized;

  factory ReminderStatus.fromMap(Map<String, dynamic> raw) {
    final items = <ReminderSlot>[];
    final list = raw['items'];
    if (list is List) {
      for (final row in list) {
        if (row is! Map) continue;
        final at = row['at'];
        if (at is! num) continue;
        items.add(ReminderSlot(
          id: (row['id'] as num?)?.toInt() ?? 0,
          at: DateTime.fromMillisecondsSinceEpoch(at.toInt()),
          title: '${row['title'] ?? ''}',
          body: '${row['body'] ?? ''}',
        ));
      }
    }
    return ReminderStatus(
      supported: true,
      enabled: raw['enabled'] == true,
      canNotify: raw['canNotify'] == true,
      canExact: raw['canExact'] == true,
      batteryOptimized: raw['batteryOptimized'] == true,
      items: items,
    );
  }
}

/// MethodChannel 的薄壳：每条方法都把 `MissingPluginException` / `PlatformException`
/// 吞成 `null`，界面据此显示"这台设备排不了"。异常不该让计划页整块白掉。
class ReminderBridge {
  const ReminderBridge();

  static const MethodChannel _channel = MethodChannel('cn.aquant.mobile/reminder');

  Future<Map<String, dynamic>?> _invoke(String method, [Map<String, Object?>? args]) async {
    try {
      final raw = await _channel.invokeMethod<Map<Object?, Object?>>(method, args);
      if (raw == null) return null;
      return raw.map((key, value) => MapEntry('$key', value));
    } on MissingPluginException {
      return null;
    } on PlatformException {
      return null;
    }
  }

  Future<ReminderStatus> status() async {
    final raw = await _invoke('status');
    return raw == null ? ReminderStatus.unsupported : ReminderStatus.fromMap(raw);
  }

  Future<ReminderStatus> sync({
    required bool enabled,
    required List<ReminderSlot> slots,
  }) async {
    final raw = await _invoke('sync', {
      'enabled': enabled,
      'items': jsonEncode(slots.map((slot) => slot.toJson()).toList()),
    });
    return raw == null ? ReminderStatus.unsupported : ReminderStatus.fromMap(raw);
  }

  Future<ReminderStatus> setEnabled(bool enabled) async {
    final raw = await _invoke('setEnabled', {'enabled': enabled});
    return raw == null ? ReminderStatus.unsupported : ReminderStatus.fromMap(raw);
  }

  Future<void> requestNotificationPermission() => _invoke('requestNotificationPermission');

  Future<void> openNotificationSettings() => _invoke('openNotificationSettings');

  Future<void> openExactAlarmSettings() => _invoke('openExactAlarmSettings');

  Future<void> openBatterySettings() => _invoke('openBatterySettings');

  Future<void> sendTest() => _invoke('test', {
        'title': '调仓日提醒（测试）',
        'body': '能收到这条，说明通知权限和通道都通了；真正那两条按计划页显示的时间响。',
      });
}
