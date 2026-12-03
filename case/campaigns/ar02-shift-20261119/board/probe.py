"""Разбор одного прогона: сколько передано, сколько ждали, сколько CPU.

    PYTHONPATH=/assets python board/probe.py <каталог> <kind> <rtt> <loss>

Разработческая проверка на вымышленном входе: показывает, что механизм реально
исполняется (объём трафика и число сообщений меняются), а не только что score
вырос. Не поисковый замер: вход синтетический, время не сравнивается с train.
"""

from __future__ import annotations

import json
import sys

from mountsim.runner import run_instance

READ_ONLY = {"walk", "grep"}


def main() -> int:
    path, kind = sys.argv[1], sys.argv[2]
    rtt = int(sys.argv[3]) if len(sys.argv) > 3 else 200
    loss = float(sys.argv[4]) if len(sys.argv) > 4 else 1.0
    spec = {
        "format": "ar02-v2",
        "tree": {"seed": 12345, "content_seed": 67890},
        "scenario": {"kind": kind, "seed": 4242},
        "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50},
        "mode": "ro" if kind in READ_ONLY else "rw",
        "staleness_seconds": 1.0,
    }
    report = run_instance(spec, path)
    keys = ("ok", "violations", "total", "fs_wait", "cpu_client", "cpu_server", "ops", "messages")
    print(json.dumps({k: report.get(k) for k in keys}, ensure_ascii=False, default=str))
    traffic = report.get("traffic")
    if traffic is not None:
        print("traffic:", json.dumps(traffic, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
