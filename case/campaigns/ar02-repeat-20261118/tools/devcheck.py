"""Разработческая проверка механики кандидата на вымышленном входе.

Не поисковый замер: вход собран здесь, а не взят из train, public или private.
Цель — поймать исключение, нарушение гейта или зависание до регистрации версии.

    PYTHONPATH=/assets uv run python cases/ar02/campaigns/ar02-repeat-20261118/tools/devcheck.py \
        cases/ar02/ways/<кандидат> [kind ...]

`run_instance` использует spawn, поэтому все прогоны идут из этого файла с
`if __name__ == "__main__"`, а не из stdin или `-c`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mountsim.runner import run_instance

# Вымышленные деревья и сценарии. Сиды и размеры не совпадают с данными кейса.
TREES = {
    "tiny": {"seed": 11101, "content_seed": 22201},
    "small": {"seed": 11102, "content_seed": 22202},
    "medium": {"seed": 11103, "content_seed": 22203},
}
PROFILES = {
    "fast": {"rtt_ms": 2, "loss": 0.0, "bandwidth_mbit": 50},
    "slow": {"rtt_ms": 150, "loss": 0.0, "bandwidth_mbit": 50},
    "lossy": {"rtt_ms": 60, "loss": 0.02, "bandwidth_mbit": 20},
}
CASES = [
    ("walk", "ro", "medium", "fast"),
    ("walk", "ro", "medium", "slow"),
    ("grep", "ro", "small", "fast"),
    ("grep", "ro", "small", "lossy"),
    ("small_reads", "rw", "small", "fast"),
    ("small_reads", "rw", "small", "lossy"),
    ("big_file", "rw", "medium", "slow"),
    ("writes", "rw", "tiny", "fast"),
    ("writes", "rw", "tiny", "lossy"),
    ("session", "rw", "small", "slow"),
]


def spec_for(kind: str, mode: str, tree: str, profile: str, seed: int) -> dict:
    return {
        "format": "ar02-v2",
        "tree": dict(TREES[tree]),
        "scenario": {"kind": kind, "seed": seed},
        "profile": dict(PROFILES[profile]),
        "mode": mode,
        "staleness_seconds": 1.0,
    }


def main() -> int:
    candidate = Path(sys.argv[1]).resolve()
    wanted = set(sys.argv[2:])
    failures = 0
    for index, (kind, mode, tree, profile) in enumerate(CASES):
        if wanted and kind not in wanted:
            continue
        spec = spec_for(kind, mode, tree, profile, seed=70000 + index)
        report = run_instance(spec, candidate)
        ok = report.get("ok") is True and not report.get("violations")
        total = report.get("total")
        print(
            json.dumps(
                {
                    "case": f"{kind}/{mode}/{tree}/{profile}",
                    "ok": ok,
                    "violations": report.get("violations"),
                    "ops": report.get("ops"),
                    "total": None if total is None else round(total, 3),
                    "fs_wait": None if total is None else round(report.get("fs_wait", 0), 3),
                    "cpu": None if total is None else round(
                        report.get("cpu_client", 0) + report.get("cpu_server", 0), 3
                    ),
                },
                ensure_ascii=False,
            )
        )
        if not ok:
            failures += 1
    print(f"ИТОГ: {'ok' if failures == 0 else f'проблем {failures}'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
