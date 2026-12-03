"""Проверка, что механизм оптимистичной записи действительно исполняется.

    PYTHONPATH=/assets python board/mech_check.py <каталог кандидата>

Запускает один вымышленный вход `writes` и печатает из отчёта симулятора число
сообщений в обе стороны и ожидание по видам операций. Это проверка механики, а не
поисковый замер: вход собран здесь, время не сравнивается с другими версиями.
"""

from __future__ import annotations

import json
import sys

from mountsim.runner import run_instance


def main() -> int:
    candidate = sys.argv[1]
    spec = {
        "format": "ar02-v2",
        "tree": {"seed": 11, "content_seed": 22},
        "scenario": {"kind": "writes", "seed": 33},
        "profile": {"rtt_ms": 200, "loss": 0.0, "bandwidth_mbit": 50},
        "mode": "rw",
        "staleness_seconds": 1.0,
    }
    report = run_instance(spec, candidate)
    print(json.dumps({
        "ok": report.get("ok"),
        "violations": report.get("violations")[:1],
        "ops": report.get("ops"),
        "fs_wait": report.get("fs_wait"),
        "cpu": report.get("cpu_client", 0) + report.get("cpu_server", 0),
        "total": report.get("total"),
        "by_op": report.get("by_op"),
        "traffic": report.get("traffic"),
    }, ensure_ascii=False, indent=1))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
