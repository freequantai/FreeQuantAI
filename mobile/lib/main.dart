// Copyright https://aquantai.hongsu.top/

/// AQuantAI 手机端：只读地看净值、持仓、运行状态和日报。
///
/// 为什么是只读：账本只有 19:30 那个窗口里一个写者（`paper_step`）。手机上"能下单"
/// 听起来好，实际上会让"我在手机上点了一下"和"定时任务跑了一次"混进同一个账本，
/// 事后无法解释。所以这里只有 GET，下单仍然回到桌面端。
library;

import 'dart:ui' show FontFeature;

import 'package:flutter/material.dart';

import 'api.dart';
import 'tabs/holdings_tab.dart';
import 'tabs/overview_tab.dart';
import 'tabs/plan_tab.dart';
import 'tabs/reports_tab.dart';
import 'tabs/runtime_tab.dart';

/// 打 APK 时用 --dart-define 传进来；默认走统一数据入口
const String kDefaultBaseUrl =
    String.fromEnvironment('AQUANT_API', defaultValue: 'https://aquantai.hongsu.top/');
const String kDefaultToken = String.fromEnvironment('AQUANT_TOKEN', defaultValue: '');

void main() {
  runApp(const AQuantApp());
}

ThemeData buildTheme() {
  final base = ThemeData(
    useMaterial3: true,
    colorScheme: ColorScheme.fromSeed(
      seedColor: const Color(0xFF2E7DD1),
      brightness: Brightness.dark,
    ),
    scaffoldBackgroundColor: const Color(0xFF11151B),
  );
  final text = base.textTheme.apply(
    fontFamily: 'Roboto',
    bodyColor: const Color(0xFFE6EAF0),
    displayColor: const Color(0xFFE6EAF0),
  );
  return base.copyWith(
    textTheme: text.copyWith(
      // 数字等宽：净值列表上下对齐时会明显好读
      bodyMedium: text.bodyMedium?.copyWith(
        fontFeatures: const [FontFeature.tabularFigures()],
      ),
    ),
    appBarTheme: const AppBarTheme(
      backgroundColor: Color(0xFF11151B),
      surfaceTintColor: Colors.transparent,
      centerTitle: false,
    ),
  );
}

class AQuantApp extends StatefulWidget {
  const AQuantApp({super.key});

  @override
  State<AQuantApp> createState() => _AQuantAppState();
}

class _AQuantAppState extends State<AQuantApp> {
  String _baseUrl = kDefaultBaseUrl;
  String _token = kDefaultToken;

  Future<void> _editConfig() async {
    final urlController = TextEditingController(text: _baseUrl);
    final tokenController = TextEditingController(text: _token);
    final saved = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('连接'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            TextField(
              controller: urlController,
              decoration: const InputDecoration(
                labelText: '接口地址',
                hintText: 'http://100.x.y.z:8787',
                helperText: 'Tailscale 组网后的地址，或本机 127.0.0.1',
              ),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: tokenController,
              decoration: const InputDecoration(
                labelText: 'token',
                helperText: 'data_store/mobile_token.txt',
              ),
            ),
            const SizedBox(height: 8),
            const Text(
              '改完只对本机这次运行有效；要长期生效请重新打 APK 并传 --dart-define。',
              style: TextStyle(fontSize: 11),
            ),
          ],
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('取消')),
          FilledButton(onPressed: () => Navigator.pop(context, true), child: const Text('保存')),
        ],
      ),
    );
    if (saved == true) {
      setState(() {
        _baseUrl = urlController.text.trim();
        _token = tokenController.text.trim();
      });
    }
    urlController.dispose();
    tokenController.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'AQuantAI',
      debugShowCheckedModeBanner: false,
      theme: buildTheme(),
      home: HomeShell(
        baseUrl: _baseUrl,
        token: _token,
        onEditConfig: _editConfig,
      ),
    );
  }
}

class HomeShell extends StatefulWidget {
  const HomeShell({
    super.key,
    required this.baseUrl,
    required this.token,
    required this.onEditConfig,
  });

  final String baseUrl;
  final String token;
  final Future<void> Function() onEditConfig;

  @override
  State<HomeShell> createState() => _HomeShellState();
}

class _HomeShellState extends State<HomeShell> {
  int _index = 0;
  int _tick = 0;          // 自增即触发所有页签重取

  @override
  Widget build(BuildContext context) {
    final api = ApiClient(baseUrl: widget.baseUrl, token: widget.token);
    return Scaffold(
      appBar: AppBar(
        title: Row(
          children: [
            const Text('AQuantAI',
                style: TextStyle(fontWeight: FontWeight.w700, letterSpacing: 0.2)),
            const SizedBox(width: 8),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
              decoration: BoxDecoration(
                color: Colors.white10,
                borderRadius: BorderRadius.circular(4),
              ),
              child: const Text('只读', style: TextStyle(fontSize: 10)),
            ),
          ],
        ),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: () => setState(() => _tick++),
            icon: const Icon(Icons.refresh),
          ),
          IconButton(
            tooltip: '连接设置',
            onPressed: () async {
              await widget.onEditConfig();
              if (mounted) setState(() => _tick++);
            },
            icon: const Icon(Icons.tune),
          ),
        ],
      ),
      body: IndexedStack(
        index: _index,
        children: [
          OverviewTab(api: api, tick: _tick),
          PlanTab(api: api, tick: _tick),
          HoldingsTab(api: api, tick: _tick),
          RuntimeTab(api: api, tick: _tick),
          ReportsTab(api: api, tick: _tick),
        ],
      ),
      bottomNavigationBar: NavigationBar(
        selectedIndex: _index,
        onDestinationSelected: (value) => setState(() => _index = value),
        destinations: const [
          NavigationDestination(icon: Icon(Icons.dashboard_outlined), selectedIcon: Icon(Icons.dashboard), label: '总览'),
          NavigationDestination(icon: Icon(Icons.event_repeat_outlined), selectedIcon: Icon(Icons.event_repeat), label: '计划'),
          NavigationDestination(icon: Icon(Icons.pie_chart_outline), selectedIcon: Icon(Icons.pie_chart), label: '持仓'),
          NavigationDestination(icon: Icon(Icons.dns_outlined), selectedIcon: Icon(Icons.dns), label: '运行'),
          NavigationDestination(icon: Icon(Icons.article_outlined), selectedIcon: Icon(Icons.article), label: '报告'),
        ],
      ),
    );
  }
}
