@rem Copyright https://aquantai.hongsu.top/

@echo off
rem Scheduled-task launcher for the mobile read-only API (port 8788, loopback only).
rem Publication to the tailnet is done by "tailscale serve", not by listening wider.
setlocal
set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"
set "LOGDIR=%ROOT%\data_store\logs"
if not exist "%PY%" exit /b 1
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
if not exist "%LOGDIR%" exit /b 1
pushd "%ROOT%" || exit /b 1
>> "%LOGDIR%\mobile-api.log" echo ==== %date% %time% starting mobile read-only API ====
"%PY%" -u tools\mobile_api.py --host 127.0.0.1 --port 8788 --token-file data_store\mobile_token.txt >> "%LOGDIR%\mobile-api.log" 2>&1
set "RC=%ERRORLEVEL%"
>> "%LOGDIR%\mobile-api.log" echo exit=%RC%
popd
endlocal & exit /b %RC%
