// Copyright https://aquantai.hongsu.top/

/// 调仓日提醒的时刻表：两条、按日期算、过去的不排。
///
/// 这些用例不碰 MethodChannel（`flutter test` 里没有原生那一侧），只钉住"哪两个时刻"
/// 和"文案里那个日期"——排期出错时最先崩的就是这两件事。
library;

import 'package:flutter_test/flutter_test.dart';

import 'package:aquant_mobile/reminder.dart';

void main() {
  test('调仓日前一天 20:00 与当天 08:30 各一条，按时间先后', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2026, 12, 22),
      now: DateTime(2026, 12, 18, 9),
    );

    expect(slots.length, 2);
    expect(slots[0].id, kEveId);
    expect(slots[0].at, DateTime(2026, 12, 21, 20, 0));
    expect(slots[1].id, kDayId);
    expect(slots[1].at, DateTime(2026, 12, 22, 8, 30));
    expect(slots[0].at.isBefore(slots[1].at), isTrue);
  });

  test('前一天晚上那条过去了就只排当天那条', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2026, 12, 22),
      now: DateTime(2026, 12, 21, 21),
    );

    expect(slots.map((s) => s.id), [kDayId]);
  });

  test('当天早上开盘前只剩当天那条', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2026, 12, 22),
      now: DateTime(2026, 12, 22, 8),
    );

    expect(slots.map((s) => s.id), [kDayId]);
    expect(slots.single.at, DateTime(2026, 12, 22, 8, 30));
  });

  test('两条都过去了就一条都不排——不排成"立刻触发"', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2026, 12, 22),
      now: DateTime(2026, 12, 22, 9, 30),
    );

    expect(slots, isEmpty);
  });

  test('没有 next_day 就一条都不排，不拿今天顶上', () {
    expect(rebalanceSlots(nextDay: null, now: DateTime(2026, 12, 18)), isEmpty);
  });

  test('跨月那天不会算成"12 月 0 日"', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2027, 1, 1),
      now: DateTime(2026, 12, 28),
    );

    expect(slots.first.at, DateTime(2026, 12, 31, 20, 0));
    expect(slots.last.at, DateTime(2027, 1, 1, 8, 30));
  });

  test('文案里带着那个日期，并且写明是估的', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2026, 12, 22),
      now: DateTime(2026, 12, 18),
    );

    for (final slot in slots) {
      expect(slot.body, contains('2026-12-22'));
      expect(slot.title, contains('约'));
    }
    expect(slots.first.title, contains('明天'));
    expect(slots.last.title, contains('今天'));
  });

  test('交给原生的时刻是毫秒时间戳，来回不丢精度', () {
    final slots = rebalanceSlots(
      nextDay: DateTime(2026, 12, 22),
      now: DateTime(2026, 12, 18),
    );

    for (final slot in slots) {
      final raw = slot.toJson()['at'];
      expect(raw, isA<int>());
      expect(DateTime.fromMillisecondsSinceEpoch(raw as int), slot.at);
    }
  });

  test('状态表里缺字段时按"没有"算，不按"有"算', () {
    final status = ReminderStatus.fromMap(const {'items': []});

    expect(status.supported, isTrue);
    expect(status.enabled, isFalse);
    expect(status.canNotify, isFalse);
    expect(status.healthy, isFalse);
  });

  test('三条都满足才算 healthy', () {
    final status = ReminderStatus.fromMap(const {
      'enabled': true,
      'canNotify': true,
      'canExact': true,
      'batteryOptimized': false,
      'items': [],
    });

    expect(status.healthy, isTrue);
  });

  test('时刻与日期的写法', () {
    expect(clock(8, 5), '08:05');
    expect(clock(20, 0), '20:00');
    expect(monthDayHm(DateTime(2026, 1, 2, 8, 30)), '01-02 08:30');
    expect(ymd(DateTime(2026, 12, 22)), '2026-12-22');
  });
}
