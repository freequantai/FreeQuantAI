# Copyright https://aquantai.hongsu.top/

"""把 data_store/paper.yaml 里那几个路径改到当前这台机器上。

    python deploy/fix_paper_paths.py                 # 改到 /opt/aquantai
    python deploy/fix_paper_paths.py --root /srv/aq  # 改到别处
    python deploy/fix_paper_paths.py --check         # 只看要改什么，不落盘

为什么要有这个脚本，而不是直接手改那四行：

`data_store/paper.yaml` 是从 `data_store/bt_band_d.yaml` 生成的（见 `logs/_mk_live_cfg.py`），
其中 `paths` 四项写的是绝对路径。搬机器时只该动这四个值——**行尾注释、缩进、
其余每一个字符都必须逐字保留**，因为这份文件与回测配置的差异本身是被结算过的结论
（9.3a / 10.3a），重排一次 yaml 就等于换了份配置。

所以这里按行替换值本身，不 dump yaml。`--check` 只报告、不写盘。
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import yaml

KEYS = ("data_store", "reports", "database", "raw_cache")
LINE = re.compile(
    r"^(?P<head>\s+(?:" + "|".join(KEYS) + r"):\s*)(?P<value>\S+)(?P<tail>.*)$")
WINDOWS_PREFIX = re.compile(r"^[A-Za-z]:/AQuantAI/")


def rewrite(text: str, root: Path) -> tuple[str, list[tuple[str, str, str]]]:
    """返回（新文本，改动清单）。值后面跟注释的行也要认。"""
    changed: list[tuple[str, str, str]] = []
    lines: list[str] = []
    for raw in text.splitlines(keepends=True):
        match = LINE.match(raw.rstrip("\n"))
        if not match:
            lines.append(raw)
            continue
        value = WINDOWS_PREFIX.sub(f"{root}/", match.group("value").replace("\\", "/"))
        if value == match.group("value"):
            lines.append(raw)
            continue
        key = match.group("head").split(":")[0].strip()
        changed.append((key, match.group("value"), value))
        new_line = f"{match.group('head')}{value}{match.group('tail')}"
        lines.append(new_line + "\n" if raw.endswith("\n") else new_line)
    return "".join(lines), changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把 paper.yaml 的路径改到本机")
    parser.add_argument("--root", default="/opt/aquantai", help="项目根目录")
    parser.add_argument("--config", default="data_store/paper.yaml", help="配置文件（相对根目录）")
    parser.add_argument("--check", action="store_true", help="只报告，不写盘")
    args = parser.parse_args(argv)

    root = Path(args.root)
    path = root / args.config if not Path(args.config).is_absolute() else Path(args.config)
    text = path.read_text(encoding="utf-8")
    new_text, changed = rewrite(text, root)

    if not changed:
        print(f"{path}：四个路径已经指向 {root}，不用改")
    for key, old, new in changed:
        print(f"  {key:<12} {old}  →  {new}")
    if args.check:
        return 0

    path.write_text(new_text, encoding="utf-8")

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for key in KEYS:
        value = str(data["paths"][key])
        if not value.startswith(f"{root}/"):
            raise SystemExit(f"{key} 还不是绝对路径：{value}")
        print(f"  已就位 {key:<12} {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
