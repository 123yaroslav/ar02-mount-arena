"""Разработческая проверка механики протокола на вымышленных входах.

Собирает собственные маленькие деревья и сценарии (сиды выбраны вручную, не из
train/public/private), гоняет baseline и кандидата через замороженный симулятор и
сравнивает ТОЛЬКО корректность: ok, violations, ops, final_digest. Время и балл
здесь не сравниваются: это поисковый замер и он требует регистрации.

python devcheck.py <каталог кандидата> [kind ...]
"""

import json
import sys
import traceback
from pathlib import Path

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402

BASELINE = Path("/workspace/cases/ar02/ways/baseline")

PROFILES = [
    {"rtt_ms": 1, "loss": 0.0, "bandwidth_mbit": 50},
    {"rtt_ms": 80, "loss": 0.01, "bandwidth_mbit": 50},
    {"rtt_ms": 200, "loss": 0.0, "bandwidth_mbit": 50},
]

# Мои собственные сиды: маленькое дерево, среднее дерево, дерево с большим файлом.
TREES = [
    {"seed": 111222333, "content_seed": 444555666},
    {"seed": 777888999, "content_seed": 123123123},
    {"seed": 5150, "content_seed": 90210},
]

KINDS = ["walk", "grep", "small_reads", "big_file", "writes", "session"]


def spec(tree, kind, profile, mode, seed):
    return {
        "format": "ar02-v2",
        "tree": tree,
        "scenario": {"kind": kind, "seed": seed},
        "profile": profile,
        "mode": mode,
        "staleness_seconds": 1.0,
    }


def run(candidate, s):
    try:
        return run_instance(s, candidate)
    except Exception:
        return {"ok": False, "violations": ["crash: " + traceback.format_exc(limit=3)]}


def main() -> int:
    candidate = Path(sys.argv[1])
    kinds = sys.argv[2:] or KINDS
    bad = 0
    for ti, tree in enumerate(TREES):
        for kind in kinds:
            for pi, profile in enumerate(PROFILES):
                mode = "ro" if kind in {"walk", "grep"} else "rw"
                s = spec(tree, kind, profile, mode, 1000 + ti * 7 + pi)
                ref = run(BASELINE, s)
                got = run(candidate, s)
                same = (
                    got.get("ok") is True
                    and got.get("violations") == []
                    and got.get("ops") == ref.get("ops")
                    and got.get("final_digest") == ref.get("final_digest")
                )
                mark = "OK  " if same else "FAIL"
                if not same:
                    bad += 1
                print(f"{mark} tree{ti} {kind:12s} rtt={profile['rtt_ms']:3d} "
                      f"ops={got.get('ops')}/{ref.get('ops')} "
                      f"viol={str(got.get('violations'))[:160]}")
    print("нарушений:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
