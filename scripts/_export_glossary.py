"""一次性导出：本公司翻译词汇库 → 统一长表（xlsx + csv）。"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import openpyxl

from backend.glossary.loader import GlossaryManager

SRC = Path("data/glossary.xlsx")
OUT_DIR = Path("exports")
HEADERS = ["源语言", "源词", "目标语言", "译文", "音标", "词性", "分类", "来源"]
DATE_TAG = "2026-11-26"
PAIRS = (("zh", "en"), ("zh", "ja"), ("en", "ja"))


def main():
    glossary = GlossaryManager()
    total = glossary.load_excel(SRC)
    rows, seen = [], set()
    for entry in glossary.entries:
        langs = {"zh": entry.zh, "en": entry.en,
                 "ja": entry.ja_kata or entry.ja_hira}
        for a, b in PAIRS:
            if not (langs[a] and langs[b]):
                continue
            for src, tgt in ((a, b), (b, a)):
                row = (src, langs[src], tgt, langs[tgt],
                       entry.phonetic or "", entry.pos or "",
                       entry.category or "", entry.source or "")
                if row in seen:
                    continue
                seen.add(row)
                rows.append(row)

    OUT_DIR.mkdir(exist_ok=True)
    xlsx_path = OUT_DIR / f"glossary_long_{DATE_TAG}.xlsx"
    csv_path = OUT_DIR / f"glossary_long_{DATE_TAG}.csv"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "词汇术语"
    ws.append(HEADERS)
    for row in rows:
        ws.append(list(row))
    for column, width in zip("ABCDEFGH", (10, 40, 10, 40, 24, 12, 14, 18)):
        ws.column_dimensions[column].width = width
    ws.freeze_panes = "A2"
    wb.save(xlsx_path)

    with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADERS)
        writer.writerows(rows)

    per_dir = {}
    for row in rows:
        key = row[0] + "->" + row[2]
        per_dir[key] = per_dir.get(key, 0) + 1
    print(f"entries={total} rows={len(rows)}")
    print("per_direction", sorted(per_dir.items()))
    print(xlsx_path, csv_path)


if __name__ == "__main__":
    main()
