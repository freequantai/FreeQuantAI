// Copyright https://aquantai.hongsu.top/

/// 总览：一眼看清"现在多少钱、今天怎么动、离峰值多远、数据是不是新的"。
library;

import 'package:flutter/material.dart';

import '../api.dart';
import '../format.dart';
import '../widgets.dart';

class OverviewTab extends StatefulWidget {
  const OverviewTab({super.key, required this.api, required this.tick});

  final ApiClient api;
  final int tick;

  @override
  State<OverviewTab> createState() => _OverviewTabState();
}

class _OverviewTabState extends State<OverviewTab> {
  bool _loading = true;
  ApiException? _error;
  Map<String, dynamic>? _summary;
  List<Map<String, dynamic>> _series = const [];

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(covariant OverviewTab old) {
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
      final results = await Future.wait([
        widget.api.summary(),
        widget.api.equity(days: 120),
      ]);
      if (!mounted) return;
      setState(() {
        _summary = results[0];
        _series = listOf(results[1]['items']);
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
        child: _summary == null ? const SizedBox.shrink() : _body(context),
      ),
    );
  }

  Widget _body(BuildContext context) {
    final theme = Theme.of(context);
    final data = _summary!;
    final equity = sub(data['equity']) ?? const <String, dynamic>{};
    final account = sub(data['account']) ?? const <String, dynamic>{};
    final exposure = sub(data['exposure']) ?? const <String, dynamic>{};
    final freshness = sub(data['freshness']) ?? const <String, dynamic>{};
    final prices = sub(freshness['prices']) ?? const <String, dynamic>{};

    final total = num_(equity['total_value']);
    final dayChange = num_(equity['day_change']);
    final dayPct = num_(equity['day_change_pct']);
    final cumPct = num_(equity['cumulative_return_pct']);
    final drawdown = num_(equity['drawdown_pct']);
    final equityThrough = equity['trade_date'] as String?;
    final pricesThrough = prices['through'] as String?;
    final staleLedger = equityThrough != null && pricesThrough != null && equityThrough != pricesThrough;

    final values = _series.map((row) => num_(row['total_value']) ?? 0.0).toList();
    final drawdowns = _series.map((row) => num_(row['drawdown_pct']) ?? 0.0).toList();

    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
      children: [
        // 主数字：总资产 + 当日 + 累计
        Padding(
          padding: const EdgeInsets.only(bottom: 4),
          child: Text('总资产（元）',
              style: theme.textTheme.labelMedium
                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
        ),
        BigNumber(text: money(total), size: 38),
        const SizedBox(height: 6),
        Row(
          children: [
            Icon(dayChange == null ? Icons.remove : (dayChange >= 0 ? Icons.trending_up : Icons.trending_down),
                size: 18, color: toneOf(dayChange)),
            const SizedBox(width: 4),
            Text('${signedMoney(dayChange)}  ${pct(dayPct)}',
                style: mono(theme.textTheme.titleMedium ?? const TextStyle())
                    .copyWith(color: toneOf(dayChange), fontWeight: FontWeight.w600)),
            const SizedBox(width: 12),
            Text('累计 ${pct(cumPct)}',
                style: mono(theme.textTheme.titleSmall ?? const TextStyle())
                    .copyWith(color: toneOf(cumPct))),
          ],
        ),
        const SizedBox(height: 4),
        Text(
          '交易日 ${day(equityThrough)}　${equity['days'] ?? '—'} 天　起于 ${day(equity['since'] as String?)}',
          style: theme.textTheme.labelSmall?.copyWith(color: theme.colorScheme.onSurfaceVariant),
        ),
        const SizedBox(height: 12),

        if (staleLedger)
          _banner(
            context,
            icon: Icons.schedule,
            color: kWarn,
            title: '净值停在 $equityThrough，行情已到 $pricesThrough',
            detail: '账本还没推进到最新交易日；这里显示的仍是 $equityThrough 的数，不做外推。',
          ),

        SectionCard(
          title: '净值曲线（最近 ${_series.length} 个交易日）',
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              EquityChart(values: values),
              const SizedBox(height: 8),
              Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  Text('最低 ${money(values.isEmpty ? null : values.reduce((a, b) => a < b ? a : b))}',
                      style: theme.textTheme.labelSmall),
                  Text('最高 ${money(values.isEmpty ? null : values.reduce((a, b) => a > b ? a : b))}',
                      style: theme.textTheme.labelSmall),
                ],
              ),
            ],
          ),
        ),

        SectionCard(
          title: '逐日回撤（以当时峰值为分母）',
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              DrawdownChart(values: drawdowns),
              const SizedBox(height: 6),
              Text('当前 ${pct(drawdown)}　最深 ${pct(drawdowns.isEmpty ? null : drawdowns.reduce((a, b) => a < b ? a : b))}',
                  style: theme.textTheme.labelSmall
                      ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
            ],
          ),
        ),

        SectionCard(
          title: '关键位置',
          child: Row(
            children: [
              Expanded(
                child: StatTile(
                  label: '峰值',
                  value: money(num_(equity['peak_value'])),
                  sub: day(equity['peak_date'] as String?),
                ),
              ),
              Expanded(
                child: StatTile(
                  label: '当前回撤',
                  value: pct(drawdown),
                  color: toneOf(drawdown),
                ),
              ),
            ],
          ),
        ),

        SectionCard(
          title: '仓位与现金',
          child: Column(
            children: [
              Row(
                children: [
                  Expanded(
                    child: StatTile(
                      label: '持仓市值',
                      value: money(num_(exposure['market_value'])),
                      sub: '${exposure['positions'] ?? '—'} 只',
                    ),
                  ),
                  Expanded(
                    child: StatTile(
                      label: '现金',
                      value: money(num_(exposure['cash'])),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 10),
              ThinProgress(
                value: ((num_(exposure['exposure_pct']) ?? 0)).round(),
                total: 100,
                color: theme.colorScheme.primary,
              ),
              const SizedBox(height: 4),
              Align(
                alignment: Alignment.centerLeft,
                child: Text('仓位 ${pct(num_(exposure['exposure_pct']), signed: false)}',
                    style: theme.textTheme.labelSmall
                        ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ),
            ],
          ),
        ),

        SectionCard(
          title: '数据新鲜度',
          child: Column(
            children: [
              KeyValue('净值截止', day(equityThrough)),
              KeyValue('行情截止', day(pricesThrough)),
              KeyValue('取数时间', stamp(prices['synced_at'] as String?)),
              KeyValue('初始资金', money(num_(account['initial_cash']))),
            ],
          ),
        ),
      ],
    );
  }

  Widget _banner(BuildContext context, {
    required IconData icon,
    required Color color,
    required String title,
    required String detail,
  }) {
    final theme = Theme.of(context);
    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.12),
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: color.withValues(alpha: 0.35)),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(icon, size: 18, color: color),
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(title, style: theme.textTheme.bodyMedium?.copyWith(color: color)),
                const SizedBox(height: 2),
                Text(detail,
                    style: theme.textTheme.labelSmall
                        ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ],
            ),
          ),
        ],
      ),
    );
  }
}
