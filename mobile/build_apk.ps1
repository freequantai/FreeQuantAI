# Copyright https://aquantai.hongsu.top/

# 打 release APK。参数写在这里而不是每次手敲：
#   - AQUANT_API 默认走统一数据入口 https://aquantai.hongsu.top/ ；
#     本地/内网调试时才显式传地址覆盖。
#   - AQUANT_TOKEN 取自 data_store/mobile_token.txt（与 mobile_api.py 同一份）。
$ErrorActionPreference = "Stop"
$env:ANDROID_HOME = "D:\tools\android-sdk"
$env:ANDROID_SDK_ROOT = "D:\tools\android-sdk"
$env:JAVA_HOME = "C:\Users\zhuqi\AppData\Local\Programs\ReVa\jdk-21.0.12.1+1"
$env:PATH = "$env:JAVA_HOME\bin;$env:ANDROID_HOME\platform-tools;$env:PATH"
# 引擎的 maven 构件（flutter_embedding_release / arm64_v8a_release …）默认从
# storage.googleapis.com/download.flutter.io 取，这里会被 reset。
# Flutter 的 Gradle 插件认这个变量，拼成
#   https://storage.flutter-io.cn/download.flutter.io/...
# 实测两边 Content-Length 一致（arm64_v8a_release.jar 都是 43.17 MB），镜像有货。
$env:FLUTTER_STORAGE_BASE_URL = "https://storage.flutter-io.cn"

$projectRoot = Split-Path -Parent $PSScriptRoot
$token = (Get-Content (Join-Path $projectRoot 'data_store\mobile_token.txt') -Raw).Trim()
$api = if ($args.Count -ge 1) { $args[0] } else { "https://aquantai.hongsu.top/" }
Write-Output "building apk against $api"

Push-Location $PSScriptRoot
try {
    # 这一段必须把策略降成 Continue：原生程序往 stderr 写的普通 warning（比如
    # "sdkmanager is deprecated"）会被 PowerShell 包成 ErrorRecord，配 Stop 就直接
    # 抛出去打断脚本——上一轮构建就是这么被打断的，APK 根本没产出。
    # 成败只看 flutter 的退出码，不看有没有 stderr 输出。
    $ErrorActionPreference = "Continue"
    & "D:\tools\flutter-sdk\flutter\bin\flutter.bat" build apk --release `
        --dart-define="AQUANT_API=$api" `
        --dart-define="AQUANT_TOKEN=$token" 2>&1 | Out-String -Stream | ForEach-Object { "$_" }
    $code = $LASTEXITCODE
} finally {
    $ErrorActionPreference = "Stop"
    Pop-Location
}
Write-Output ("flutter exit = " + $code)
$apk = Join-Path $PSScriptRoot 'build\app\outputs\flutter-apk\app-release.apk'
if (Test-Path $apk) {
    $info = Get-Item $apk
    Write-Output ("APK " + [math]::Round($info.Length / 1MB, 1) + " MB  " + $info.LastWriteTime)
} else {
    # 没 APK 就算失败，别让外层以为"跑完了"
    Write-Output "APK 不存在"
    Write-Output "DONE-BUILD"
    exit 1
}
Write-Output "DONE-BUILD"
