# Copyright https://aquantai.hongsu.top/

"""纸面盘账本自检：**台账与净值库是不是一一对应、每一行内部是不是平的**。只读。

为什么需要它：纸面盘最容易坏的方式不报错。`record_equity` 是 upsert，两个进程先后
写同一天，谁也不会报错，只是把那一行覆盖成另一个数；`paper_step` 推进到一半崩掉，
库里多一天、台账少一行，事后读起来像"那天没跑"，可那一天的分明已经算过。这些都不
会进 `fetch.log`，也不会让任何测试变红——它们只在这两处产物的**对照**里露头。

台账为什么可以当证词：它的规矩是"追加、事后不许改"（见 `paper_journal.md` 抬头）。
所以"库里有一天、台账里没有""台账里同一天两行""两边的最后一天不一样"，都只有一个
解释：中间出过事。每一行内部还有一条算术恒等式 `总资产 = 现金 + 持仓市值`，以及
一条由各行反推出的初始本金必须处处相同——破了任何一条，那一行的数就不是同一次算出来的。

用法：
    py.cmd tools/paper_check.py                          # 生产账本
    py.cmd tools/paper_check.py --config data_store/_drill.yaml
    py.cmd tools/paper_check.py --config data_store/paper.yaml --tail 10

退出码：0 = 全对；1 = 有对不上的地方（逐条打出来）；2 = 台账或库读不到。
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import load_settings                  # noqa: E402
from database.db import Database                         # noqa: E402
from tools import paper_step                             # noqa: E402

DEFAULT_CONFIG = "data_store/paper.yaml"
TAGS = {"当日", "回填"}
TOLERANCE = 0.011          # 分位数四舍五入到分，两处进位最多差一分钱
BASE_SPREAD = 10.0         # 累计涨幅只印到 0.01%，5 万本金上就是 5 元——这一条只抓数量级的错
POOL_AND_RANK = re.compile(r"池\s*([\d,]+)\s*/\s*名次\s*([\d,]+)")


def read_journal(path: Path) -> list[dict]:
    """台账里的数据行。表头与说明行不是 `| 20…` 开头，跳过。"""
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| 20"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        rows.append({
            "day": date.fromisoformat(cells[0]),
            "tag": cells[1],
            "total": float(cells[2].replace(",", "")),
            "cum": float(cells[3].rstrip("%")) / 100.0,
            "cash": float(cells[4].replace(",", "")),
            "market": float(cells[5].replace(",", "")),
            "trades": int(cells[6]),
            "holds": int(cells[7]),
            "note": cells[8] if len(cells) > 8 else "",
        })
    return rows


def equity_days(database_path: Path) -> list[date]:
    database = Database.open(database_path)
    try:
        rows = database.conn.execute(
            "SELECT trade_date FROM daily_equity ORDER BY trade_date").fetchall()
    finally:
        database.close()
    return [date.fromisoformat(str(row[0])[:10]) for row in rows]


def audit(journal: list[dict], ledger: list[date]) -> list[str]:
    """把两处产物对一遍。返回问题清单，空清单＝对得上。

    **这里只放"唯一解释是出过事"的判据。** "今天该不该有新的一天"属于排期，不在这里；
    这里问的是：已经写下的东西，彼此是否还认得出是同一次运行。
    """
    problems: list[str] = []
    if not journal:
        return ["台账里一行数据都没有"]
    if not ledger:
        return ["净值库里一行都没有"]

    seen: set[date] = set()
    for index, row in enumerate(journal):
        day = row["day"]
        if day in seen:
            problems.append(f"{day}：台账里出现了两行（同一天只该有一次推进）")
        seen.add(day)
        if index and day <= journal[index - 1]["day"]:
            problems.append(f"{day}：台账日期不严格递增（上一行是 {journal[index - 1]['day']}）")
        if row["tag"] not in TAGS:
            problems.append(f"{day}：性质写成了「{row['tag']}」，只允许 {'/'.join(sorted(TAGS))}")
        gap = row["total"] - (row["cash"] + row["market"])
        if abs(gap) > TOLERANCE:
            problems.append(f"{day}：总资产 {row['total']:,.2f} ≠ 现金 {row['cash']:,.2f}"
                            f" + 市值 {row['market']:,.2f}（差 {gap:+,.2f}）")
        if row["total"] <= 0:
            problems.append(f"{day}：总资产是 {row['total']:,.2f}")
        counts = POOL_AND_RANK.search(row["note"])
        if counts and min(int(part.replace(",", "")) for part in counts.groups()) <= 0:
            problems.append(f"{day}：池/名次里有 0——那一天是空转，不该落账")

    # 各行反推出的初始本金必须相同：不同就是两套计算混进了一本账。
    # 这条判据是粗的：累计涨幅只印到 0.01%，5 万本金上就是 5 元，所以它抓的是
    # "总资产与累计涨幅根本不是一个数对推出来的"，不是分级小数。
    bases = [row["total"] / (1.0 + row["cum"]) for row in journal]
    if max(bases) - min(bases) > BASE_SPREAD:
        problems.append(f"反推的初始本金不一致：{min(bases):,.2f} ~ {max(bases):,.2f}"
                        "——累计涨幅与总资产不是同一次算出来的")

    # 台账必须是净值库的后缀，且逐日对齐。**只比台账声称覆盖的那一段**：
    # 台账之前的日子是 `main.py --trade` 写的，没有台账行，把它们列出来是噪音。
    if ledger[-len(journal):] != [row["day"] for row in journal]:
        window = [day for day in ledger if day >= journal[0]["day"]]
        known = set(ledger)
        missing = [day for day in window if day not in seen]
        extra = [day for day in seen if day not in known]
        if missing:
            problems.append(f"库里有、台账里没有：{', '.join(str(d) for d in missing[:5])}"
                            + (" …" if len(missing) > 5 else ""))
        if extra:
            problems.append(f"台账有、库里没有：{', '.join(str(d) for d in extra[:5])}"
                            + (" …" if len(extra) > 5 else ""))
        if not missing and not extra:
            problems.append("日期集合对得上，但台账比库里多出重复行（顺序/对齐不对）")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="纸面盘账本自检（只读）")
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"纸面盘配置，缺省 {DEFAULT_CONFIG}")
    parser.add_argument("--journal", default=None, help="台账路径，缺省按账本名推")
    parser.add_argument("--tail", type=int, default=3, help="末几行明细，缺省 3")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    journal_path = paper_step.journal_for(settings, args.journal)
    database_path = Path(settings.paths.database)
    book = paper_step.book_name(settings)
    print(f"自检：{book}（配置 {Path(args.config).name}）")
    print(f"  台账：{journal_path}")
    print(f"  账本：{database_path}")

    if not journal_path.exists() or not database_path.exists():
        missing = journal_path if not journal_path.exists() else database_path
        print(f"[失败] 读不到 {missing}")
        return 2

    journal = read_journal(journal_path)
    ledger = equity_days(database_path)
    problems = audit(journal, ledger)

    if journal and ledger:
        print(f"  台账 {len(journal)} 行（{journal[0]['day']} ~ {journal[-1]['day']}）"
              f"  净值库 {len(ledger)} 行（{ledger[0]} ~ {ledger[-1]}）")
    if args.tail > 0:
        for row in journal[-args.tail:]:
            print(f"    {row['day']} {row['tag']}  {row['total']:,.2f}  "
                  f"现金 {row['cash']:,.2f} + 市值 {row['market']:,.2f}  持仓 {row['holds']}")

    if problems:
        print(f"[失败] {len(problems)} 处对不上：")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("[完成] 台账与净值库逐日对齐，每行内部平账")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
