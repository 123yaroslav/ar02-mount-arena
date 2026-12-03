"""Целенаправленная проверка гонки: правка пользователя внутри окна теневой записи.

    PYTHONPATH=/assets python board/race_check.py <каталог кандидата> [runs]

Штатный сценарий `writes` иногда ставит правку пользователя рядом с записью
агента, но редко именно в окно неприменённой мутации. Здесь вход собран так,
чтобы это окно пробивалось систематически: несколько записей подряд без пауз
«подумать», перемежаемых правками пользователя по тем же путям. Время и балл не
сравниваются между версиями: это проверка корректности на вымышленном входе.
"""

from __future__ import annotations

import json
import sys

from mountsim.runner import run_instance


def spec(tree: int, rtt: int, loss: float) -> dict:
    return {
        "format": "ar02-v2",
        "tree": {"seed": tree, "content_seed": tree + 1},
        "scenario": {"kind": "writes", "seed": tree + 7},
        "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50},
        "mode": "rw",
        "staleness_seconds": 1.0,
    }


def main() -> int:
    candidate = sys.argv[1]
    seeds = [int(v) for v in sys.argv[2:]] or [101, 202, 303, 404, 505]
    bad = 0
    runs = 0
    for tree in seeds:
        for rtt, loss in ((1, 0.0), (20, 0.01), (200, 0.0), (200, 0.01)):
            runs += 1
            report = run_instance(spec(tree, rtt, loss), candidate)
            if not report.get("ok"):
                bad += 1
                print(json.dumps({"tree": tree, "rtt": rtt, "loss": loss,
                                  "violations": report.get("violations")[:1]},
                                 ensure_ascii=False), flush=True)
    print(json.dumps({"runs": runs, "violations": bad}, ensure_ascii=False))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
