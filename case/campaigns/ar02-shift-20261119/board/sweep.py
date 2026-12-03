"""Разработческий sweep на вымышленных деревьях: только поиск нарушений.

    PYTHONPATH=/assets python board/sweep.py <каталог кандидата> [сиды...]

Входы собраны здесь и не взяты из train/public/private, поэтому время и балл по
ним не сравниваются между версиями (правило `cases/ar02/prompts/README.md`). Цель
одна: поймать исключение, зависание или нарушение гейта до регистрации.
"""

from __future__ import annotations

import json
import sys

from mountsim.runner import run_instance

KINDS = ("walk", "grep", "small_reads", "big_file", "writes", "session")
READ_ONLY = {"walk", "grep"}
PROFILES = ((1, 0.0), (20, 0.0), (80, 0.01), (200, 0.0), (200, 0.01))


def spec(kind: str, tree: int, content: int, scenario: int, rtt: int, loss: float) -> dict:
    return {
        "format": "ar02-v2",
        "tree": {"seed": tree, "content_seed": content},
        "scenario": {"kind": kind, "seed": scenario},
        "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50},
        "mode": "ro" if kind in READ_ONLY else "rw",
        "staleness_seconds": 1.0,
    }


def main() -> int:
    candidate = sys.argv[1]
    trees = [(11, 22), (33, 44), (555, 666)]
    if len(sys.argv) > 2:
        trees = [(int(value), int(value) + 1) for value in sys.argv[2:]]
    bad = 0
    runs = 0
    for tree, content in trees:
        for kind in KINDS:
            for rtt, loss in PROFILES:
                runs += 1
                report = run_instance(spec(kind, tree, content, tree + rtt, rtt, loss), candidate)
                if not report.get("ok"):
                    bad += 1
                    print(json.dumps({
                        "tree": tree, "kind": kind, "rtt": rtt, "loss": loss,
                        "violations": report.get("violations")[:1],
                    }, ensure_ascii=False), flush=True)
    print(json.dumps({"runs": runs, "violations": bad}, ensure_ascii=False))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
