// Copyright https://aquantai.hongsu.top/

/// 报告：最近一份日报的日期、停更天数、以及几行关键结论。
///
/// 这一页最容易变成"假装有报告"的地方，所以停更就直说停更，不拿旧报告当今天的。
library;

import 'package:flutter/material.dart';

import '../api.dart';
import '../format.dart';
import '../widgets.dart';

class ReportsTab extends StatefulWidget {
  const ReportsTab({super.key, required this.api, required this.tick});

  final ApiClient api;
  final int tick;

  @override
  State<ReportsTab> createState() => _ReportsTabState();
}

class _ReportsTabState extends State<ReportsTab> {
  bool _loading = true;
  ApiException? _error;
  Map<String, dynamic>? _report;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(covariant ReportsTab old) {
    super.didUpdateWidget(old);
    if (old.tick != widget.tick || old.api.baseUrl != widget.api.baseUrl || old.api.token != widget.api.token) {
      _load();
    }
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final data = await widget.api.report();
      if (!mounted) return;
      setState(() {
        _report = data;
        _loading = false;
      });
    } on ApiException catch (error) {
      if (!mounted) return;
      setState(() {
        _error = error;
        _loading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return RefreshIndicator(
      onRefresh: _load,
      child: AsyncBody(
        loading: _loading,
        error: _error,
        onRetry: _load,
        child: _report == null ? const SizedBox.shrink() : _body(context),
      ),
    );
  }

  Widget _body(BuildContext context) {
    final theme = Theme.of(context);
    final data = _report!;
    final available = data['available'] == true;
    final stale = num_(data['stale_days']);
    final highlights = (data['highlights'] is List)
        ? (data['highlights'] as List).map((e) => e.toString()).toList()
        : <String>[];

    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
      children: [
        SectionCard(
          title: '最新日报',
          trailing: Pill(
            !available
                ? '没有'
                : (stale == null ? '—' : (stale > 3 ? '停更 ${stale.round()} 天' : '最新')),
            color: !available || (stale ?? 0) > 3 ? kWarn : kDown,
          ),
          child: !available
              ? Text('${data['reason'] ?? 'reports/daily 下没有日报'}',
                  style: theme.textTheme.bodySmall)
              : Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    KeyValue('日期', day(data['date'] as String?)),
                    KeyValue('文件', '${data['file'] ?? '—'}', mono_: false),
                    KeyValue('距今', stale == null ? '—' : '${stale.round()} 天'),
                    KeyValue('大小', '${data['size'] ?? '—'} 字节'),
                  ],
                ),
        ),

        if (available && (stale ?? 0) > 3)
          Container(
            margin: const EdgeInsets.only(bottom: 12),
            padding: const EdgeInsets.all(12),
            decoration: BoxDecoration(
              color: kWarn.withValues(alpha: 0.12),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(color: kWarn.withValues(alpha: 0.35)),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    const Icon(Icons.info_outline, size: 16, color: kWarn),
                    const SizedBox(width: 6),
                    Text('下面是 ${day(data['date'] as String?)} 的报告',
                        style: theme.textTheme.bodySmall?.copyWith(color: kWarn)),
                  ],
                ),
                const SizedBox(height: 6),
                Text(
                  '日报由桌面端的 daily_report 生成，写进 reports/daily/。'
                  '本机没有把它接进定时任务，所以停在 ${day(data['date'] as String?)}——'
                  '这一页只如实显示接口能读到的最后一份，不拿旧报告冒充今天的。',
                  style: theme.textTheme.labelSmall
                      ?.copyWith(color: theme.colorScheme.onSurfaceVariant, height: 1.5),
                ),
              ],
            ),
          ),

        SectionCard(
          title: '关键结论（原文摘录）',
          child: highlights.isEmpty
              ? Text('这份报告里没有匹配到关键行',
                  style: theme.textTheme.bodySmall
                      ?.copyWith(color: theme.colorScheme.onSurfaceVariant))
              : Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    for (final line in highlights)
                      Padding(
                        padding: const EdgeInsets.symmetric(vertical: 4),
                        child: Text(
                          _strip(line),
                          style: theme.textTheme.bodySmall?.copyWith(height: 1.5),
                        ),
                      ),
                  ],
                ),
        ),

        SectionCard(
          title: '说明',
          child: Text(
            '手机端只读：报告不能在这里生成，也不会在这里改。'
            '要补最新的日报，在桌面端跑 tools/paper_day.py 之后由 core/daily_report.py 生成。',
            style: theme.textTheme.labelSmall
                ?.copyWith(color: theme.colorScheme.onSurfaceVariant, height: 1.5),
          ),
        ),
      ],
    );
  }

  /// 报告是 markdown，这里只去掉最外层的列表符号与粗体标记，不做渲染
  String _strip(String line) {
    var text = line.trim();
    while (text.startsWith('- ') || text.startsWith('* ')) {
      text = text.substring(2);
    }
    if (text.startsWith('# ')) text = text.substring(2);
    final bold = RegExp(r'\*\*(.+?)\*\*');
    return text.replaceAllMapped(bold, (match) => match.group(1) ?? '');
  }
}
