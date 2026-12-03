"""Проверка гонки инвалидации у S15 (конвейер запросов) на сконструированном входе.

    PYTHONPATH=/assets python board/verify_s15.py <каталог> [пауза]

Порядок: listdir(d) -> read A целиком -> read B целиком (второе чтение включает
предвыборку следующего файла каталога) -> пользователь создаёт новый файл в d ->
пауза -> listdir(d).

Гейт 1 для listdir: список имён обязан совпасть с версией, действовавшей в
[t0 - T, t1]. Если правка была в t0 - пауза и пауза > T, старый список недопустим.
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


def main() -> int:
    candidate = Path(sys.argv[1])
    pause = float(sys.argv[2]) if len(sys.argv) > 2 else 1.1
    spec = {
        "format": "ar02-v2",
        "tree": {"seed": 900002, "content_seed": 900003},
        "scenario": {"kind": "writes", "seed": 900004},
        "profile": {"rtt_ms": 80, "loss": 0.01, "bandwidth_mbit": 50},
        "mode": "rw",
        "staleness_seconds": 1.0,
    }
    profile = Profile.from_spec(spec["profile"])
    config = {"read_only": False, "staleness_seconds": 1.0}
    tree = build_tree(spec["tree"])
    chosen = None
    for name in sorted(tree.fs.listdir("")):
        try:
            entries = sorted(tree.fs.listdir(name))
        except Exception:
            continue
        files = [n for n in entries if n.endswith(".py") or n.endswith(".js")]
        if len(files) >= 3:
            chosen = (name, files[0], files[1])
            break
    if chosen is None:
        print(json.dumps({"error": "нет каталога с тремя текстовыми файлами"}))
        return 2
    directory, a, b = chosen
    steps = [
        {"op": {"op": "listdir", "path": directory}},
        {"op": {"op": "read", "path": directory + "/" + a, "offset": 0, "size": 1048576}},
        {"op": {"op": "read", "path": directory + "/" + b, "offset": 0, "size": 1048576}},
        {"user": {"kind": "write", "path": directory + "/zzz_new.txt", "data": b"new-file"}},
        {"think": pause},
        {"op": {"op": "listdir", "path": directory}},
        {"op": {"op": "flush"}},
    ]
    ctx = runner.mp.get_context("spawn")
    sides: dict[str, runner.Side] = {}
    sim = None
    report: dict = {"ok": False, "violations": []}
    try:
        noise = random.Random(hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).digest())
        sides["client"] = runner.Side(
            ctx, "client", candidate, config, None, noise.uniform(1e6, 2e6)
        )
        sides["server"] = runner.Side(
            ctx, "server", candidate, config, spec["tree"], noise.uniform(1e6, 2e6)
        )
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
        report["violations"].append("сбой кандидата: " + str(e)[-800:])
    finally:
        for side in sides.values():
            side.close()
    if sim is not None:
        report["ops"] = sim.ops
    report["pause"] = pause
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
