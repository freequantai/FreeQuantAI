# Copyright https://aquantai.hongsu.top/

<#
Bootstrap a fresh Windows machine for AQuantAI:
  1. Python 3.12.10
  2. WSL2 + Docker Desktop
  3. Tailscale (the browser login itself stays manual)

Run on the target machine from an elevated PowerShell (the script asks for UAC itself):
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows_new_machine.ps1
Optional:
    ... -EnableSsh    also turn on OpenSSH Server (port 22) for remote setup

The script is idempotent: re-run it after a reboot or after finishing a manual dialog.
#>
param([switch]$EnableSsh)

$ErrorActionPreference = "Continue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$PythonVersion = "3.12.10"

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-Admin)) {
    Write-Host "Administrator rights required - confirm the UAC prompt in the next window."
    $arg = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    if ($EnableSsh) { $arg += " -EnableSsh" }
    Start-Process powershell.exe -Verb RunAs -ArgumentList $arg
    exit 0
}

function Update-Path {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}

function Find-Winget {
    $cmd = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $guess = Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\winget.exe"
    if (Test-Path $guess) { return $guess }
    return $null
}

function Get-Python312 {
    $candidates = @(
        "C:\Program Files\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) {
            $v = & $c -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null
            if ("$v" -like "3.12.*") { return $c }
        }
    }
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        $out = & py.exe -3.12 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out -and (Test-Path "$out")) { return "$out" }
    }
    return $null
}

$summary = [ordered]@{}

Write-Host ""
Write-Host "== [1/3] Python $PythonVersion =="
$python = Get-Python312
if (-not $python) {
    $installer = Join-Path $env:TEMP "python-$PythonVersion-amd64.exe"
    Write-Host "Downloading official Python installer..."
    Invoke-WebRequest -Uri "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe" -OutFile $installer -UseBasicParsing
    Start-Process $installer -ArgumentList "/quiet InstallAllUsers=1 PrependPath=1 Include_test=0 Include_launcher=1" -Wait
    Update-Path
    $python = Get-Python312
}
if ($python) {
    $ver = (& $python --version 2>&1) -join ""
    Write-Host "OK: $ver at $python"
    $summary["Python"] = "$ver @ $python"
} else {
    Write-Host "FAIL: Python 3.12 not found after install; install manually from python.org."
    $summary["Python"] = "FAIL - manual install needed"
}

Write-Host ""
Write-Host "== [2/3] WSL2 + Docker Desktop =="
$needReboot = $false
$wslExit = 1
try { & wsl.exe --status *> $null; $wslExit = $LASTEXITCODE } catch { $wslExit = 1 }
if ($wslExit -ne 0) {
    Write-Host "Enabling WSL2 (a reboot may be required)..."
    & wsl.exe --install --no-distribution
    if ($LASTEXITCODE -ne 0) { $needReboot = $true }
}

$dockerExe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
if (-not (Test-Path $dockerExe)) {
    $winget = Find-Winget
    if ($winget) {
        Write-Host "Installing Docker Desktop via winget..."
        & $winget install -e --id Docker.DockerDesktop --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
    } else {
        $dl = Join-Path $env:TEMP "DockerDesktopInstaller.exe"
        Write-Host "Downloading Docker Desktop installer..."
        Invoke-WebRequest -Uri "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe" -OutFile $dl -UseBasicParsing
        Start-Process $dl -ArgumentList "install --quiet --accept-license --backend=wsl-2" -Wait
    }
    Update-Path
}

# Make sure the current user may talk to the Docker daemon once it is up.
try {
    $member = "$env:COMPUTERNAME\$env:USERNAME"
    if (-not (Get-LocalGroupMember -Group "docker-users" -Member $member -ErrorAction SilentlyContinue)) {
        if (Get-LocalGroup -Name "docker-users" -ErrorAction SilentlyContinue) {
            Add-LocalGroupMember -Group "docker-users" -Member $member -ErrorAction Stop
            Write-Host "Added $member to docker-users (log off and back on if docker says permission denied)."
        }
    }
} catch {
    Write-Host "Note: could not update docker-users group: $($_.Exception.Message)"
}

if ($needReboot) {
    Write-Host "WSL2 was just enabled; reboot is required before Docker Desktop can start."
    $summary["Docker"] = "PENDING - reboot, then re-run this script"
} elseif (Test-Path $dockerExe) {
    $daemonOk = $false
    if (Get-Command docker.exe -ErrorAction SilentlyContinue) {
        & docker.exe info *> $null
        $daemonOk = ($LASTEXITCODE -eq 0)
    }
    if (-not $daemonOk) {
        Write-Host "Starting Docker Desktop (first run may show a license dialog and a sign-in prompt)..."
        Start-Process $dockerExe
        $deadline = (Get-Date).AddMinutes(4)
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 5
            if (Get-Command docker.exe -ErrorAction SilentlyContinue) {
                & docker.exe info *> $null
                if ($LASTEXITCODE -eq 0) { $daemonOk = $true; break }
            }
        }
    }
    if ($daemonOk) {
        Write-Host "OK: Docker daemon is responding."
        $summary["Docker"] = "OK - daemon responding"
    } else {
        Write-Host "PENDING: Docker Desktop did not become ready within 4 minutes."
        Write-Host "         Open Docker Desktop from the Start menu, accept the license / 'Continue without signing in', then re-run this script."
        $summary["Docker"] = "PENDING - finish Docker Desktop first-run GUI, then re-run"
    }
} else {
    Write-Host "FAIL: Docker Desktop is not installed."
    $summary["Docker"] = "FAIL - manual install needed"
}

Write-Host ""
Write-Host "== [3/3] Tailscale =="
$tsExe = "C:\Program Files\Tailscale\tailscale.exe"
if (-not (Test-Path $tsExe)) {
    $winget = Find-Winget
    if ($winget) {
        Write-Host "Installing Tailscale via winget..."
        & $winget install -e --id Tailscale.Tailscale --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
    } else {
        $dl = Join-Path $env:TEMP "tailscale-setup.exe"
        Write-Host "Downloading Tailscale installer..."
        Invoke-WebRequest -Uri "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe" -OutFile $dl -UseBasicParsing
        Start-Process $dl -ArgumentList "/quiet" -Wait
    }
}
if (Test-Path $tsExe) {
    $state = ""
    try {
        $json = (& $tsExe status --json 2>$null) -join "`n" | ConvertFrom-Json
        $state = $json.BackendState
    } catch {}
    if ($state -eq "Running") {
        $ip = (& $tsExe ip -4 2>$null) -join ""
        Write-Host "OK: Tailscale is running at $ip"
        $summary["Tailscale"] = "OK - $ip"
    } else {
        Write-Host "Opening Tailscale login in a separate window - authorize in the browser there."
        $loginCmd = "& '$tsExe' up; Write-Host ''; Write-Host 'Tailscale IP:'; & '$tsExe' ip -4"
        Start-Process powershell.exe -ArgumentList "-NoExit", "-Command", $loginCmd
        $summary["Tailscale"] = "PENDING - finish browser login in the opened window"
    }
} else {
    Write-Host "FAIL: Tailscale is not installed."
    $summary["Tailscale"] = "FAIL - manual install needed"
}

if ($EnableSsh) {
    Write-Host ""
    Write-Host "== Optional: OpenSSH Server =="
    try {
        $cap = Get-WindowsCapability -Online -Name "OpenSSH.Server*" | Select-Object -First 1
        if ($cap -and $cap.State -ne "Installed") {
            Add-WindowsCapability -Online -Name $cap.Name | Out-Null
        }
        Set-Service -Name sshd -StartupType Automatic
        if ((Get-Service -Name sshd).Status -ne "Running") { Start-Service -Name sshd }
        if (-not (Get-NetFirewallRule -Name "AQuantAI-sshd" -ErrorAction SilentlyContinue)) {
            New-NetFirewallRule -Name "AQuantAI-sshd" -DisplayName "OpenSSH Server" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
        }
        Write-Host "OK: sshd is enabled on port 22."
        $summary["SSH"] = "OK - port 22 open"
    } catch {
        Write-Host "FAIL: could not enable OpenSSH Server: $($_.Exception.Message)"
        $summary["SSH"] = "FAIL"
    }
}

Write-Host ""
Write-Host "== Summary =="
foreach ($entry in $summary.GetEnumerator()) {
    Write-Host ("{0,-10} {1}" -f $entry.Key, $entry.Value)
}
if ($needReboot) {
    Write-Host ""
    $answer = Read-Host "Reboot now to finish WSL2 setup? [y/N]"
    if ($answer -match '^[Yy]') { Restart-Computer }
} else {
    Write-Host ""
    Write-Host "When every line says OK, send back: tailscale ip -4, the Windows user name, and the SSH status."
}
