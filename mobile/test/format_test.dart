// Copyright https://aquantai.hongsu.top/

import 'package:aquant_mobile/format.dart';
import 'package:flutter_test/flutter_test.dart';

/// 只测格式化：这是"显示层唯一会说谎的地方"。
/// 重点不是分号对齐，而是**缺数据必须显示“—”而不是 0**。
void main() {
  test('千分位与两位小数', () {
    expect(money(68494.74), '68,494.74');
    expect(money(0), '0.00');
    expect(money(-3598.0), '-3,598.00');
    expect(money(1234567.891), '1,234,567.89');
  });

  test('缺失不补零', () {
    expect(money(null), '—');
    expect(pct(null), '—');
    expect(signedMoney(null), '—');
    expect(qty(null), '—');
    expect(day(null), '—');
  });

  test('正数带加号，负数带减号', () {
    expect(signedMoney(14.9), '+14.90');
    expect(signedMoney(-1196.1), '-1,196.10');
    expect(pct(36.9895), '+36.99%');
    expect(pct(-5.4768), '-5.48%');
    expect(pct(87.1, signed: false), '87.10%');
  });

  test('大数换单位但不改主数字', () {
    expect(compactMoney(68494.74), '6.85万');
    expect(compactMoney(123456789.0), '1.23亿');
    expect(compactMoney(null), '—');
  });

  test('时间戳只留到分钟', () {
    expect(stamp('2026-12-05T19:00:07+08:00'), '2026-12-05 19:00');
    expect(stamp(null), '—');
  });
}
