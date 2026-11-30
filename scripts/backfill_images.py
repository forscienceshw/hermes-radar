#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把历史归档里被「每篇最多存 N 张配图」截掉的图补回来。

老归档的正文里，超限的图只剩一个空 <img>——读者看到的是 alt 文本，图没了。
快照和 metadata 里的原图地址都还在，脚本按 raw.html 重新对出「第几张图 → 哪个
地址」，下载后原位换回 <img>，metadata 一起更新。

对齐带一点推断成分（旧归档没留下清单），所以先跑 dry-run 看有多少条能对上；
对不上的（triage 删过节点、reader 被重建过）会明确跳过，绝不会把图填错位置。

    python scripts/backfill_images.py --dry-run              # 只统计，不联网
    python scripts/backfill_images.py --apply --limit-items 20 --per-item 40
    python scripts/backfill_images.py --apply                # 全量补（会吃磁盘和流量）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from app.db import Database  # noqa: E402
from app.paths import DB_PATH  # noqa: E402
from app.services.archive import _adopt_missing_images, backfill_images  # noqa: E402
from app.utils import json_loads  # noqa: E402

IMG_RE = re.compile(r"<img\b[^>]*>", re.I)


def missing_count(content: str) -> int:
    return sum(1 for tag in IMG_RE.findall(content) if "src=" not in tag)


def empty_in(path: Path) -> int:
    try:
        return missing_count(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return 0


async def refetch_one(db: Database, item_id: str) -> None:
    """重新抓一次原文，正文与 metadata 一起重建。

    对齐失败的老页面（triage 删过节点、reader 被重建过）没有可靠的位置信息，
    再猜下去只会把图填错。重新抓是这个情况下唯一诚实的修法；原文已删或遇到
    风控会抛异常，由调用方跳过。
    """
    from app.db import row_with_json
    from app.services.archive import archive_item
    row = db.one("SELECT * FROM items WHERE id=?", (item_id,))
    if not row:
        raise ValueError("条目不存在")
    item = row_with_json(row, "metadata_json", "tags_json", "analysis_json")
    result = await archive_item(item)
    db.update_archive(item_id, result)


async def run(args: argparse.Namespace) -> int:
    db = Database(DB_PATH)
    rows = db.query("""SELECT id,title,url,html_path,raw_path,metadata_json FROM items
        WHERE html_path IS NOT NULL AND html_path<>'' AND excluded_at IS NULL
        ORDER BY discovered_at DESC""")
    if args.limit_items:
        rows = rows[: args.limit_items]
    scanned = 0
    picked: list[tuple[object, int]] = []
    for row in rows:
        path = Path(row["html_path"])
        if not path.is_file():
            continue
        scanned += 1
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        count = missing_count(content)
        if count >= max(1, args.min_missing):
            picked.append((row, count))
    total = sum(count for _row, count in picked)
    print(f"扫描 {scanned} 条，{len(picked)} 条有空图，共 {total} 张")

    if not args.apply:
        aligned = 0
        aligned_images = 0
        for row, _count in picked:
            metadata = json_loads(row["metadata_json"], {}) or {}
            pending = _adopt_missing_images(dict(row), metadata, Path(row["html_path"]), write=False)
            if pending:
                aligned += 1
                aligned_images += len(pending)
        print(f"其中 {aligned} 条能按快照对上位置（共 {aligned_images} 张），"
              f"其余 {len(picked) - aligned} 条结构已变，脚本不会去猜。")
        for row, count in picked[:15]:
            print(f"  {count:4d}  {str(row['title'])[:60]}")
        print("这只是统计；加 --apply 才真正下载。")
        return 0

    done_items = done_images = failed_items = refetched = 0
    for row, _count in picked:
        try:
            result = await backfill_images(db, str(row["id"]), max_images=args.per_item, allow_adopt=True)
        except Exception as exc:                      # noqa: BLE001 - 单条失败不拖垮整批
            failed_items += 1
            print(f"! 失败  {str(row['title'])[:50]}：{exc}")
            continue
        done_items += 1
        done_images += int(result.get("saved") or 0)
        note = ""
        if args.refetch and empty_in(Path(row["html_path"])):
            try:
                await refetch_one(db, str(row["id"]))
                refetched += 1
                note = "  已重新抓原文"
            except Exception as exc:                  # noqa: BLE001 - 原文删了/风控就跳过
                note = f"  重新抓失败：{str(exc)[:60]}"
        print(f"+ {int(result.get('saved') or 0):4d}  剩 {int(result.get('remaining') or 0):4d}  "
              f"{str(row['title'])[:52]}{note}")
    print(f"共补下 {done_images} 张，处理 {done_items} 条，重新抓 {refetched} 条，失败 {failed_items} 条。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正下载并写回；默认只统计")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不联网（默认行为）")
    parser.add_argument("--limit-items", type=int, default=0, help="只看/只补最近 N 条")
    parser.add_argument("--per-item", type=int, default=40, help="每条最多补几张（默认 40）")
    parser.add_argument("--min-missing", type=int, default=1, help="空图少于几张的条目跳过")
    parser.add_argument("--refetch", action="store_true",
                        help="补不动的条目重新抓一次原文（会联网，原文已删的会自动跳过）")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
