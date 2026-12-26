# Copyright https://aquantai.hongsu.top/

<#
.SYNOPSIS
    Run the AQuantAI scheduled tasks without any console window.

.DESCRIPTION
    Every task in this project is registered with InteractiveToken ("run only when
    the user is logged on").  The actions are console programs - cmd.exe wrappers
    and one powershell.exe - so Windows allocates a console for each start, and the
    user sees a black window pop up.  The mobile API task repeats every 60 seconds
    (the self-healing trigger), and the evening paper chain every 30 minutes:
    that is the "it keeps opening command windows" complaint.

    Fix: every action becomes
        .venv\Scripts\pythonw.exe  tools\hidden_task.py  "<original program>" <args>
    pythonw.exe is a GUI-subsystem binary, so the launcher itself has no console,
    and tools\hidden_task.py starts the real program with CREATE_NO_WINDOW.  The
    launcher BLOCKS until the program exits, which keeps the task instance alive and
    therefore keeps MultipleInstances=IgnoreNew working (a launcher that returns at
    once would stack a new instance on every 1-minute tick).

    Nothing else changes: triggers, principal, settings and the program arguments
    stay exactly as they were, so the 19:00 / 19:30 / 01:30 windows are untouched.

    Comment and string text is ASCII on purpose: Windows PowerShell 5.1 reads a
    .ps1 without a BOM as ANSI, and UTF-8 Chinese in there gets mis-decoded.

.PARAMETER Install
    Rewire the actions (default when no switch is given).

.PARAMETER Revert
    Restore the actions from the XML snapshots in deploy\_task_backup (written by
    -Install before the first change).  Cannot restore a task whose XML is missing.

.PARAMETER Restart
    After rewiring, restart the long-running services so the new launcher takes
    over now instead of after the next reboot.  Each service is a loopback HTTP
    server; the restart costs a few seconds of unavailability.

.PARAMETER Status
    Print the current action of every task and whether it already goes through
    the hidden launcher.  Read-only.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\hide_task_windows.ps1 -Status
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\hide_task_windows.ps1 -Install
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\hide_task_windows.ps1 -Install -Restart
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy\hide_task_windows.ps1 -Revert
#>
param(
    [switch]$Install,
    [switch]$Revert,
    [switch]$Restart,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'

$Root     = Split-Path -Parent $PSScriptRoot
$PythonW  = Join-Path $Root '.venv\Scripts\pythonw.exe'
$Launcher = Join-Path $Root 'tools\hidden_task.py'
$Backup   = Join-Path $PSScriptRoot '_task_backup'
$PsExe    = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

# task name -> original program + original arguments (verbatim from the registry
# before the change; the .cmd files differ only in their own path).
# The paper-book task name is "AQuantAI <three CJK chars>" in the registry.  The
# name is assembled from code points so this file stays pure ASCII: PowerShell 5.1
# reads a .ps1 without a BOM as ANSI, and the mangled Chinese broke the parser.
$PaperName = 'AQuantAI ' + [string][char]0x7EB8 + [char]0x9762 + [char]0x76D8

$Tasks = @(
    @{ Name = $PaperName
       Exe  = Join-Path $Root 'py.cmd'
       Args = (Join-Path $Root 'tools\paper_day.py') + ' --skip-if-done --source exchange' },
    @{ Name = 'AQuantAIMobileAPI'
       Exe  = Join-Path $Root 'tools\mobile_api_scheduled.cmd'
       Args = '' }
)

# The loopback HTTP server.  Restarting it is what makes the change effective
# today; the batch tasks simply pick it up on their next firing point.
$Services = @{
    'AQuantAIMobileAPI'    = 8788
}

function Get-Action {
    param([string]$Name)
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction Stop
    return $task.Actions[0]
}

function Test-Hidden {
    param([string]$Name)
    try {
        $action = Get-Action -Name $Name
    } catch {
        return $false
    }
    return ($action.Execute -like '*pythonw.exe') -and ($action.Arguments -like '*hidden_task.py*')
}

function Show-Status {
    # One Get-ScheduledTask per task: each call costs about 5 seconds here, so the
    # loop must not query the same task twice (nine tasks would take 90 seconds).
    foreach ($spec in $Tasks) {
        $task = Get-ScheduledTask -TaskName $spec.Name
        $action = $task.Actions[0]
        $hidden = ($action.Execute -like '*pythonw.exe') -and
                  ($action.Arguments -like '*hidden_task.py*')
        $flag = if ($hidden) { 'hidden ' } else { 'VISIBLE' }
        '{0}  {1,-24} {2,-10} {3} {4}' -f $flag, $spec.Name, $task.State,
            $action.Execute, $action.Arguments
    }
}

function Save-Backup {
    if (-not (Test-Path $Backup)) {
        New-Item -ItemType Directory -Path $Backup | Out-Null
    }
    foreach ($spec in $Tasks) {
        $file = Join-Path $Backup (($spec.Name -replace '[\\/:*?"<>| ]', '_') + '.xml')
        if (-not (Test-Path $file)) {
            # Only snapshot the ORIGINAL layout; never overwrite it with our own.
            Export-ScheduledTask -TaskName $spec.Name | Set-Content -Path $file -Encoding UTF8
        }
    }
}

function Set-Hidden {
    foreach ($spec in $Tasks) {
        $arg = '"' + $Launcher + '" "' + $spec.Exe + '"'
        if ($spec.Args) { $arg = $arg + ' ' + $spec.Args }
        $action = New-ScheduledTaskAction -Execute $PythonW -Argument $arg -WorkingDirectory $Root
        Set-ScheduledTask -TaskName $spec.Name -Action $action | Out-Null
        'rewired  ' + $spec.Name
    }
}

function Undo-Hidden {
    foreach ($spec in $Tasks) {
        $file = Join-Path $Backup (($spec.Name -replace '[\\/:*?"<>| ]', '_') + '.xml')
        if (-not (Test-Path $file)) {
            'no backup for ' + $spec.Name + ' - left untouched'
            continue
        }
        $xml = Get-Content -Path $file -Raw -Encoding UTF8
        Register-ScheduledTask -TaskName $spec.Name -Xml $xml -Force | Out-Null
        'restored ' + $spec.Name
    }
}

function Restart-Service {
    param([string]$Name, [int]$Port)
    # Stop-ScheduledTask does not kill a listener that already detached from the
    # task's job object, so the pid has to be taken down explicitly.
    Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    $owners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty OwningProcess)
    foreach ($owner in $owners) {
        $proc = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $owner) -ErrorAction SilentlyContinue
        # mobile_api.py carries neither the repo path nor the venv shim in its
        # command line, so the marker below has to name it explicitly - matching
        # on the path alone left :8788 held by the old interpreter.
        if ($proc -and $proc.CommandLine -match 'AQuantAI|mobile_api') {
            Stop-Process -Id $owner -Force -ErrorAction SilentlyContinue
            'killed listener pid ' + $owner + ' on port ' + $Port
        } else {
            'port ' + $Port + ' held by pid ' + $owner + ' (not ours) - left alone'
        }
    }
    Start-Sleep -Seconds 2
    $held = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    if ($held.Count -gt 0) {
        'STILL HELD :' + $Port + ' by pid ' + $held[0].OwningProcess + ' - restart abandoned'
        return $false
    }
    Start-ScheduledTask -TaskName $Name
    $deadline = (Get-Date).AddSeconds(45)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        $now = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
        if ($now.Count -gt 0) {
            $task = Get-ScheduledTask -TaskName $Name
            'back up  ' + $Name + ' on :' + $Port + ' pid ' + $now[0].OwningProcess +
                ' (task ' + $task.State + ')'
            return $true
        }
    }
    'FAILED   ' + $Name + ' did not come back on :' + $Port
    return $false
}

# ------------------------------------------------------------------ main
if (-not (Test-Path $PythonW))  { throw 'missing ' + $PythonW }
if (-not (Test-Path $Launcher)) { throw 'missing ' + $Launcher }

if ($Status) {
    Show-Status
    return
}

if ($Revert) {
    Undo-Hidden
    return
}

# Default action (no switch given, or -Install): rewire, then optionally restart.
Save-Backup
Set-Hidden
if ($Restart) {
    foreach ($pair in $Services.GetEnumerator()) {
        Restart-Service -Name $pair.Key -Port $pair.Value | Out-Null
    }
}
''
Show-Status
