"""Стресс кандидата на вымышленных деревьях разной формы.

Проверяет, не падает ли протокол на деревьях, отличных от train по форме:
много файлов, много каталогов, широкие каталоги, глубокая цепочка.

    PYTHONPATH=/assets uv run python <этот файл> cases/ar02/ways/<кандидат>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mountsim.runner import run_instance

PROFILES = {
    "fast": {"rtt_ms": 1, "loss": 0.0, "bandwidth_mbit": 50},
    "lossy": {"rtt_ms": 200, "loss": 0.01, "bandwidth_mbit": 50},
}
KINDS = ["walk", "grep", "small_reads", "big_file", "writes", "session"]


def main() -> int:
    candidate = Path(sys.argv[1]).resolve()
    failures = 0
    total = 0
    for tree_seed in (94033, 91001, 12345, 777001):
        for kind in KINDS:
            for pname, profile in PROFILES.items():
                total += 1
                spec = {
                    "format": "ar02-v2",
                    "tree": {"seed": tree_seed, "content_seed": tree_seed + 1},
                    "scenario": {"kind": kind, "seed": 7000 + tree_seed % 97},
                    "profile": dict(profile),
                    "mode": "ro" if kind in ("walk", "grep") else "rw",
                    "staleness_seconds": 1.0,
                }
                report = run_instance(spec, candidate)
                ok = report.get("ok") is True and not report.get("violations")
                if not ok:
                    failures += 1
                    print(
                        json.dumps(
                            {
                                "tree": tree_seed,
                                "kind": kind,
                                "profile": pname,
                                "violations": (report.get("violations") or [])[:1],
                            },
                            ensure_ascii=False,
                        )
                    )
    print(f"ИТОГ: {total - failures}/{total} ok, проблем {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
