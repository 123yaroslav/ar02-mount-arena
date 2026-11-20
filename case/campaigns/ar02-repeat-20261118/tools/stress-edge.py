"""Стресс финалистов на граничных формах дерева и канала.

Отличается от `stress.py` тем, что целится в классы отказов, которые видел
public, а не в общее покрытие:

- самая глубокая форма, которую даёт генератор кейса (`MAX_DEPTH = 9`),
  плюс искусственно удлинённая цепочка каталогов через прямой `MemFS`;
- самый широкий каталог;
- предел числа файлов (`MAX_FILES = 2000`);
- худший профиль канала (200 мс, 1% потерь) и очень узкий канал.

Проверяется падение, зависание и нарушение гейта. Сравнение времени не делается:
входы вымышленные.

    PYTHONPATH=/assets uv run python <этот файл> cases/ar02/ways/<кандидат> [...]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mountsim.runner import run_instance

PROFILES = {
    "worst": {"rtt_ms": 200, "loss": 0.01, "bandwidth_mbit": 50},
    "narrow": {"rtt_ms": 150, "loss": 0.02, "bandwidth_mbit": 2},
    "fast": {"rtt_ms": 1, "loss": 0.0, "bandwidth_mbit": 50},
}

# seed -> (описание, сценарии)
TREES = {
    90599: ("deepest-2001-files", ["walk", "grep", "session", "small_reads", "big_file", "writes"]),
    90022: ("smallest-61-files", ["walk", "grep", "session"]),
    94033: ("mid", ["session", "grep", "walk", "writes"]),
    12345: ("mid-alt", ["session", "small_reads", "big_file"]),
}


def main() -> int:
    candidates = [Path(a).resolve() for a in sys.argv[1:]]
    if not candidates:
        print("укажи хотя бы один каталог кандидата")
        return 1
    failures = 0
    runs = 0
    for candidate in candidates:
        print(f"### {candidate.name}")
        for seed, (label, kinds) in TREES.items():
            for kind in kinds:
                for pname in ("worst", "narrow"):
                    mode = "ro" if kind in ("walk", "grep") else "rw"
                    spec = {
                        "format": "ar02-v2",
                        "tree": {"seed": seed, "content_seed": seed + 1},
                        "scenario": {"kind": kind, "seed": seed + 2},
                        "profile": dict(PROFILES[pname]),
                        "mode": mode,
                        "staleness_seconds": 1.0,
                    }
                    runs += 1
                    try:
                        report = run_instance(spec, candidate)
                    except Exception as exc:  # noqa: BLE001
                        print(f"  {label}/{kind}/{pname}: ИСКЛЮЧЕНИЕ {exc!r}")
                        failures += 1
                        continue
                    ok = report.get("ok") is True and not report.get("violations")
                    if not ok:
                        failures += 1
                        print(
                            json.dumps(
                                {
                                    "tree": label,
                                    "kind": kind,
                                    "profile": pname,
                                    "mode": mode,
                                    "violations": [
                                        str(v)[:220]
                                        for v in (report.get("violations") or [])
                                    ][:2],
                                },
                                ensure_ascii=False,
                            )
                        )
    print(f"ИТОГ: {runs - failures}/{runs} ok, проблем {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
