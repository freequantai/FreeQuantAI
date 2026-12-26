// Copyright https://aquantai.hongsu.top/

/// 持仓与成交：现在拿着什么、要动没动的、最近成交、以及"今天该看什么"。
library;

import 'package:flutter/material.dart';

import '../api.dart';
import '../format.dart';
import '../widgets.dart';

class HoldingsTab extends StatefulWidget {
  const HoldingsTab({super.key, required this.api, required this.tick});

  final ApiClient api;
  final int tick;

  @override
  State<HoldingsTab> createState() => _HoldingsTabState();
}

class _HoldingsTabState extends State<HoldingsTab> {
  bool _loading = true;
  ApiException? _error;
  List<Map<String, dynamic>> _positions = const [];
  List<Map<String, dynamic>> _orders = const [];
  List<Map<String, dynamic>> _attempts = const [];
  List<Map<String, dynamic>> _trades = const [];
  List<Map<String, dynamic>> _watch = const [];
  String? _watchDay;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(covariant HoldingsTab old) {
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
        widget.api.positions(),
        widget.api.orders(state: 'all'),
        widget.api.trades(limit: 15),
        widget.api.watchlist(limit: 6),
      ]);
      if (!mounted) return;
      final orders = results[1];
      final watch = results[3];
      setState(() {
        _positions = listOf(results[0]['items']);
        // 只把"还没成交"的挂在待办里；历史成交另有成交列表
        _orders = listOf(orders['orders'])
            .where((row) => const {'FILLED', 'CANCELLED'}.contains(row['status']) == false)
            .toList();
        _attempts = listOf(orders['unfilled_attempts']);
        _trades = listOf(results[2]['items']);
        _watch = listOf(watch['items']);
        _watchDay = watch['trade_date'] as String?;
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
        child: ListView(
          physics: const AlwaysScrollableScrollPhysics(),
          padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
          children: [
            _positionsCard(context),
            _pendingCard(context),
            _tradesCard(context),
            _watchCard(context),
          ],
        ),
      ),
    );
  }

  Widget _positionsCard(BuildContext context) {
    final theme = Theme.of(context);
    final total = _positions.fold<double>(0, (sum, row) => sum + (num_(row['market_value']) ?? 0));
    return SectionCard(
      title: '持仓 ${_positions.length} 只',
      trailing: Text('市值 ${compactMoney(total)}',
          style: theme.textTheme.labelSmall
              ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
      child: _positions.isEmpty
          ? Text('空仓', style: theme.textTheme.bodySmall)
          : Column(
              children: [
                for (final row in _positions) _positionRow(context, row),
              ],
            ),
    );
  }

  Widget _positionRow(BuildContext context, Map<String, dynamic> row) {
    final theme = Theme.of(context);
    final unrealized = num_(row['unrealized']);
    final unrealizedPct = num_(row['unrealized_pct']);
    final qtyValue = num_(row['qty']);
    final sellable = num_(row['sellable_qty']);
    final locked = qtyValue != null && sellable != null && sellable < qtyValue;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 7),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Expanded(
            flex: 5,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('${row['name'] ?? '未知名称'}',
                    style: theme.textTheme.bodyMedium?.copyWith(fontWeight: FontWeight.w600)),
                const SizedBox(height: 2),
                Text(
                  '${row['code']}　${qty(qtyValue)} 股 @ ${money(num_(row['avg_cost']), decimals: 3)}'
                  '${locked ? '　可卖 ${qty(sellable)}' : ''}',
                  style: theme.textTheme.labelSmall
                      ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
                ),
              ],
            ),
          ),
          Expanded(
            flex: 4,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                Text(money(num_(row['market_value']))),
                const SizedBox(height: 2),
                Text('现价 ${money(num_(row['last_price']))}',
                    style: theme.textTheme.labelSmall
                        ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ],
            ),
          ),
          SizedBox(
            width: 92,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                Text(signedMoney(unrealized),
                    style: mono(theme.textTheme.bodyMedium ?? const TextStyle())
                        .copyWith(color: toneOf(unrealized))),
                const SizedBox(height: 2),
                Text(pct(unrealizedPct),
                    style: theme.textTheme.labelSmall?.copyWith(color: toneOf(unrealized))),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _pendingCard(BuildContext context) {
    final theme = Theme.of(context);
    return SectionCard(
      title: '未成交',
      trailing: _orders.isEmpty && _attempts.isEmpty
          ? const Pill('无', color: Color(0xFF9AA4B2))
          : Pill('${_orders.length + _attempts.length} 条', color: kWarn),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (_orders.isEmpty && _attempts.isEmpty)
            Text('没有挂单，也没有被拦下的建仓尝试。',
                style: theme.textTheme.bodySmall
                    ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
          for (final row in _orders)
            KeyValue('${row['code']} ${row['side']}',
                '${qty(num_(row['qty']))} 股　${row['status']}'),
          for (final row in _attempts)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 3),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    '${stamp(row['attempted_at'] as String?)}　${row['name'] ?? row['code']} '
                    '${row['side']} ${qty(num_(row['qty']))}',
                    style: theme.textTheme.bodySmall,
                  ),
                  Text(
                    '被 ${row['rejected_by']} 拦下：${row['note'] ?? '—'}'
                    '（需要 ${money(num_(row['value']))}，上限 ${money(num_(row['threshold']))}）',
                    style: theme.textTheme.labelSmall?.copyWith(color: kWarn),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  Widget _tradesCard(BuildContext context) {
    final theme = Theme.of(context);
    return SectionCard(
      title: '最近成交 ${_trades.length} 笔',
      child: _trades.isEmpty
          ? Text('还没有成交', style: theme.textTheme.bodySmall)
          : Column(
              children: [
                for (final row in _trades)
                  Padding(
                    padding: const EdgeInsets.symmetric(vertical: 5),
                    child: Row(
                      children: [
                        SizedBox(
                          width: 78,
                          child: Text(day(row['traded_at'] as String?),
                              style: theme.textTheme.labelSmall
                                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                        ),
                        SizedBox(
                          width: 34,
                          child: Text(row['side'] == 'BUY' ? '买' : '卖',
                              style: theme.textTheme.labelSmall?.copyWith(
                                color: row['side'] == 'BUY' ? kUp : kDown,
                                fontWeight: FontWeight.w700,
                              )),
                        ),
                        Expanded(
                          child: Text(
                            '${row['name'] ?? row['code']}',
                            style: theme.textTheme.bodySmall,
                            overflow: TextOverflow.ellipsis,
                          ),
                        ),
                        Text(
                          '${qty(num_(row['qty']))} @ ${money(num_(row['price']), decimals: 3)}',
                          style: theme.textTheme.labelSmall,
                        ),
                      ],
                    ),
                  ),
              ],
            ),
    );
  }

  Widget _watchCard(BuildContext context) {
    final theme = Theme.of(context);
    return SectionCard(
      title: '当日排名前 ${_watch.length}（${day(_watchDay)}）',
      child: _watch.isEmpty
          ? Text('没有当日截面数据', style: theme.textTheme.bodySmall)
          : Column(
              children: [
                for (final row in _watch)
                  Padding(
                    padding: const EdgeInsets.symmetric(vertical: 4),
                    child: Row(
                      children: [
                        SizedBox(
                          width: 22,
                          child: Text('${row['rank']}',
                              style: theme.textTheme.labelSmall
                                  ?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
                        ),
                        Expanded(
                          child: Text('${row['name'] ?? '（缺名称）'}  ${row['code']}',
                              style: theme.textTheme.bodySmall,
                              overflow: TextOverflow.ellipsis),
                        ),
                        Text((num_(row['score']) ?? 0).toStringAsFixed(3),
                            style: theme.textTheme.labelSmall),
                        const SizedBox(width: 6),
                        if (row['held'] == true)
                          const Pill('持有', color: Color(0xFF6E56CF))
                        else if (row['buy_signal'] == true || row['buy_signal'] == 1)
                          const Pill('买入', color: kUp)
                        else
                          const Pill('观察', color: Color(0xFF9AA4B2)),
                      ],
                    ),
                  ),
              ],
            ),
    );
  }
}
