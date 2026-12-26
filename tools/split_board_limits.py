# Copyright https://aquantai.hongsu.top/

"""把 `star_limit` 与 `bse_limit` 分开：§9.1 的表是科创板 20%、北交所 30%。

config 里一直只有一张 `star_limit: 0.3`，注释写"科创板 ±30%"——两个板块被塞进一个键，
值还是科创板的错值。池子不含这两个板块，所以从来没被数据撞见过；但候选表现已按板块
分开给了 20%，撮合侧还按 30% 的话，同一只 688 在两边属于不同的制度。

脚本做三件事，都是**可重放**的文本替换：
1. `star_limit: 0.3x` → `star_limit: 0.2`，并在下一行插入 `bse_limit: 0.3`；
2. 已经改过的文件（有 bse_limit）跳过，所以跑两次结果一样；
3. 打印每个文件改了什么，改完由 `core.settings` 的校验兜底。

    python tools/split_board_limits.py --apply
"""
import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERN = re.compile(r"^(?P<indent>[ \t]*)star_limit:\s*(?P<value>[0-9.]+)(?P<tail>.*)$",
                     re.MULTILINE)


def rewrite(text: str) -> tuple[str, str]:
    """返回（新文本, 说明）。已经有 bse_limit 的文件不动，所以跑两次结果一样。"""
    if "bse_limit" in text:
        return text, "已有 bse_limit，跳过"

    match = PATTERN.search(text)
    if match is None:
        return text, "没有 star_limit 行，跳过"
    old = match.group("value")
    indent = match.group("indent")
    # 整行换掉：原来的值与注释都是错的（科创板不是 30%），留着注释会误导后来的人。
    new_line = (f"{indent}star_limit: 0.20            # 科创板 ±20%（9.1；本方案股票池不含）\n"
                f"{indent}bse_limit: 0.30             # 北交所 ±30%（9.1；本方案股票池不含）")
    text = text[:match.start()] + new_line + text[match.end():]
    return text, f"star_limit {old} → 0.20，新增 bse_limit 0.30"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="写回文件；不给只看")
    args = parser.parse_args()

    targets = [ROOT / "config.yaml", *sorted((ROOT / "data_store").glob("*.yaml"))]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        new, note = rewrite(text)
        changed = new != text
        print(f"{path.relative_to(ROOT)!s:<34}{note}")
        if changed and args.apply:
            path.write_text(new, encoding="utf-8")
    if not args.apply:
        print("\n（只看不写。要写回加 --apply）")


if __name__ == "__main__":
    main()
