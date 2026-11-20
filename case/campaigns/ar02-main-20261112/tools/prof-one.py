"""Профиль одного экземпляра: где реально тратится процессор клиента.

Запускает вымышленный пример (сид не из train/public/private) через симулятор с
cProfile внутри процесса клиента. Нужен, чтобы понять, какой код протокола жечь
перестать, а не гадать.

python prof-one.py <каталог кандидата> [kind] [rtt]
"""

import cProfile
import io
import json
import pstats
import sys
import time

sys.path.insert(0, "/assets")

from mountsim import worker  # noqa: E402

KIND = sys.argv[2] if len(sys.argv) > 2 else "grep"
RTT = int(sys.argv[3]) if len(sys.argv) > 3 else 1


def main() -> None:
    candidate = sys.argv[1]
    spec = {
        "format": "ar02-v2",
        "tree": {"seed": 24681012, "content_seed": 1357911},
        "scenario": {"kind": KIND, "seed": 4242},
        "profile": {"rtt_ms": RTT, "loss": 0.0, "bandwidth_mbit": 50},
        "mode": "ro" if KIND in {"walk", "grep"} else "rw",
        "staleness_seconds": 1.0,
    }
    sys.argv = [sys.argv[0], candidate, KIND, str(RTT)]
    from mountsim.runner import run_instance

    t = time.perf_counter()
    report = run_instance(spec, candidate)
    wall = time.perf_counter() - t
    print(f"wall {wall:.2f}s  cpu_client {report.get('cpu_client'):.3f}  "
          f"cpu_server {report.get('cpu_server'):.3f}  fs_wait {report.get('fs_wait'):.3f}  "
          f"total {report.get('total'):.3f}  ops {report.get('ops')}  "
          f"viol {report.get('violations')}")


if __name__ == "__main__":
    main()
