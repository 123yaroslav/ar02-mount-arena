"""Кривая эволюции и AUC проверочной кампании по правилу арены ревизии 7cb90b8.

Журнал это JSONL, одна запись на предложенное решение.
{"order": 1, "id": "r1-c1", "parents": ["baseline"], "public_v1": 23.2, "valid_v1": true, ...}

Правило из common/search-history.md арены. Точки идут по номеру регистрации решения от 1 до
лимита, качество в точке i это лучший public-балл среди решений 1..i. AUC равна сумме качеств
по всем точкам (right_step), baseline и точки ноль нет. Кандидат с нарушением получает балл 0,
это обычный балл метрики. Если у решения балла нет, полная AUC не считается.
Основная кампания считает то же самое штатной командой evaluator.search curve.

uv run python scripts/curve.py results/validation-opus/journal.jsonl --limit 4 --key public_v1 --valid-key valid_v1 --out results/figures/curve_validation_v1.png
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

INK, MUTED, GRID, SURFACE, SERIES = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb", "#2a78d6"


def score_of(entry: dict, key: str, valid_key: str) -> float | None:
    if entry.get(key) is None:
        return None
    return float(entry[key]) if entry.get(valid_key) else 0.0


def curve(entries: list[dict], limit: int, key: str, valid_key: str) -> dict:
    by_order = {int(e["order"]): e for e in entries}
    best = None
    points = []
    missing = []
    for i in range(1, limit + 1):
        entry = by_order.get(i)
        score = score_of(entry, key, valid_key) if entry else None
        if score is None:
            missing.append(i)
        elif best is None or score > best:
            best = score
        points.append({"proposal": i, "id": entry["id"] if entry else None, "score": score, "quality": None if missing else best})
    complete = not missing
    auc = sum(p["quality"] for p in points) if complete else None
    return {"key": key, "limit": limit, "complete": complete, "missing_proposals": missing, "points": points,
            "auc": auc, "mean_quality": auc / limit if complete else None, "final_quality": best}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("journal", type=Path)
    p.add_argument("--limit", type=int, required=True)
    p.add_argument("--key", required=True, help="поле журнала с качеством, например public_v1")
    p.add_argument("--valid-key", required=True, help="поле журнала с допуском, например valid_v1")
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    entries = [json.loads(line) for line in a.journal.read_text().splitlines() if line.strip()]
    result = curve(entries, a.limit, a.key, a.valid_key)
    print(json.dumps(result, ensure_ascii=False))
    if a.out:
        xs = [pt["proposal"] for pt in result["points"]]
        ys = [pt["quality"] if pt["quality"] is not None else float("nan") for pt in result["points"]]
        fig, ax = plt.subplots(figsize=(6.5, 3.6), dpi=160)
        fig.patch.set_facecolor(SURFACE)
        ax.set_facecolor(SURFACE)
        ax.step(xs, ys, where="post", color=SERIES, linewidth=2)
        for pt in result["points"]:
            if pt["score"] is None:
                continue
            ax.plot([pt["proposal"]], [pt["score"]], marker="o", markersize=7, color=SERIES if pt["score"] > 0 else MUTED,
                    markeredgecolor=SURFACE, markeredgewidth=2)
            ax.annotate(pt["id"], (pt["proposal"], pt["score"]), textcoords="offset points", xytext=(6, -12), fontsize=7, color=MUTED)
        ax.set_xlabel("номер зарегистрированного решения", color=MUTED, fontsize=8)
        ax.set_ylabel(f"лучший {a.key}, ускорение", color=MUTED, fontsize=8)
        ax.set_xticks(xs)
        ax.grid(color=GRID, linewidth=0.6)
        for side in ["top", "right"]:
            ax.spines[side].set_visible(False)
        for side in ["left", "bottom"]:
            ax.spines[side].set_color(GRID)
        ax.tick_params(colors=MUTED, labelsize=8, length=0)
        ax.set_ylim(bottom=0)
        fig.tight_layout(pad=1.2)
        a.out.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(a.out, facecolor=SURFACE)


if __name__ == "__main__":
    main()
