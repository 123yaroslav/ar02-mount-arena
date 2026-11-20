"""Профиль серверной стороны: где горит процессор сервера.

Гоняет один вымышленный пример и печатает cProfile по коду сервера. Нужен, чтобы
не гадать: у S24 процессор сервера втрое больше клиентского и не зависит от RTT,
значит дело не в сжатии, а в самом обходе фасада fs.

python prof-server.py <каталог кандидата> [kind]
"""

import cProfile
import io
import json
import pstats
import sys

sys.path.insert(0, "/assets")

KIND = sys.argv[2] if len(sys.argv) > 2 else "grep"


def main() -> None:
    candidate = sys.argv[1]
    spec = {
        "format": "ar02-v2",
        "tree": {"seed": 24681012, "content_seed": 1357911},
        "scenario": {"kind": KIND, "seed": 4242},
        "profile": {"rtt_ms": 1, "loss": 0.0, "bandwidth_mbit": 50},
        "mode": "ro" if KIND in {"walk", "grep"} else "rw",
        "staleness_seconds": 1.0,
    }
    from mountsim import fs as mfs
    from mountsim.runner import run_instance

    # Оборачиваем горячие методы фасада: они вызываются из кода сервера.
    hits = {"read": 0, "stat": 0, "listdir": 0, "bytes": 0}
    orig_read = mfs.LocalFS.read

    def read(self, path, offset=0, size=1 << 62):
        hits["read"] += 1
        data = orig_read(self, path, offset, size)
        hits["bytes"] += len(data)
        return data

    mfs.LocalFS.read = read

    pr = cProfile.Profile()
    pr.enable()
    report = run_instance(spec, candidate)
    pr.disable()
    stream = io.StringIO()
    pstats.Stats(pr, stream=stream).sort_stats("cumulative").print_stats(18)
    print(stream.getvalue()[:3500])
    print(f"fs.read calls {hits['read']}  bytes {hits['bytes']/1e6:.1f}MB  "
          f"cpu_server {report.get('cpu_server'):.3f}  cpu_client {report.get('cpu_client'):.3f}")


if __name__ == "__main__":
    main()
