// Copyright https://aquantai.hongsu.top/

package cn.aquant.aquant_mobile

import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

/**
 * 除了 Flutter 引擎，这里只多挂一条 MethodChannel：调仓日提醒的排期/权限。
 *
 * 走原生而不是加 pub 包，理由写在 [RebalanceReminder] 顶上的注释里。
 */
class MainActivity : FlutterActivity() {

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, CHANNEL)
            .setMethodCallHandler(ReminderHost(this))
    }

    private companion object {
        const val CHANNEL = "cn.aquant.mobile/reminder"
    }
}
