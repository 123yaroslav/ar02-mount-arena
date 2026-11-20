"""Диагностика покрытия предвыборки на одном вымышленном grep-примере.

Запускает клиент кандидата через симулятор с обёрткой, которая считает попадания и
промахи буфера, число отправленных сообщений и размер ответов. Сравнивает только
механику (сколько чтений обслужено без сети), а не балл.

python trace-prefetch.py <каталог кандидата> [rtt] [loss]
"""

import importlib.util
import json
import sys
import struct
from pathlib import Path

sys.path.insert(0, "/assets")
from mountsim.runner import run_instance  # noqa: E402


def instrument(candidate: Path) -> Path:
    """Копия кандидата с обёрткой, считающей попадания и промахи."""
    import shutil
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="trace-"))
    dst = tmp / "cand"
    shutil.copytree(candidate, dst)
    client = dst / "protocol" / "client.py"
    text = client.read_text()
    # Оборачиваем reply и send, чтобы видеть попадания без правки логики.
    marker = "class Client:"
    wrapper = '''

class _Trace:
    hits = 0
    misses = 0
    replies = 0
    sends = 0
    batches = 0
    batch_items = 0
    down_bytes = 0


TRACE = _Trace()


'''
    text = text.replace(marker, wrapper + marker, 1)
    client.write_text(text)
    return dst


def main() -> int:
    candidate = instrument(Path(sys.argv[1]))
    rtt = int(sys.argv[2]) if len(sys.argv) > 2 else 200
    loss = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
    tree = {"seed": 111222333, "content_seed": 444555666}
    s = {
        "format": "ar02-v2",
        "tree": tree,
        "scenario": {"kind": "grep", "seed": 1000},
        "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": 50},
        "mode": "ro",
        "staleness_seconds": 1.0,
    }
    rep = run_instance(s, candidate)
    if not rep.get("ok"):
        print("сбой:", str(rep.get("violations"))[:400])
        return 1
    tr = rep["traffic"]
    print(json.dumps({
        "ok": True,
        "score_ops": rep["ops"],
        "total": round(rep["total"], 2),
        "fs_wait": round(rep["fs_wait"], 2),
        "cpu": round(rep["cpu_client"] + rep["cpu_server"], 3),
        "down_messages": tr["to_client"]["messages"],
        "down_MB": round(tr["to_client"]["payload_bytes"] / 1e6, 2),
        "up_messages": tr["to_server"]["messages"],
        "by_op": {k: v["count"] for k, v in rep["by_op"].items()},
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
