"""Независимая проверка дефекта гейта 1 у семейства оптимистичной записи.

    PYTHONPATH=/assets python board/verify_gate1.py <каталог кандидата> [пауза]

Шаги задаются напрямую через `mountsim.runner.Simulation`, потому что
`run_instance` всегда собирает сценарий через `build_scenario`, а нужный порядок
генератор не порождает.

Порядок: listdir(d) → read P целиком → read Q целиком → правка пользователя в P →
пауза больше T → запись агента в ДРУГОЙ файл Q того же каталога → read P.

Гейт 1 для P: `lo = max(t0 - T, последняя подтверждённая запись агента в P)`.
Запись была в Q, значит для P `lo = t0 - T`. Тень P снята до правки пользователя
и старше `t0 - T`, поэтому ответ обязан быть отвергнут. Механизм, который
отсчитывает свежесть каталога от подтверждения любой теневой мутации в каталоге,
отдаст устаревшую версию P — это и есть дефект.

Код возврата 0 — нарушения нет, 1 — нарушение есть.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
from pathlib import Path

from mountsim import runner
from mountsim.fs import digest
from mountsim.netmodel import Profile
from mountsim.oracle import Oracle
from mountsim.tree import build_tree

TARGET = "a.txt"      # P
NEIGHBOUR = "b.txt"   # Q


def main() -> int:
    candidate = Path(sys.argv[1])
    pause = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
    spec = {
        "format": "ar02-v2",
        "tree": {"seed": 90210, "content_seed": 90211},
        "scenario": {"kind": "writes", "seed": 90212},
        "profile": {"rtt_ms": 80, "loss": 0.01, "bandwidth_mbit": 50},
        "mode": "rw",
        "staleness_seconds": 1.0,
    }
    profile = Profile.from_spec(spec["profile"])
    config = {"read_only": False, "staleness_seconds": 1.0}
    tree = build_tree(spec["tree"])
    # Нужны два файла в одном каталоге, которые агент читает целиком. Берём
    # первый каталог с двумя небольшими текстовыми файлами.
    chosen = None
    for name in sorted(tree.fs.listdir("")):
        try:
            entries = sorted(tree.fs.listdir(name))
        except Exception:
            continue
        files = [n for n in entries if n.endswith(".py") or n.endswith(".js")
                 or n.endswith(".sql") or n.endswith(".txt")]
        if len(files) >= 2:
            chosen = (name, files[0], files[1])
            break
    if chosen is None:
        print(json.dumps({"error": "нет каталога с двумя текстовыми файлами"},
                         ensure_ascii=False))
        return 2
    directory, target, neighbour = chosen
    TARGET = directory + "/" + target
    NEIGHBOUR = directory + "/" + neighbour
    steps = [
        {"op": {"op": "listdir", "path": directory}},
        {"op": {"op": "read", "path": TARGET, "offset": 0, "size": 1048576}},
        {"op": {"op": "read", "path": NEIGHBOUR, "offset": 0, "size": 1048576}},
        {"user": {"kind": "write", "path": TARGET, "data": b"user-patch-" + b"x" * 4096}},
        {"think": pause},
        {"op": {"op": "write", "path": NEIGHBOUR, "offset": 0, "data": b"agent-write"}},
        {"op": {"op": "read", "path": TARGET, "offset": 0, "size": 65536}},
        {"op": {"op": "flush"}},
    ]
    ctx = runner.mp.get_context("spawn")
    sides: dict[str, runner.Side] = {}
    sim = None
    report: dict = {"ok": False, "violations": []}
    try:
        noise = random.Random(hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).digest())
        offset_client = noise.uniform(1e6, 2e6)
        offset_server = noise.uniform(1e6, 2e6)
        sides["client"] = runner.Side(ctx, "client", candidate, config, None, offset_client)
        sides["server"] = runner.Side(ctx, "server", candidate, config, spec["tree"], offset_server)
        oracle = Oracle(tree.fs, 1.0, False)
        for side in sides.values():
            side.wait_ready()
        sim = runner.Simulation(sides, steps, oracle, profile, 1.0, runner.time.monotonic(), noise)
        sim.run()
        report["final_digest"] = digest(json.dumps(sim.final_check(), sort_keys=True).encode())
        report["ok"] = True
    except runner.Violation as v:
        report["violations"].append(str(v))
    except runner.CandidateFailure as e:
        report["violations"].append("сбой кандидата: " + str(e)[-1000:])
    finally:
        for side in sides.values():
            side.close()
    if sim is not None:
        report["ops"] = sim.ops
        report["fs_wait"] = sim.fs_wait
    report["pause"] = pause
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
