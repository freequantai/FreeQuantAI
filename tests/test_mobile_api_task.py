# Copyright https://aquantai.hongsu.top/

"""手机端接口计划任务安装器的测试。

重点不是"能不能跑"，而是"装错了会不会安静地把端口摊到局域网"：任务只允许
127.0.0.1:8788 的启动器，且启动器里不许出现 0.0.0.0。
"""
from datetime import datetime, timezone

import pytest
import xml.etree.ElementTree as ET

from tools import mobile_api_task as task


SID = "S-1-5-21-1-2-3-1000"


def test_task_xml_has_expected_safety_properties():
    xml = task.task_xml(SID, datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc))
    task.verify(xml, SID, enabled=False)
    with pytest.raises(RuntimeError, match="verification failed"):
        task.verify(xml, SID, enabled=True)


@pytest.mark.parametrize("path,value", [
    ("Settings/MultipleInstancesPolicy", "Parallel"),
    ("Settings/ExecutionTimeLimit", "PT1H"),
    ("Settings/WakeToRun", "true"),
    ("Settings/StartWhenAvailable", "false"),
    ("Settings/DisallowStartIfOnBatteries", "true"),
    ("Triggers/CalendarTrigger/Repetition/Interval", "PT5M"),
    ("Triggers/CalendarTrigger/Repetition/StopAtDurationEnd", "true"),
    ("Principals/Principal/RunLevel", "HighestAvailable"),
    ("Actions/Exec/Command", "wrong"),
    ("Triggers/LogonTrigger/UserId", "S-1-5-21-999"),
])
def test_task_verifier_rejects_changes(path, value):
    root = ET.fromstring(task.task_xml(SID, datetime(2026, 12, 6, tzinfo=timezone.utc)))
    root.find("/".join(task.PREFIX + part for part in path.split("/"))).text = value
    with pytest.raises(RuntimeError, match="verification failed"):
        task.verify(ET.tostring(root), SID, enabled=False)


@pytest.mark.parametrize("name", ["../bad", "OtherServiceTask", "AQuantAIMobileAPI\\other"])
def test_invalid_task_names_rejected(name):
    with pytest.raises(ValueError, match="task name"):
        task._name(name)


def test_launcher_stays_on_loopback():
    assert task.ENTRY.is_file()
    raw = task.ENTRY.read_bytes()
    assert all(byte < 128 for byte in raw), "启动器必须是纯 ASCII，否则 GBK 控制台会吃掉字符"
    assert b"\r\n" in raw, "cmd 需要 CRLF"
    script = raw.decode("ascii")
    assert "--host 127.0.0.1 --port 8788" in script
    assert "0.0.0.0" not in script, "不能为了手机就把端口摊到局域网；出口走 tailscale serve"
    assert "tools\\mobile_api.py" in script
    assert "mobile_token.txt" in script


def test_install_verifies_before_enabling(monkeypatch, tmp_path):
    monkeypatch.setattr(task, "ENTRY", tmp_path / "entry.cmd")
    monkeypatch.setattr(task, "PYTHON", tmp_path / "python.exe")
    task.ENTRY.touch()
    task.PYTHON.touch()
    monkeypatch.setattr(task, "current_identity", lambda: ("test\\user", SID))
    calls = []

    def run(*command):
        calls.append(command)
        if "/query" in command:
            raise RuntimeError("mismatch")
        return ""

    monkeypatch.setattr(task, "_run", run)
    with pytest.raises(RuntimeError, match="mismatch"):
        task.install("AQuantAIMobileAPI_Test")
    assert any("/create" in call for call in calls)
    assert not any("/enable" in call for call in calls)


def test_install_disables_task_if_post_enable_verification_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(task, "ENTRY", tmp_path / "entry.cmd")
    monkeypatch.setattr(task, "PYTHON", tmp_path / "python.exe")
    task.ENTRY.touch()
    task.PYTHON.touch()
    monkeypatch.setattr(task, "current_identity", lambda: ("test\\user", SID))
    calls = []
    monkeypatch.setattr(task, "_run", lambda *command: calls.append(command))

    def inspect(name, sid, *, enabled, user):
        if enabled:
            raise RuntimeError("mismatch")

    monkeypatch.setattr(task, "inspect", inspect)
    with pytest.raises(RuntimeError, match="task disabled"):
        task.install("AQuantAIMobileAPI_Test")
    assert any("/enable" in call for call in calls)
    assert any("/disable" in call for call in calls)
