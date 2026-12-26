// Copyright https://aquantai.hongsu.top/

/// 复用的小部件：卡片、指标格、状态药丸、加载/报错外壳、净值折线。
///
/// 尽量少动样式抽象——四个页签都是同一张卡的变体，抽象过头反而看不出重点。
library;

import 'dart:math' as math;
import 'dart:ui' show FontFeature;

import 'package:flutter/material.dart';

import 'api.dart';
import 'format.dart';

const Color kUp = Color(0xFFE5484D);    // A 股习惯：涨红
const Color kDown = Color(0xFF30A46C);  // 跌绿
const Color kWarn = Color(0xFFF5A524);

/// 涨跌配色。0 或缺失走中性色，不要拿涨的颜色糊上去。
Color toneOf(num? value) {
  if (value == null || value == 0) return const Color(0xFF9AA4B2);
  return value > 0 ? kUp : kDown;
}

TextStyle mono(TextStyle base) =>
    base.copyWith(fontFeatures: const [FontFeature.tabularFigures()]);

class SectionCard extends StatelessWidget {
  const SectionCard({
    super.key,
    required this.title,
    required this.child,
    this.trailing,
    this.padding = const EdgeInsets.fromLTRB(16, 14, 16, 16),
  });

  final String title;
  final Widget child;
  final Widget? trailing;
  final EdgeInsets padding;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      decoration: BoxDecoration(
        color: theme.colorScheme.surfaceContainerLow,
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: theme.colorScheme.outlineVariant.withValues(alpha: 0.5)),
      ),
      child: Padding(
        padding: padding,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text(
                    title,
                    style: theme.textTheme.titleSmall?.copyWith(
                      fontWeight: FontWeight.w600,
                      color: theme.colorScheme.onSurfaceVariant,
                    ),
                  ),
                ),
                if (trailing != null) trailing!,
              ],
            ),
            const SizedBox(height: 10),
            child,
          ],
        ),
      ),
    );
  }
}

class StatTile extends StatelessWidget {
  const StatTile({
    super.key,
    required this.label,
    required this.value,
    this.sub,
    this.color,
    this.align = CrossAxisAlignment.start,
  });

  final String label;
  final String value;
  final String? sub;
  final Color? color;
  final CrossAxisAlignment align;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Column(
      crossAxisAlignment: align,
      mainAxisSize: MainAxisSize.min,
      children: [
        Text(label,
            style: theme.textTheme.labelSmall
                ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
        const SizedBox(height: 4),
        Text(
          value,
          style: mono(theme.textTheme.titleMedium ?? const TextStyle()).copyWith(
            color: color ?? theme.colorScheme.onSurface,
            fontWeight: FontWeight.w600,
          ),
        ),
        if (sub != null) ...[
          const SizedBox(height: 2),
          Text(sub!,
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
        ],
      ],
    );
  }
}

/// 一行 label / value，值右对齐——用在明细列表里对齐得好看
class KeyValue extends StatelessWidget {
  const KeyValue(this.label, this.value, {super.key, this.color, this.mono_ = true});

  final String label;
  final String value;
  final Color? color;
  final bool mono_;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final style = theme.textTheme.bodyMedium?.copyWith(color: color);
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 96,
            child: Text(label,
                style: theme.textTheme.bodySmall
                    ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
          ),
          Expanded(
            child: Text(value,
                style: mono_ ? mono(style ?? const TextStyle()) : style),
          ),
        ],
      ),
    );
  }
}

class Pill extends StatelessWidget {
  const Pill(this.text, {super.key, this.color, this.icon});

  final String text;
  final Color? color;
  final IconData? icon;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final tint = color ?? theme.colorScheme.primary;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      decoration: BoxDecoration(
        color: tint.withValues(alpha: 0.14),
        borderRadius: BorderRadius.circular(999),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (icon != null) ...[
            Icon(icon, size: 12, color: tint),
            const SizedBox(width: 4),
          ],
          Text(text, style: theme.textTheme.labelSmall?.copyWith(color: tint)),
        ],
      ),
    );
  }
}

/// 加载 / 报错 / 内容三层外壳。报错时把服务端原话和错误码一起显示，方便对日志。
class AsyncBody extends StatelessWidget {
  const AsyncBody({
    super.key,
    required this.loading,
    required this.error,
    required this.onRetry,
    required this.child,
  });

  final bool loading;
  final ApiException? error;
  final VoidCallback onRetry;
  final Widget child;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    if (error != null) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(error!.isAuth ? Icons.key_off : Icons.cloud_off,
                  size: 40, color: theme.colorScheme.error),
              const SizedBox(height: 12),
              Text(
                error!.isAuth ? 'token 不对' : '读不到数据',
                style: theme.textTheme.titleMedium,
              ),
              const SizedBox(height: 6),
              Text(
                error!.message,
                textAlign: TextAlign.center,
                style: theme.textTheme.bodySmall
                    ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
              ),
              const SizedBox(height: 4),
              Text(error!.code,
                  style: theme.textTheme.labelSmall
                      ?.copyWith(color: theme.colorScheme.outline)),
              const SizedBox(height: 16),
              FilledButton.tonal(onPressed: onRetry, child: const Text('重试')),
            ],
          ),
        ),
      );
    }
    if (loading) {
      return const Center(
        child: Padding(padding: EdgeInsets.all(32), child: CircularProgressIndicator()),
      );
    }
    return child;
  }
}

/// 净值折线：只有一条线 + 面积填充 + 最高/最低标注。
/// 不引图表库——一条收盘序列画不出第二种图。
class EquityChart extends StatelessWidget {
  const EquityChart({super.key, required this.values, this.height = 132});

  final List<double> values;
  final double height;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    if (values.length < 2) {
      return SizedBox(
        height: height,
        child: Center(
          child: Text('样本不足两天，画不出曲线',
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
        ),
      );
    }
    final rising = values.last >= values.first;
    final line = rising ? kUp : kDown;
    return SizedBox(
      height: height,
      child: CustomPaint(
        painter: _LinePainter(values: values, line: line),
        child: const SizedBox.expand(),
      ),
    );
  }
}

class _LinePainter extends CustomPainter {
  _LinePainter({required this.values, required this.line});

  final List<double> values;
  final Color line;

  @override
  void paint(Canvas canvas, Size size) {
    final maxValue = values.reduce(math.max);
    final minValue = values.reduce(math.min);
    final span = (maxValue - minValue) == 0 ? 1.0 : (maxValue - minValue);
    const pad = 6.0;
    double x(int i) => size.width * (i / (values.length - 1));
    double y(double v) => pad + (size.height - pad * 2) * (1 - (v - minValue) / span);

    final path = Path()..moveTo(x(0), y(values.first));
    for (var i = 1; i < values.length; i++) {
      path.lineTo(x(i), y(values[i]));
    }

    final fill = Path.from(path)
      ..lineTo(size.width, size.height)
      ..lineTo(0, size.height)
      ..close();
    canvas.drawPath(
      fill,
      Paint()
        ..shader = LinearGradient(
          begin: Alignment.topCenter,
          end: Alignment.bottomCenter,
          colors: [line.withValues(alpha: 0.28), line.withValues(alpha: 0.02)],
        ).createShader(Rect.fromLTWH(0, 0, size.width, size.height)),
    );
    canvas.drawPath(
      path,
      Paint()
        ..color = line
        ..style = PaintingStyle.stroke
        ..strokeWidth = 2
        ..strokeJoin = StrokeJoin.round,
    );
    // 最后一个点，标出"现在在哪"
    canvas.drawCircle(
      Offset(x(values.length - 1), y(values.last)),
      3.2,
      Paint()..color = line,
    );
  }

  @override
  bool shouldRepaint(_LinePainter old) => old.values != values || old.line != line;
}

/// 逐日回撤的柱状图。回撤只往下，所以画在基线下侧。
class DrawdownChart extends StatelessWidget {
  const DrawdownChart({super.key, required this.values, this.height = 72});

  final List<double> values;
  final double height;

  @override
  Widget build(BuildContext context) {
    if (values.length < 2) return const SizedBox.shrink();
    return SizedBox(
      height: height,
      child: CustomPaint(painter: _BarPainter(values), child: const SizedBox.expand()),
    );
  }
}

/// 回撤柱的高度（0..height）。抽成纯函数是为了能测：
/// 这里踩过坑——回撤值本身是负数（-5.48 表示回撤 5.48%），如果直接
/// `value / -worst` 得到的是**负数**，柱高全为负、被渲染时整批跳过，
/// 界面上就是一整块空白（曾经就是这样）。所以先取绝对值再归一。
List<double> drawdownBarHeights(List<double> values, double height) {
  if (values.isEmpty) return const [];
  final worst = values.reduce(math.min);
  final scale = worst == 0 ? 1.0 : -worst;
  final usable = math.max(height - 2, 0.0);
  return values.map((v) => (-v / scale) * usable).toList();
}

class _BarPainter extends CustomPainter {
  _BarPainter(this.values);

  final List<double> values;

  @override
  void paint(Canvas canvas, Size size) {
    final heights = drawdownBarHeights(values, size.height);
    final width = size.width / values.length;
    final paint = Paint()..color = kDown.withValues(alpha: 0.55);
    for (var i = 0; i < heights.length; i++) {
      final depth = heights[i];
      if (depth <= 0) continue;
      canvas.drawRect(
        Rect.fromLTWH(i * width, 0, math.max(width - 1, 1), depth),
        paint,
      );
    }
  }

  @override
  bool shouldRepaint(_BarPainter old) => old.values != values;
}

/// 进度条：影子比对 X/20 这类"还差多少"用
class ThinProgress extends StatelessWidget {
  const ThinProgress({super.key, required this.value, required this.total, this.color});

  final int value;
  final int total;
  final Color? color;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final ratio = total <= 0 ? 0.0 : (value / total).clamp(0.0, 1.0);
    return ClipRRect(
      borderRadius: BorderRadius.circular(999),
      child: LinearProgressIndicator(
        value: ratio,
        minHeight: 6,
        backgroundColor: theme.colorScheme.surfaceContainerHighest,
        valueColor: AlwaysStoppedAnimation(color ?? theme.colorScheme.primary),
      ),
    );
  }
}

/// 大字数字：净值页顶部用
class BigNumber extends StatelessWidget {
  const BigNumber({super.key, required this.text, this.color, this.size = 34});

  final String text;
  final Color? color;
  final double size;

  @override
  Widget build(BuildContext context) {
    return Text(
      text,
      style: mono(TextStyle(
        fontSize: size,
        fontWeight: FontWeight.w700,
        letterSpacing: -0.5,
        color: color,
      )),
    );
  }
}

String moneyOrDash(Object? value) => money(num_(value));

String pctOrDash(Object? value) => pct(num_(value));
