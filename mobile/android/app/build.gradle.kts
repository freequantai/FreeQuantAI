// Copyright https://aquantai.hongsu.top/

plugins {
    id("com.android.application")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

android {
    namespace = "cn.aquant.aquant_mobile"
    compileSdk = flutter.compileSdkVersion
    // 模板默认会写 `ndkVersion = flutter.ndkVersion`，AGP 9 因此在配置阶段就要求
    // 本机装好 NDK 28.2.13676358（一个多 GB 的包）。这个 App 没有任何 C/C++ 源码，
    // 也没有带 native 代码的插件，libflutter.so 是引擎产物里预编译好的，
    // 所以不声明 NDK 版本——需要时 AGP 会用 SDK 里的 strip 工具，不需要也不下载 NDK。

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    defaultConfig {
        // 包名与 namespace 分开：namespace 是代码里的 R 类路径，applicationId 是装到手机上的标识
        applicationId = "cn.aquant.mobile"
        // You can update the following values to match your application needs.
        // For more information, see: https://flutter.dev/to/review-gradle-config.
        minSdk = flutter.minSdkVersion
        targetSdk = flutter.targetSdkVersion
        // Uses the version code from pubspec.yaml. When using split APKs, 1000 * ABI_VERSION
        // is added automatically by Flutter. (https://developer.android.com/studio/build/configure-apk-splits#configure-APK-versions)
        // You can force using the value of versionCode by specifying the `-P force-version-code-ignoring-abi=true`
        // flag during build.
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    buildTypes {
        release {
            // TODO: Add your own signing config for the release build.
            // Signing with the debug keys for now, so `flutter run --release` works.
            signingConfig = signingConfigs.getByName("debug")
        }
    }
}

kotlin {
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

flutter {
    source = "../.."
}
