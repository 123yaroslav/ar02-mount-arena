"""Сводка train-результата: агрегат, разбивка по сценарию/RTT/потерям, нарушения.

    uv run python cases/ar02/campaigns/ar02-shift-20261119/board/train_report.py <result.json> [--worst N]

Читает JSON, сохранённый `evaluator.train result --output`. Печатает score агрегатора,
ресурсы и таблицы среднего log2-ускорения, переведённого обратно в кратность.
"""

from __future__ import annotations

import collections
import json
import sys


def speedup(scores: list[float]) -> float:
    return 2 ** (sum(scores) / len(scores)) if scores else float("nan")


def table(title: str, groups: dict, scores: dict) -> None:
    print(f"== {title} ==")
    for key in sorted(groups, key=str):
        values = [scores[i] for i in groups[key]]
        print(f"{str(key):<22} n={len(values):<4} speedup={speedup(values):.3f}")


def main() -> int:
    path = sys.argv[1]
    worst = 5
    if "--worst" in sys.argv:
        worst = int(sys.argv[sys.argv.index("--worst") + 1])
    data = json.load(open(path))
    metrics = data.get("metrics", {})
    print(f"status={data.get('status')} aggregate={metrics.get('score')}")
    print(
        f"solver_tokens={metrics.get('solver_tokens')} solver_seconds={metrics.get('solver_seconds')} "
        f"judge_tokens={metrics.get('judge_tokens')} judge_seconds={metrics.get('judge_seconds')} "
        f"wall_seconds={metrics.get('wall_seconds')}"
    )
    examples = data.get("examples", [])
    scores = {index: float(item["score"]) for index, item in enumerate(examples)}
    groups: dict[str, dict] = {"kind": {}, "rtt": {}, "loss": {}, "kind x rtt x loss": {}}
    violations = []
    for index, item in enumerate(examples):
        stats = item.get("statistics", {})
        if not stats.get("valid"):
            violations.append((item.get("example_id"), stats.get("reason")))
        kind, rtt, loss = stats.get("kind"), stats.get("rtt_ms"), stats.get("loss")
        groups["kind"].setdefault(kind, []).append(index)
        groups["rtt"].setdefault(rtt, []).append(index)
        groups["loss"].setdefault(loss, []).append(index)
        groups["kind x rtt x loss"].setdefault((kind, rtt, loss), []).append(index)
    for title in ("kind", "rtt", "loss", "kind x rtt x loss"):
        table(title, groups[title], scores)
    if violations:
        print(f"== violations ({len(violations)}) ==")
        for example_id, reason in violations[:worst]:
            print(f"{example_id}: {reason}")
    else:
        print("== violations: none ==")
    ordered = sorted(enumerate(examples), key=lambda pair: float(pair[1]["score"]))
    print(f"== worst {worst} ==")
    for index, item in ordered[:worst]:
        stats = item.get("statistics", {})
        print(
            f"{item.get('example_id')}: score={float(item['score']):.3f} "
            f"total={stats.get('total')} fs_wait={stats.get('fs_wait')} cpu={stats.get('cpu')} "
            f"baseline={stats.get('baseline_total')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
