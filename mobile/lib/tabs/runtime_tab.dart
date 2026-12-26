// Copyright https://aquantai.hongsu.top/

/// 运行：纸面盘最后一行、账本文件与备份。
///
/// 这一页的用处是回答"今天的数是怎么来的"——所以每条都要带上时间与原文，
/// 不看"看起来正常"，看它自己说了什么。
library;

import 'package:flutter/material.dart';

import '../api.dart';
import '../format.dart';
import '../widgets.dart';

class RuntimeTab extends StatefulWidget {
  const RuntimeTab({super.key, required this.api, required this.tick});

  final ApiClient api;
  final int tick;

  @override
  State<RuntimeTab> createState() => _RuntimeTabState();
}

class _RuntimeTabState extends State<RuntimeTab> {
  bool _loading = true;
  ApiException? _error;
  Map<String, dynamic>? _status;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(covariant RuntimeTab old) {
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
      final data = await widget.api.status();
      if (!mounted) return;
      setState(() {
        _status = data;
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
        child: _status == null ? const SizedBox.shrink() : _body(context),
      ),
    );
  }

  Widget _body(BuildContext context) {
    final theme = Theme.of(context);
    final data = _status!;
    final paper = sub(data['paper_day']) ?? const <String, dynamic>{};
    final database = sub(data['database']) ?? const <String, dynamic>{};
    final reports = sub(data['reports']) ?? const <String, dynamic>{};

    final backups = (num_(database['auto_backups']) ?? 0).round();
    final paperOk = paper['result'] == '成功';
    final reportStale = num_(reports['stale_days']);

    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
      children: [
        SectionCard(
          title: '纸面盘最后一行',
          trailing: Pill(paperOk ? '${paper['result'] ?? ''}' : '${paper['result'] ?? '无记录'}',
              color: paperOk ? kDown : kWarn),
          child: paper['available'] != true
              ? Text('还没有日志', style: theme.textTheme.bodySmall)
              : Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    KeyValue('运行日', day(paper['ran_on'] as String?)),
                    const SizedBox(height: 4),
                    Text('${paper['note'] ?? ''}', style: theme.textTheme.bodySmall),
                  ],
                ),
        ),

        SectionCard(
          title: '账本文件',
          trailing: backups == 0 ? const Pill('无自动备份', color: kWarn) : Pill('$backups 份备份'),
          child: Column(
            children: [
              KeyValue('路径', '${database['path'] ?? '—'}', mono_: false),
              KeyValue('大小', '${database['size_mb'] ?? '—'} MB'),
              KeyValue('最后修改', stamp(database['modified_at'] as String?)),
              KeyValue('最新备份', '${database['latest_backup'] ?? '—'}'),
            ],
          ),
        ),

        SectionCard(
          title: '日报',
          trailing: Pill(
            reportStale == null ? '—' : (reportStale > 3 ? '停更 ${reportStale.round()} 天' : '最新'),
            color: reportStale == null || reportStale > 3 ? kWarn : kDown,
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              KeyValue('最新', day(reports['date'] as String?)),
              const SizedBox(height: 4),
              Text('${reports['reason'] ?? '无提示'}',
                  style: theme.textTheme.labelSmall
                      ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
            ],
          ),
        ),
      ],
    );
  }
}
