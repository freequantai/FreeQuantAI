// Copyright https://aquantai.hongsu.top/

/// 数字与日期的显示格式。
///
/// 规则只有一条：**缺数据就显示“—”**。接口在缺数据时给的是 `null` 并带原因，
/// 这里绝不用 0 顶上去——"没有"和"是零"在净值页上是两件事。
library;

String _group(String digits) {
  final buffer = StringBuffer();
  for (var i = 0; i < digits.length; i++) {
    if (i > 0 && (digits.length - i) % 3 == 0) buffer.write(',');
    buffer.write(digits[i]);
  }
  return buffer.toString();
}

/// 68,494.74
String money(num? value, {int decimals = 2}) {
  if (value == null) return '—';
  final sign = value < 0 ? '-' : '';
  final fixed = value.abs().toStringAsFixed(decimals);
  final parts = fixed.split('.');
  final head = _group(parts[0]);
  return parts.length > 1 ? '$sign$head.${parts[1]}' : '$sign$head';
}

/// +3,598.00 / -3,598.00
String signedMoney(num? value, {int decimals = 2}) {
  if (value == null) return '—';
  final text = money(value, decimals: decimals);
  return value > 0 ? '+$text' : text;
}

/// +36.99% / -4.99%
String pct(num? value, {int decimals = 2, bool signed = true}) {
  if (value == null) return '—';
  final text = '${value.abs().toStringAsFixed(decimals)}%';
  if (value < 0) return '-$text';
  return signed ? '+$text' : text;
}

/// 6.85万 / 1.23亿 —— 只在空间很小的地方用，主数字仍然原样显示
String compactMoney(num? value) {
  if (value == null) return '—';
  final abs = value.abs();
  if (abs >= 1e8) return '${(value / 1e8).toStringAsFixed(2)}亿';
  if (abs >= 1e4) return '${(value / 1e4).toStringAsFixed(2)}万';
  return money(value, decimals: 0);
}

/// 2600 —— 整数千分位
String qty(num? value) {
  if (value == null) return '—';
  return _group(value.round().abs().toString());
}

/// '2026-12-04'（接口已经是这个形状，这里只防 null）
String day(String? value) => value ?? '—';

/// 2026-12-05T19:00:07+08:00 → 2026-12-05 19:00
String stamp(String? value) {
  if (value == null || value.isEmpty) return '—';
  final text = value.replaceFirst('T', ' ');
  return text.length >= 16 ? text.substring(0, 16) : text;
}

/// 服务端给的是四舍五入到 4 位的百分比，展示用两位就够
String ratio(String? value) => value == null ? '—' : value;
