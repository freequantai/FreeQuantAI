// Copyright https://aquantai.hongsu.top/

/// 只读接口客户端。
///
/// 刻意不引第三方包（http/dio）：这里只需要 GET + JSON，`dart:io` 就够。
/// 少一个依赖，pub 拉包和 Gradle 解析就少一处可能卡住的地方——手机端这点体量不值得。
///
/// 错误一律抛 [ApiException]，并把服务端 `{"error":{"code","message"}}` 里的
/// **原话**带出来：接口说"日报停更"就显示停更，不在客户端另编一句好听的。
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';

class ApiException implements Exception {
  ApiException(this.code, this.message);

  final String code;
  final String message;

  bool get isAuth => code == 'MOBILE-401';

  @override
  String toString() => '$code: $message';
}

class ApiClient {
  ApiClient({required this.baseUrl, required this.token});

  final String baseUrl;
  final String token;

  String get _root =>
      baseUrl.endsWith('/') ? baseUrl.substring(0, baseUrl.length - 1) : baseUrl;

  /// 一次请求：读完整响应体再解析。接口返回的都是小 JSON（最大的是 120 天净值）。
  Future<Map<String, dynamic>> get(String path, {Duration timeout = const Duration(seconds: 15)}) async {
    final uri = Uri.tryParse('$_root$path');
    if (uri == null || !uri.hasScheme) {
      throw ApiException('CFG-001', '地址不对：$baseUrl');
    }
    final client = HttpClient()..connectionTimeout = const Duration(seconds: 8);
    try {
      final request = await client.getUrl(uri).timeout(timeout);
      request.headers.set('X-Auth-Token', token);
      request.headers.set('Accept', 'application/json');
      final response = await request.close().timeout(timeout);
      final body = await response.transform(utf8.decoder).join().timeout(timeout);
      if (response.statusCode != 200) {
        throw _asError(response.statusCode, body);
      }
      final decoded = jsonDecode(body);
      if (decoded is! Map<String, dynamic>) {
        throw ApiException('CFG-002', '返回的不是 JSON 对象');
      }
      final data = decoded['data'];
      if (data is! Map<String, dynamic>) {
        throw ApiException('CFG-003', '返回里没有 data');
      }
      return data;
    } on SocketException catch (error) {
      throw ApiException('NET-000', '连不上 $_root（${error.osError?.message ?? error.message}）');
    } on TimeoutException {
      throw ApiException('NET-001', '请求超时：$_root');
    } on FormatException {
      throw ApiException('NET-002', '返回内容不是合法 JSON');
    } finally {
      client.close(force: true);
    }
  }

  ApiException _asError(int status, String body) {
    try {
      final decoded = jsonDecode(body);
      final error = (decoded is Map<String, dynamic>) ? decoded['error'] : null;
      if (error is Map<String, dynamic>) {
        return ApiException(
          (error['code'] ?? 'HTTP-$status').toString(),
          (error['message'] ?? body).toString(),
        );
      }
    } on FormatException {
      // 落到下面用原文
    }
    return ApiException('HTTP-$status', body.isEmpty ? '服务端返回 $status' : body);
  }

  // ------------------------------------------------------------ 各接口

  Future<Map<String, dynamic>> health() => get('/api/health');
  Future<Map<String, dynamic>> summary() => get('/api/summary');
  Future<Map<String, dynamic>> positions() => get('/api/positions');
  Future<Map<String, dynamic>> equity({int days = 120}) => get('/api/equity?days=$days');
  Future<Map<String, dynamic>> trades({int limit = 30}) => get('/api/trades?limit=$limit');
  Future<Map<String, dynamic>> orders({String state = 'pending'}) =>
      get('/api/orders?state=$state');
  Future<Map<String, dynamic>> watchlist({int limit = 8}) =>
      get('/api/watchlist?limit=$limit');

  /// 调仓计划。服务端直接跑 `core/rebalance_plan.build()`——客户端不重算。
  Future<Map<String, dynamic>> plan() => get('/api/plan');
  Future<Map<String, dynamic>> status() => get('/api/status');
  Future<Map<String, dynamic>> report() => get('/api/report');
}

/// 把 `data` 里的子对象安全取出：缺字段时给 null，而不是抛异常。
Map<String, dynamic>? sub(Object? value) =>
    value is Map<String, dynamic> ? value : null;

List<Map<String, dynamic>> listOf(Object? value) {
  if (value is! List) return const [];
  return value.whereType<Map>().map((e) => e.cast<String, dynamic>()).toList();
}

double? num_(Object? value) {
  if (value is num) return value.toDouble();
  if (value is String) return double.tryParse(value);
  return null;
}
