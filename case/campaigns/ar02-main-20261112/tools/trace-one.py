"""Сравнение одного сценария на вымышленном дереве: время, сообщения, байты.

Только механика, не балл: время и трафик на вымышленном входе не являются поисковым
замером и не сравниваются с train/public.

python trace-one.py <kind> <rtt> <loss> <каталог> [каталог ...]
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402


def main() -> int:
    kind = sys.argv[1]
    rtt = int(sys.argv[2])
    loss = float(sys.argv[3])
    tree = {"seed": 111222333, "content_seed": 444555666}
    spec = {
        "format": "ar02-v2",
        "tree": tree,
        "scenario": {"kind": kind, "seed": 1000},
        "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50},
        "mode": "ro" if kind in {"walk", "grep"} else "rw",
        "staleness_seconds": 1.0,
    }
    for name in sys.argv[4:]:
        rep = run_instance(spec, Path(name))
        if not rep.get("ok"):
            print(f"{Path(name).name:16s} FAIL {str(rep.get('violations'))[:120]}")
            continue
        tr = rep["traffic"]
        print(f"{Path(name).name:16s} total={rep['total']:7.2f} "
              f"wait={rep['fs_wait']:7.2f} cpu={rep['cpu_client'] + rep['cpu_server']:5.3f} "
              f"msg={tr['to_client']['messages']:4d} "
              f"MB={tr['to_client']['payload_bytes'] / 1e6:5.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
