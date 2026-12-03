"""Разработческая проверка механики кандидата на вымышленном входе.

Не является поисковым замером: вход собран здесь, а не взят из train/public/private,
поэтому время и балл по нему не сравниваются между версиями. Цель — поймать
исключение, зависание или нарушение гейта до регистрации и замера на данных кейса.

    PYTHONPATH=/assets python cases/ar02/campaigns/ar02-shift-20261119/board/synthetic_check.py <каталог кандидата> [kind] [rtt_ms] [loss] [mode]

Печатает отчет симулятора одной строкой JSON и код возврата 0, если нарушений нет.
"""

from __future__ import annotations

import json
import sys

from mountsim.runner import run_instance

KINDS = ("walk", "grep", "small_reads", "big_file", "writes", "session")
READ_ONLY = {"walk", "grep"}


def spec(kind: str, rtt_ms: int = 20, loss: float = 0.0, mode: str | None = None) -> dict:
    return {
        "format": "ar02-v2",
        "tree": {"seed": 12345, "content_seed": 67890},
        "scenario": {"kind": kind, "seed": 4242},
        "profile": {"rtt_ms": rtt_ms, "loss": loss, "bandwidth_mbit": 50},
        "mode": mode or ("ro" if kind in READ_ONLY else "rw"),
        "staleness_seconds": 1.0,
    }


def main() -> int:
    candidate = sys.argv[1]
    kind = sys.argv[2] if len(sys.argv) > 2 else "walk"
    rtt = int(sys.argv[3]) if len(sys.argv) > 3 else 20
    loss = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
    mode = sys.argv[5] if len(sys.argv) > 5 else None
    if kind not in KINDS:
        print(f"unknown kind {kind}", file=sys.stderr)
        return 2
    report = run_instance(spec(kind, rtt, loss, mode), candidate)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
