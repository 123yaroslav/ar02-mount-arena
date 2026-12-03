"""Расширенный sweep механики на вымышленных входах (не поисковый замер).

    PYTHONPATH=/assets python board/mech_sweep.py <каталог> [--kinds ...] [--seeds ...]

Гоняет все шесть сценариев на нескольких своих сидах деревьев и профилях сети.
Цель — поймать исключение, зависание или нарушение гейта до регистрации.
Время и балл между версиями здесь не сравниваются.
"""

from __future__ import annotations

import argparse
import itertools
import json

from mountsim.runner import run_instance

KINDS = ("walk", "grep", "small_reads", "big_file", "writes", "session")
READ_ONLY = {"walk", "grep"}
SEEDS = ((11, 22), (33, 44), (555, 666))
PROFILES = ((1, 0.0), (20, 0.0), (200, 0.0), (200, 0.01))


def spec(kind: str, tree: tuple[int, int], rtt: int, loss: float, scen: int) -> dict:
    return {
        "format": "ar02-v2",
        "tree": {"seed": tree[0], "content_seed": tree[1]},
        "scenario": {"kind": kind, "seed": scen},
        "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50},
        "mode": "ro" if kind in READ_ONLY else "rw",
        "staleness_seconds": 1.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("candidate")
    parser.add_argument("--kinds", nargs="*", default=list(KINDS))
    parser.add_argument("--seeds", nargs="*", default=None)
    args = parser.parse_args()
    seeds = SEEDS
    if args.seeds:
        seeds = tuple(tuple(int(v) for v in item.split("/")) for item in args.seeds)
    bad = 0
    total = 0
    for kind, tree, (rtt, loss) in itertools.product(args.kinds, seeds, PROFILES):
        for scen in (4242, 777):
            total += 1
            report = run_instance(spec(kind, tree, rtt, loss, scen), args.candidate)
            if not report.get("ok"):
                bad += 1
                print(f"VIOLATION {kind} tree={tree} rtt={rtt} loss={loss} scen={scen}")
                print(json.dumps(report.get("violations"), ensure_ascii=False)[:800])
    print(f"runs={total} violations={bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
