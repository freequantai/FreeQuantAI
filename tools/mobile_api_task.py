# Copyright https://aquantai.hongsu.top/

"""把手机端只读接口（tools/mobile_api.py，8788）装成常驻计划任务。

任务描述写的是这个接口**要给手机看的**（经 tailscale serve 出去），不对外暴露。
任务骨架（登录触发 + 每分钟重复 + IgnoreNew + 无超时）沿用 Windows 上已验证的做法。

用法：
    python tools/mobile_api_task.py install     # 建任务并启用（已存在同名任务会失败，先 remove）
    python tools/mobile_api_task.py verify      # 只读地核对任务设置
    python tools/mobile_api_task.py remove      # 删任务（不影响正在跑的进程）

任务语义：登录后启动一次；之后每 60 秒触发一次，已有实例在跑就忽略（IgnoreNew），
进程挂了下一个触发点会重新拉起。**不覆盖"注销后仍运行"**——用的是 InteractiveToken，
与桌面任务一致。
"""
import argparse
import csv
from datetime import datetime
import io
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "tools" / "mobile_api_scheduled.cmd"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
TASK_PREFIX = "AQuantAIMobileAPI"
DESCRIPTION = ("AQuantAI mobile read-only API on 127.0.0.1:8788; reached from phones through "
               "'tailscale serve' on the tailnet, never exposed to the LAN or the internet.")
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
PREFIX = f"{{{NS}}}"
ET.register_namespace("", NS)


def _run(*command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"unable to run {command[0]} ({type(exc).__name__})") from exc
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed with exit {result.returncode}: {result.stderr.strip()}")
    return result.stdout


def _name(name):
    if not re.fullmatch(re.escape(TASK_PREFIX) + r"(?:_[A-Za-z0-9_-]{1,48})?", name):
        raise ValueError("invalid mobile API task name")
    return "\\" + name


def current_identity():
    rows = list(csv.reader(io.StringIO(_run("whoami.exe", "/user", "/fo", "csv", "/nh"))))
    if len(rows) != 1 or len(rows[0]) != 2 or not re.fullmatch(r"S-1-(?:\d+-)*\d+", rows[0][1]):
        raise RuntimeError("unable to determine current Windows user SID")
    return rows[0][0], rows[0][1]


def task_xml(sid, now):
    task = ET.Element(PREFIX + "Task", {"version": "1.3"})

    def node(parent, name, value=None, **attributes):
        element = ET.SubElement(parent, PREFIX + name, attributes)
        if value is not None:
            element.text = value
        return element

    info = node(task, "RegistrationInfo")
    node(info, "Description", DESCRIPTION)
    triggers = node(task, "Triggers")
    login = node(triggers, "LogonTrigger")
    node(login, "Enabled", "true")
    node(login, "UserId", sid)
    daily = node(triggers, "CalendarTrigger")
    repetition = node(daily, "Repetition")
    node(repetition, "Interval", "PT1M")
    node(repetition, "Duration", "P1D")
    node(repetition, "StopAtDurationEnd", "false")
    node(daily, "StartBoundary", now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    node(daily, "Enabled", "true")
    node(node(daily, "ScheduleByDay"), "DaysInterval", "1")
    principal = node(node(task, "Principals"), "Principal", id="Author")
    node(principal, "UserId", sid)
    node(principal, "LogonType", "InteractiveToken")
    node(principal, "RunLevel", "LeastPrivilege")
    settings = node(task, "Settings")
    for key, value in (("MultipleInstancesPolicy", "IgnoreNew"),
                       ("DisallowStartIfOnBatteries", "false"), ("StopIfGoingOnBatteries", "false"),
                       ("StartWhenAvailable", "true"), ("Enabled", "false"),
                       ("WakeToRun", "false"), ("ExecutionTimeLimit", "PT0S")):
        node(settings, key, value)
    action = node(node(task, "Actions", Context="Author"), "Exec")
    node(action, "Command", str(ENTRY))
    node(action, "WorkingDirectory", str(ROOT))
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def verify(xml, sid, *, enabled, user=None):
    """核对任务 XML。只查"能不能安全地跑"，不查接口是否真的活着。"""
    try:
        task = ET.fromstring(xml)

        def find(path):
            return task.findtext("/".join(PREFIX + part for part in path.split("/")))

        def default(path, fallback):
            value = find(path)
            return fallback if value is None else value

        principals = task.findall(f"{PREFIX}Principals/{PREFIX}Principal")
        actions = task.findall(f"{PREFIX}Actions/*")
        triggers = task.findall(f"{PREFIX}Triggers/*")
        login = task.find(f"{PREFIX}Triggers/{PREFIX}LogonTrigger")
        daily = task.find(f"{PREFIX}Triggers/{PREFIX}CalendarTrigger")
        if (len(principals) != 1 or len(actions) != 1 or len(triggers) != 2
                or login is None or daily is None
                or principals[0].get("id") != "Author"
                or task.find(PREFIX + "Actions").get("Context") != "Author"
                or find("Actions/Exec/Arguments")):
            raise ValueError("unexpected task structure")
        boundary = datetime.fromisoformat(find("Triggers/CalendarTrigger/StartBoundary"))
        expected = {
            "Principals/Principal/UserId": sid, "Principals/Principal/LogonType": "InteractiveToken",
            "Actions/Exec/Command": str(ENTRY), "Actions/Exec/WorkingDirectory": str(ROOT),
            "Triggers/CalendarTrigger/ScheduleByDay/DaysInterval": "1",
            "Triggers/CalendarTrigger/Repetition/Interval": "PT1M",
            "Triggers/CalendarTrigger/Repetition/Duration": "P1D",
            "Settings/MultipleInstancesPolicy": "IgnoreNew", "Settings/StartWhenAvailable": "true",
            "Settings/ExecutionTimeLimit": "PT0S",
        }
        if any(find(key) != value for key, value in expected.items()):
            raise ValueError("task settings do not match")
        logon_user = find("Triggers/LogonTrigger/UserId")
        if not isinstance(logon_user, str) or logon_user.casefold() not in {
                sid.casefold(), (user or sid).casefold()}:
            raise ValueError("unexpected logon trigger user")
        if (boundary.tzinfo is None or boundary.time().isoformat() != "00:00:00"
                or default("Principals/Principal/RunLevel", "LeastPrivilege") != "LeastPrivilege"
                or default("Settings/Enabled", "true") != str(enabled).lower()
                or default("Settings/WakeToRun", "false") != "false"
                or default("Settings/DisallowStartIfOnBatteries", "true") != "false"
                or default("Settings/StopIfGoingOnBatteries", "true") != "false"
                or default("Triggers/LogonTrigger/Enabled", "true") != "true"
                or default("Triggers/CalendarTrigger/Enabled", "true") != "true"
                or default("Triggers/CalendarTrigger/Repetition/StopAtDurationEnd", "false") != "false"):
            raise ValueError("task safety settings do not match")
    except (ET.ParseError, TypeError, ValueError) as exc:
        raise RuntimeError("mobile API task verification failed") from exc


def inspect(name, sid, *, enabled, user=None):
    verify(_run("schtasks.exe", "/query", "/tn", _name(name), "/xml"), sid, enabled=enabled, user=user)


def install(name, *, enable=True):
    task_name = _name(name)
    if not ENTRY.is_file() or not PYTHON.is_file():
        raise RuntimeError("mobile API launcher or Python is missing")
    user, sid = current_identity()
    xml = task_xml(sid, datetime.now().astimezone())
    verify(xml, sid, enabled=False)
    with tempfile.TemporaryDirectory(prefix="aq-mobile-task-") as directory:
        path = Path(directory) / "task.xml"
        path.write_bytes(xml)
        _run("schtasks.exe", "/create", "/tn", task_name, "/xml", str(path))
    inspect(name, sid, enabled=False, user=user)
    if enable:
        _run("schtasks.exe", "/change", "/tn", task_name, "/enable")
        try:
            inspect(name, sid, enabled=True, user=user)
        except RuntimeError as exc:
            try:
                _run("schtasks.exe", "/change", "/tn", task_name, "/disable")
            except RuntimeError as disable_error:
                raise RuntimeError(f"task verification failed and disabling failed: {disable_error}") from exc
            raise RuntimeError("enabled task verification failed; task disabled") from exc
    return enable


def remove(name):
    task_name = _name(name)
    _run("schtasks.exe", "/delete", "/tn", task_name, "/f")
    try:
        _run("schtasks.exe", "/query", "/tn", task_name, "/xml")
    except RuntimeError:
        return True
    raise RuntimeError("task still present after delete")


def main(argv=None):
    parser = argparse.ArgumentParser(description="AQuantAI mobile read-only API scheduled task")
    parser.add_argument("action", choices=("install", "verify", "remove"))
    parser.add_argument("--task-name", default=None)
    parser.add_argument("--disabled", action="store_true",
                        help="install disabled, or verify a disabled task")
    args = parser.parse_args(argv)
    name = args.task_name or TASK_PREFIX
    try:
        if args.action == "install":
            install(name, enable=not args.disabled)
        elif args.action == "remove":
            remove(name)
        else:
            user, sid = current_identity()
            inspect(name, sid, enabled=not args.disabled, user=user)
    except (ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    print("Mobile API task settings verified; the process itself, tailscale serve, "
          "and machine restart are not verified here.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
