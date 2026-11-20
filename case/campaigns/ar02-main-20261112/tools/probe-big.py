"""Проверка на большом дереве: единственное отличие от train — размер большого файла.

Генератор делает большой файл 4-24 МБ. В train у всех восьми деревьев он оказался
ровно 4.2 МБ (минимум), а в public/private встречается до 24 МБ. Этот скрипт берет
вымышленные деревья с большим файлом около 20-24 МБ и проверяет корректность и
предел одной операции (OP_TIMEOUT = 120 виртуальных секунд).

python probe-big.py <каталог кандидата> [rtt] [loss]
"""

import json
import sys
import traceback
from pathlib import Path

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402

BASELINE = Path("/workspace/cases/ar02/ways/baseline")


def run(candidate, s):
    try:
        return run_instance(s, candidate)
    except Exception:
        return {"ok": False, "violations": ["crash: " + traceback.format_exc(limit=3)]}


def big_seed(target_mb, text):
    """Найти сид дерева, у которого большой файл не меньше target_mb."""
    from mountsim.tree import build_tree

    for seed in range(2000, 4000):
        t = build_tree({"seed": seed, "content_seed": 7})
        size = len(t.fs.node(t.big_file).data)
        if size >= target_mb * (1 << 20) and t.big_is_text == text:
            return seed, size
    raise SystemExit("не нашел подходящий сид")


def main() -> int:
    candidate = Path(sys.argv[1])
    rtt = int(sys.argv[2]) if len(sys.argv) > 2 else 200
    loss = float(sys.argv[3]) if len(sys.argv) > 3 else 0.01
    profile = {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50}
    bad = 0
    for text in (True, False):
        seed, size = big_seed(18, text)
        tree = {"seed": seed, "content_seed": 11}
        for kind in ("big_file", "grep", "session"):
            s = {
                "format": "ar02-v2",
                "tree": tree,
                "scenario": {"kind": kind, "seed": 555 + (1 if text else 0)},
                "profile": profile,
                "mode": "ro" if kind == "grep" else "rw",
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
            mark = "OK  " if same else "FAIL"
            if not same:
                bad += 1
            print(f"{mark} big={size/1e6:.1f}MB text={text} {kind:9s} rtt={rtt} loss={loss} "
                  f"ops={got.get('ops')}/{ref.get('ops')} "
                  f"viol={str(got.get('violations'))[:220]}", flush=True)
    print("нарушений:", bad, flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
