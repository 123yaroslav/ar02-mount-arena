"""Расширенная проверка корректности на вымышленных деревьях.

Отличие от devcheck.py: больше деревьев (свои сиды, не из train/public/private) и все
шесть сценариев. Сравнивается только корректность с baseline: ok, violations, ops,
final_digest. Время и балл не сравниваются.

python probe.py <каталог кандидата> [число деревьев] [профиль ...]
"""

import json
import sys
import traceback
from pathlib import Path

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402

BASELINE = Path("/workspace/cases/ar02/ways/baseline")
KINDS = ["walk", "grep", "small_reads", "big_file", "writes", "session"]
PROFILES = {
    "p1": {"rtt_ms": 1, "loss": 0.0, "bandwidth_mbit": 50},
    "p200": {"rtt_ms": 200, "loss": 0.01, "bandwidth_mbit": 50},
    "p80": {"rtt_ms": 80, "loss": 0.01, "bandwidth_mbit": 50},
}


def run(candidate, s):
    try:
        return run_instance(s, candidate)
    except Exception:
        return {"ok": False, "violations": ["crash: " + traceback.format_exc(limit=3)]}


def main() -> int:
    candidate = Path(sys.argv[1])
    trees = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    names = sys.argv[3:] or ["p1", "p200"]
    bad = 0
    for i in range(trees):
        tree = {"seed": 424242 + i * 7919, "content_seed": 909090 + i * 104729}
        for kind in KINDS:
            for name in names:
                profile = PROFILES[name]
                mode = "ro" if kind in {"walk", "grep"} else "rw"
                s = {
                    "format": "ar02-v2",
                    "tree": tree,
                    "scenario": {"kind": kind, "seed": 31337 + i * 101 + len(kind)},
                    "profile": profile,
                    "mode": mode,
                    "staleness_seconds": 1.0,
                }
                ref = run(BASELINE, s)
                got = run(candidate, s)
                same = (
                    got.get("ok") is True
                    and got.get("violations") == []
                    and got.get("ops") == ref.get("ops")
                    and got.get("final_digest") == ref.get("final_digest")
                )
                if not same:
                    bad += 1
                    print(f"FAIL tree{i} {kind:12s} {name:5s} "
                          f"ops={got.get('ops')}/{ref.get('ops')} "
                          f"viol={str(got.get('violations'))[:300]}", flush=True)
                else:
                    print(f"OK   tree{i} {kind:12s} {name:5s}", flush=True)
    print("нарушений:", bad, flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
