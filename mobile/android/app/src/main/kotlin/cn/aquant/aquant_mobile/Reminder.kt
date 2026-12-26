// Copyright https://aquantai.hongsu.top/

package cn.aquant.aquant_mobile

import android.Manifest
import android.app.Activity
import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.RingtoneManager
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import org.json.JSONArray
import org.json.JSONObject

/**
 * 调仓日提醒：两条系统闹钟，前一天晚上一条、当天早上一条。
 *
 * 为什么自己写而不用 flutter_local_notifications：这个 App 是刻意零第三方依赖的
 * （pubspec 里那句"接口只有 GET + JSON，dart:io 够用"）。为两条通知引一个包，就要多
 * 过一遍 pub 下载和 Gradle 解析——这条链路实测只有 0.3 MB/s，而这个功能本身的 Kotlin
 * 代码不到两百行。
 *
 * 为什么是 AlarmManager 不是 WorkManager：WorkManager 的最小周期是 15 分钟、还会被
 * 系统合并批处理，用来做"闹钟"会漂到半小时后。AlarmManager 的 setAlarmClock 是系统
 * 闹钟通道，Doze 里也按点叫醒，状态栏还会显示闹钟图标。
 *
 * 时刻由 Dart 侧算好传进来（[syncItems]），这里只负责"到点响"。排期同时写进
 * SharedPreferences：AlarmManager 只认 PendingIntent，机器一重启系统里那两条就没了，
 * [BootReceiver] 靠这份记录重新排。
 */
object RebalanceReminder {

    const val CHANNEL_ID = "rebalance"
    private const val CHANNEL_NAME = "调仓日提醒"
    private const val PREFS = "aquant_reminder"
    private const val KEY_ENABLED = "enabled"
    private const val KEY_ITEMS = "items"

    /** 通知里"点开去哪儿"的 requestCode；和闹钟用的 id 分开，免得互相覆盖。 */
    private const val OPEN_REQUEST = 990001

    fun prefs(context: Context) =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    // ------------------------------------------------------------------ 权限现状

    /**
     * 13 以上看运行时权限；更早的版本装完即有权，但用户仍可在系统里把整个 App 的通知关掉。
     * 两种都读一次，界面上那句"通知权限没开"才不会在 12 上永远亮着。
     */
    fun canNotify(context: Context): Boolean {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= 24 && !nm.areNotificationsEnabled()) return false
        if (Build.VERSION.SDK_INT < 33) return true
        return context.packageManager.checkPermission(
            Manifest.permission.POST_NOTIFICATIONS, context.packageName
        ) == PackageManager.PERMISSION_GRANTED
    }

    /** 12 起"精确闹钟"是单独一个权限，14 起默认不给，只能用户自己去开。 */
    fun canExact(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < 31) return true
        val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        return am.canScheduleExactAlarms()
    }

    /** 返回"被电池优化管着"——true 表示系统可以随时压住这类后台唤醒。 */
    fun batteryOptimized(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < 23) return false
        val pm = context.getSystemService(Context.POWER_SERVICE) as PowerManager
        return !pm.isIgnoringBatteryOptimizations(context.packageName)
    }

    // ------------------------------------------------------------------ 排期

    data class Item(val id: Int, val at: Long, val title: String, val body: String)

    private fun readItems(context: Context): List<Item> {
        val raw = prefs(context).getString(KEY_ITEMS, null) ?: return emptyList()
        return try {
            val array = JSONArray(raw)
            (0 until array.length()).mapNotNull { index ->
                val obj = array.optJSONObject(index) ?: return@mapNotNull null
                val at = obj.optLong("at", 0L)
                if (at <= 0L) return@mapNotNull null
                Item(obj.optInt("id", 0), at, obj.optString("title"), obj.optString("body"))
            }
        } catch (error: Exception) {
            // 存坏了就当没排过，下一次打开 App 会重排——不因为一条脏记录让闹钟永远不响。
            emptyList()
        }
    }

    /**
     * 存下 [items] 与开关，然后立刻按新内容重排。
     *
     * 已经过去的那条不再排：早于现在的闹钟设上去会立刻触发一次，那等于用户一存就收到
     * 一条"明天是调仓日"，说不清是提醒还是误报。
     */
    fun syncItems(context: Context, enabled: Boolean, itemsJson: String) {
        val array = try {
            JSONArray(itemsJson)
        } catch (error: Exception) {
            JSONArray()
        }
        val p = prefs(context).edit()
        p.putBoolean(KEY_ENABLED, enabled)
        p.putString(KEY_ITEMS, array.toString())
        p.apply()
        arm(context)
    }

    fun setEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_ENABLED, enabled).apply()
        arm(context)
    }

    fun clear(context: Context) {
        prefs(context).edit().putBoolean(KEY_ENABLED, false).putString(KEY_ITEMS, "[]").apply()
        arm(context)
    }

    /** 按 SharedPreferences 里的记录把系统闹钟重排一遍（先撤后设）。 */
    fun arm(context: Context) {
        val items = readItems(context)
        // 撤销时把记录里的和"曾经可能设过"的都撤掉：ids 只增不减的情况不会出现，
        // 但固定多撤两个 id 的成本是一次系统调用。
        for (id in items.map { it.id } + listOf(1001, 1002)) {
            cancelOne(context, id)
        }
        if (!prefs(context).getBoolean(KEY_ENABLED, false)) return
        if (items.isEmpty()) return

        val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val now = System.currentTimeMillis()
        val exact = canExact(context)
        for (item in items) {
            if (item.at <= now) continue
            val fire = fireIntent(context, item)
            if (exact) {
                am.setAlarmClock(AlarmManager.AlarmClockInfo(item.at, openApp(context)), fire)
            } else {
                // 没有精确闹钟权限时的退路：允许在 Doze 里唤醒，但系统可以晚几分钟到
                // 十几分钟。界面上会照实写"会晚一点"，不装作准时。
                am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, item.at, fire)
            }
        }
    }

    private fun cancelOne(context: Context, id: Int) {
        val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val pi = PendingIntent.getBroadcast(
            context, id, Intent(context, ReminderReceiver::class.java),
            PendingIntent.FLAG_NO_CREATE or immutable()
        ) ?: return
        am.cancel(pi)
        pi.cancel()
    }

    private fun immutable(): Int =
        if (Build.VERSION.SDK_INT >= 23) PendingIntent.FLAG_IMMUTABLE else 0

    private fun fireIntent(context: Context, item: Item): PendingIntent {
        val intent = Intent(context, ReminderReceiver::class.java).apply {
            putExtra("id", item.id)
            putExtra("title", item.title)
            putExtra("body", item.body)
        }
        return PendingIntent.getBroadcast(
            context, item.id, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or immutable()
        )
    }

    private fun openApp(context: Context): PendingIntent {
        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        return PendingIntent.getActivity(
            context, OPEN_REQUEST, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or immutable()
        )
    }

    // ------------------------------------------------------------------ 发通知

    private fun channel(context: Context) {
        if (Build.VERSION.SDK_INT < 26) return
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (nm.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(CHANNEL_ID, CHANNEL_NAME, NotificationManager.IMPORTANCE_HIGH)
        channel.description = "调仓日前一天晚上与当天早上各响一次"
        channel.enableVibration(true)
        channel.vibrationPattern = longArrayOf(0, 300, 200, 300)
        // 用响铃而不是提示音通道，权重更高；但仍然只响一次，不做循环闹铃——
        // 循环需要前台服务和音频焦点，代价是一个"关不掉的响声"，这里不做。
        channel.setSound(
            RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)
                ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION),
            AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_ALARM)
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .build()
        )
        channel.setShowBadge(true)
        nm.createNotificationChannel(channel)
    }

    fun post(context: Context, id: Int, title: String, body: String) {
        channel(context)
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val builder = if (Build.VERSION.SDK_INT >= 26) {
            Notification.Builder(context, CHANNEL_ID)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(context).setPriority(Notification.PRIORITY_HIGH)
        }
        builder
            .setSmallIcon(context.applicationInfo.icon)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(Notification.BigTextStyle().bigText(body))
            .setAutoCancel(true)
            .setContentIntent(openApp(context))
            .setCategory(Notification.CATEGORY_ALARM)
        if (Build.VERSION.SDK_INT < 26) {
            @Suppress("DEPRECATION")
            builder.setDefaults(Notification.DEFAULT_ALL).setVibrate(longArrayOf(0, 300, 200, 300))
        }
        nm.notify(id, builder.build())
    }

    // ------------------------------------------------------------------ 状态

    /** 给 Dart 的一张现状表：能不能发、准不准时、排了哪两条。 */
    fun status(context: Context): Map<String, Any> {
        val now = System.currentTimeMillis()
        val upcoming = readItems(context).filter { it.at > now }
        return mapOf(
            "enabled" to prefs(context).getBoolean(KEY_ENABLED, false),
            "canNotify" to canNotify(context),
            "canExact" to canExact(context),
            "batteryOptimized" to batteryOptimized(context),
            "items" to upcoming.map {
                mapOf("id" to it.id, "at" to it.at, "title" to it.title, "body" to it.body)
            },
            "now" to now,
        )
    }

    // ------------------------------------------------------------------ 跳设置

    fun openNotificationSettings(context: Context) {
        val intent = if (Build.VERSION.SDK_INT >= 26) {
            Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
        } else {
            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS)
                .setData(Uri.parse("package:${context.packageName}"))
        }
        start(context, intent)
    }

    fun openExactAlarmSettings(context: Context) {
        if (Build.VERSION.SDK_INT < 31) {
            openNotificationSettings(context)
            return
        }
        start(
            context,
            Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM)
                .setData(Uri.parse("package:${context.packageName}"))
        )
    }

    fun openBatterySettings(context: Context) {
        // 用"电池优化名单"而不是直接申请豁免：后者要 REQUEST_IGNORE_BATTERY_OPTIMIZATIONS
        // 权限，那条权限在国产 ROM 上还要再跳一层，不如让用户自己勾。
        start(context, Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
    }

    private fun start(context: Context, intent: Intent) {
        try {
            context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (error: Exception) {
            // 某些 ROM 把设置页改了名，打不开就只当没点，不崩应用。
        }
    }
}

/** 到点那一下：发通知。不做网络请求——这一刻网络、token 都可能不对，通知内容在排期时就定了。 */
class ReminderReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val id = intent.getIntExtra("id", 2001)
        val title = intent.getStringExtra("title") ?: "调仓日提醒"
        val body = intent.getStringExtra("body") ?: ""
        RebalanceReminder.post(context, id, title, body)
    }
}

/**
 * 重启、装新版本、改时区之后，系统里那两条闹钟都不在了——从 SharedPreferences 重排。
 * 这几件事都不需要额外权限（开机广播要 RECEIVE_BOOT_COMPLETED，已在 manifest 声明）。
 */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            Intent.ACTION_BOOT_COMPLETED,
            Intent.ACTION_MY_PACKAGE_REPLACED,
            Intent.ACTION_TIME_CHANGED,
            Intent.ACTION_TIMEZONE_CHANGED -> RebalanceReminder.arm(context)
        }
    }
}

/** MethodChannel `cn.aquant.mobile/reminder` 的实现端。 */
class ReminderHost(private val activity: Activity) : io.flutter.plugin.common.MethodChannel.MethodCallHandler {

    private companion object {
        const val PERMISSION_REQUEST = 4001
    }

    override fun onMethodCall(call: io.flutter.plugin.common.MethodCall, result: io.flutter.plugin.common.MethodChannel.Result) {
        val context = activity.applicationContext
        when (call.method) {
            "status" -> result.success(RebalanceReminder.status(context))

            "sync" -> {
                val enabled = call.argument<Boolean>("enabled") ?: false
                val itemsJson = call.argument<String>("items") ?: "[]"
                RebalanceReminder.syncItems(context, enabled, itemsJson)
                result.success(RebalanceReminder.status(context))
            }

            "setEnabled" -> {
                RebalanceReminder.setEnabled(context, call.argument<Boolean>("enabled") ?: false)
                result.success(RebalanceReminder.status(context))
            }

            "clear" -> {
                RebalanceReminder.clear(context)
                result.success(RebalanceReminder.status(context))
            }

            "requestNotificationPermission" -> {
                if (Build.VERSION.SDK_INT >= 33 && !RebalanceReminder.canNotify(context)) {
                    activity.requestPermissions(
                        arrayOf(Manifest.permission.POST_NOTIFICATIONS), PERMISSION_REQUEST
                    )
                }
                result.success(null)
            }

            "openNotificationSettings" -> {
                RebalanceReminder.openNotificationSettings(context)
                result.success(null)
            }

            "openExactAlarmSettings" -> {
                RebalanceReminder.openExactAlarmSettings(context)
                result.success(null)
            }

            "openBatterySettings" -> {
                RebalanceReminder.openBatterySettings(context)
                result.success(null)
            }

            "test" -> {
                RebalanceReminder.post(
                    context, 2201,
                    call.argument<String>("title") ?: "调仓日提醒",
                    call.argument<String>("body") ?: "这是一条测试通知。"
                )
                result.success(null)
            }

            else -> result.notImplemented()
        }
    }
}
