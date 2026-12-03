"""Свежесть правок по интернету. На сервере editor.py 8 раз переписывает fresh.txt своим
временем, мост на этой машине читает файл 20 раз в секунду. Считается, сколько новых
версий увидел мост и были ли чтения старой версии позже чем через 1 с после следующей.
Часы ноутбука и сервера расходятся на доли секунды, а NTP через VPN недоступен, поэтому
точную задержку от правки до чтения этот замер не дает, и в отчет она не пишется.
Первая версия файла существовала до начала замера, она в счет не идет.

fresh.py --server IP:PORT --protocol s24wb --token-file F --site eu --seconds 30
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skill" / "scripts"))

EDITOR = ("import time\nfor i in range(8):\n    time.sleep(3)\n    t=time.time()\n"
          "    open('/data/t03/fresh.tmp','w').write(repr(t))\n"
          "    __import__('os').replace('/data/t03/fresh.tmp','/data/t03/fresh.txt')\n")


def main() -> None:
    from ar02mount.session import Bridge, parse_addr

    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--protocol", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--site", required=True)
    ap.add_argument("--seconds", type=float, default=30)
    ap.add_argument("--out", default=str(ROOT / "results" / "wan" / "fresh.jsonl"))
    a = ap.parse_args()
    if a.seconds == 0:
        print(EDITOR)
        return
    b = Bridge(parse_addr(a.server), protocol=a.protocol, token=Path(a.token_file).read_bytes().strip(), timeout=60)
    assert b.wait_ready(60)
    reads, end = [], time.time() + a.seconds
    while time.time() < end:
        t0 = time.time()
        r = b.call({"op": "read", "path": "fresh.txt", "offset": 0, "size": 100})
        t1 = time.time()
        v = float(r["data"]) if r.get("ok") and r.get("data") else None
        reads.append((t0, t1, v))
        time.sleep(0.05)
    b.close()
    versions = sorted({v for _a, _b, v in reads if v is not None})
    # устаревшее чтение: вернули версию v, хотя следующая версия появилась раньше t0 - 1 с
    nxt = dict(zip(versions, versions[1:]))
    stale = [t0 - nxt[v] for t0, _t1, v in reads if v in nxt and nxt[v] < t0 - 1.0]
    row = {"site": a.site, "protocol": a.protocol, "reads": len(reads), "new_versions_seen": max(0, len(versions) - 1),
           "stale_reads_over_1s": len(stale), "note": "часы сторон не сверены, задержка не считается"}
    print(json.dumps(row, ensure_ascii=False))
    with open(a.out, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
