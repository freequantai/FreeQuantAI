# Copyright https://aquantai.hongsu.top/

"""计划任务的无窗口启动器（2026-12-06）。

Windows 计划任务在"仅在用户登录时运行"（InteractiveToken）下启动控制台程序
（cmd.exe / powershell.exe）时会分配一个控制台——用户桌面上就是一闪一闪的黑框。
项目里九条任务每天都在跑，其中四条还是"每 1 分钟重复一次"的自愈触发，闪得最凶。

这个文件必须用 **pythonw.exe** 跑：GUI 子系统，进程本身不分配控制台；再由它用
`CREATE_NO_WINDOW` 拉起真正的启动脚本。两件事不能省：

1. **要等子进程结束**（`subprocess.run`，不是 `Popen` 后立刻返回）。任务的
   `MultipleInstances = IgnoreNew` 靠"上一个实例还在跑"来抑制重复触发；启动器
   一返回实例就没了，每 1 分钟会再叠一个新进程（端口冲突、日志成片）。
2. **cwd 固定到工程根**。原来的动作里，`AQuantAI 纸面盘` 的工作目录是空的——
   统一在根目录起，相对路径才一致。

用法（计划任务里的"操作"）：

    D:\\AQuantAI\\.venv\\Scripts\\pythonw.exe  D:\\AQuantAI\\tools\\hidden_task.py  <原始命令> [参数...]

原始命令是 `.cmd` / `.bat` 时自动补 `cmd.exe /c`；退出码原样透传，与原来把
`.cmd` 直接当动作时一致（0 = 成功，非 0 = 这一跳失败、等下一次重复触发）。

排错：启动器自身起不来子进程时，往 `logs/hidden_task.log` 记一行；子进程自己的
日志仍然由各自的 .cmd 写到原来的位置，这里不重复接管。
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
ROOT = Path(__file__).resolve().parent.parent


def _log(text: str) -> None:
    try:
        path = ROOT / "logs" / "hidden_task.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}\n")
    except OSError:
        pass                    # 记不下来也不能让任务本身失败


def main(argv: list[str]) -> int:
    if not argv:
        _log("没有给要跑的命令")
        return 2
    target, extra = argv[0], argv[1:]
    if target.lower().endswith((".cmd", ".bat")):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", target, *extra]
    else:
        command = [target, *extra]
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        return subprocess.run(command, cwd=str(ROOT), creationflags=flags).returncode
    except OSError as exc:
        _log(f"{target} 起不来：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
