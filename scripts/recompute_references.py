"""Пересчет эталонов baseline_total в условиях оценки арены.

Эталон примера это время baseline на нем. Оно включает процессорное время, поэтому зависит от
условий замера (ADR-0009). Скрипт берет два прогона baseline через оценщик арены, где каждый
пример идет в отдельном контейнере runner, и записывает в эталон среднее геометрическое двух
времен. Число операций и хеш итоговой папки обязаны совпасть со старым эталоном, иначе это не
тот же baseline и скрипт падает.

uv run python scripts/recompute_references.py --data old.jsonl --runs run-a.json run-b.json --out new.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path


def report_totals(path: Path) -> dict[str, dict]:
    record = json.loads(path.read_text())
    if record.get("status") != "FINISHED":
        raise ValueError(f"{path}: прогон не завершен")
    return {item["example_id"]: json.loads(item["answer"]) for item in record["examples"]}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--runs", type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    runs = [report_totals(path) for path in args.runs]
    lines = []
    shifts = []
    for line in args.data.read_text().splitlines():
        if not line.strip():
            continue
        example = json.loads(line)
        reference = json.loads(example["reference"])
        totals = []
        for run in runs:
            report = run[example["id"]]
            if not report.get("ok") or report.get("violations"):
                raise ValueError(f"{example['id']}: baseline с нарушением")
            if report["ops"] != reference["ops"] or report["final_digest"] != reference["final_digest"]:
                raise ValueError(f"{example['id']}: операции или итоговая папка не совпали с эталоном")
            totals.append(float(report["total"]))
        new_total = math.exp(sum(math.log(t) for t in totals) / len(totals))
        shifts.append(math.log2(reference["baseline_total"] / new_total))
        reference["baseline_total"] = new_total
        example["reference"] = json.dumps(reference, ensure_ascii=False, sort_keys=True)
        lines.append(json.dumps(example, ensure_ascii=False))
    args.out.write_text("\n".join(lines) + "\n")
    print(json.dumps({
        "examples": len(lines),
        "runs": len(runs),
        "old_vs_new_geomean": 2 ** (sum(shifts) / len(shifts)),
    }))


if __name__ == "__main__":
    main()
