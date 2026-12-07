#!/usr/bin/env python3
"""CLI навыка workdir-mount. Папка пользователя в песочнице агента по сети.

serve  у пользователя, отдает папку по TCP
mount  в песочнице, монтирует папку через FUSE (Linux, нужен /dev/fuse и пакет fusepy)
bench  в симуляторе кейса AR-02, сравнивает протоколы на сценарии и профиле сети

python mount.py serve --root ~/project --listen 127.0.0.1:7070 --token-file ~/.ar02mount-token
python mount.py mount --server 127.0.0.1:7070 --mountpoint /work --token-file ~/.ar02mount-token
python mount.py bench --scenario session --rtt 80
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

KINDS = ["walk", "grep", "small_reads", "big_file", "writes", "session"]


def _token(path: str | None) -> bytes:
    if not path:
        return os.environ.get("AR02MOUNT_TOKEN", "").encode()
    return Path(path).expanduser().read_bytes().strip()


def cmd_serve(a: argparse.Namespace) -> None:
    from ar02mount.session import ServeSession, parse_addr

    root = Path(a.root).expanduser()
    if not root.is_dir():
        raise SystemExit(f"нет каталога {root}")
    s = ServeSession(str(root), parse_addr(a.listen), a.protocol, a.ro, a.watcher, _token(a.token_file), a.sweep)
    host, port = s.address
    print(json.dumps({"serving": str(root), "listen": f"{host}:{port}", "protocol": a.protocol,
                      "read_only": a.ro, "token": bool(s.token)}), flush=True)
    signal.signal(signal.SIGTERM, lambda *_: s.stop())
    try:
        s.run()
    except KeyboardInterrupt:
        s.stop()


def _journal_path(a: argparse.Namespace) -> str | None:
    """Файл журнала отложенных записей. По умолчанию свой на каждую пару сервер и точка монтирования."""
    if a.journal == "none" or a.protocol != "s24wb" or a.ro:
        return None
    if a.journal:
        return a.journal
    import hashlib

    key = hashlib.sha1(os.path.realpath(a.mountpoint).encode()).hexdigest()[:8]
    host, _, port = a.server.rpartition(":")
    return str(Path("~/.cache/ar02mount").expanduser() / f"journal-{host or 'local'}-{port}-{key}.jsonl")


def cmd_mount(a: argparse.Namespace) -> None:
    from ar02mount.session import Bridge, parse_addr

    try:
        from ar02mount.fuse_ops import mount
    except (ImportError, OSError) as e:
        raise SystemExit(f"FUSE недоступен ({e}). Нужны Linux, /dev/fuse, libfuse2 и pip install -r requirements.txt")
    Path(a.mountpoint).mkdir(parents=True, exist_ok=True)
    bridge = Bridge(parse_addr(a.server), a.protocol, a.ro, timeout=a.op_timeout, token=_token(a.token_file),
                    trace=a.trace, reconnect=not a.no_reconnect, cache_bytes=int(a.cache_mb * 1024 * 1024),
                    lease=not a.no_lease, journal=_journal_path(a))
    mount(bridge, a.mountpoint, a.ro, threads=not a.single_thread)


def _spec(tree_seed: int, content_seed: int, kind: str, scenario_seed: int, rtt: float, loss: float,
          bandwidth: float, mode: str) -> dict:
    return {"format": "ar02-v2", "tree": {"seed": tree_seed, "content_seed": content_seed},
            "scenario": {"kind": kind, "seed": scenario_seed},
            "profile": {"rtt_ms": rtt, "loss": loss, "bandwidth_mbit": bandwidth},
            "mode": mode, "staleness_seconds": 1.0}


def cmd_bench(a: argparse.Namespace) -> None:
    from mountsim.runner import run_instance
    from mountsim.scenario import READ_ONLY_KINDS

    protocols = a.protocols.split(",")
    if "baseline" not in protocols:
        protocols.insert(0, "baseline")
    rng = random.Random(a.seed)
    kinds = KINDS if a.scenario == "all" else a.scenario.split(",")
    logs: dict[str, list[float]] = {p: [] for p in protocols if p != "baseline"}
    rows = []
    for t in range(a.trees):
        tree_seed, content_seed = rng.randrange(1 << 30), rng.randrange(1 << 30)
        for kind in kinds:
            spec = _spec(tree_seed, content_seed, kind, rng.randrange(1 << 30), a.rtt, a.loss, a.bandwidth,
                         "ro" if kind in READ_ONLY_KINDS else "rw")
            row = {"tree": t, "scenario": kind, "rtt_ms": a.rtt, "loss": a.loss}
            for p in protocols:
                r = run_instance(spec, HERE / "protocols" / p)
                row[p] = {"ok": r["ok"], "total": round(r.get("total") or 0.0, 4),
                          "violations": r["violations"][:1],
                          "messages": sum(v["messages"] for v in r.get("traffic", {}).values()),
                          "bytes": sum(v["payload_bytes"] for v in r.get("traffic", {}).values())}
            base = row["baseline"]["total"]
            for p in logs:
                if row[p]["ok"] and row["baseline"]["ok"] and row[p]["total"] > 0:
                    row[p]["speedup"] = round(base / row[p]["total"], 3)
                    logs[p].append(math.log2(base / row[p]["total"]))
                else:
                    logs[p].append(float("-inf"))
            rows.append(row)
            if a.verbose:
                print(json.dumps(row, ensure_ascii=False), flush=True)
    summary = {}
    for p, v in logs.items():
        bad = sum(1 for x in v if x == float("-inf"))
        summary[p] = {"speedup": 0.0 if bad else round(2 ** (sum(v) / len(v)), 3), "invalid": bad,
                      "examples": len(v)}
    print(json.dumps({"scenario": a.scenario, "rtt_ms": a.rtt, "loss": a.loss, "bandwidth_mbit": a.bandwidth,
                      "trees": a.trees, "vs_baseline": summary}, ensure_ascii=False))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="отдать папку пользователя")
    s.add_argument("--root", required=True)
    s.add_argument("--listen", default="127.0.0.1:7070")
    s.add_argument("--protocol", default="s24wb", choices=["s24wb", "s24", "baseline"],
                   help="s24wb по умолчанию, s24 это протокол арены без отложенной записи")
    s.add_argument("--ro", action="store_true", help="только чтение, запись получает EROFS")
    s.add_argument("--watcher", default="auto", choices=["auto", "watchdog", "poll"])
    s.add_argument("--sweep", type=float, default=0.5,
                   help="сверка папки раз в столько секунд на случай потерянного события, 0 выключает")
    s.add_argument("--token-file", help="файл с общим секретом, иначе переменная AR02MOUNT_TOKEN")
    s.set_defaults(func=cmd_serve)

    m = sub.add_parser("mount", help="смонтировать папку в песочнице")
    m.add_argument("--server", required=True)
    m.add_argument("--mountpoint", required=True)
    m.add_argument("--protocol", default="s24wb", choices=["s24wb", "s24", "baseline"],
                   help="тот же, что у serve")
    m.add_argument("--ro", action="store_true")
    m.add_argument("--single-thread", action="store_true", help="операции FUSE строго по одной")
    m.add_argument("--token-file")
    m.add_argument("--trace", help="писать операции в JSONL, по умолчанию переменная AR02MOUNT_TRACE")
    m.add_argument("--op-timeout", type=float, default=120.0,
                   help="сколько секунд операция ждет ответа или переподключения, потом EIO")
    m.add_argument("--no-reconnect", action="store_true", help="после обрыва не переподключаться")
    m.add_argument("--cache-mb", type=float, default=512,
                   help="предел памяти на прочитанные файлы, давно не читанные вытесняются, 0 без предела")
    m.add_argument("--journal", default="",
                   help="файл журнала отложенных записей s24wb, по умолчанию в ~/.cache/ar02mount, none без файла")
    m.add_argument("--no-lease", action="store_true",
                   help="не ждать pong сервера перед ответом из буфера. Быстрее, но при тихом обрыве буфер устаревает")
    m.set_defaults(func=cmd_mount)

    b = sub.add_parser("bench", help="сравнить протоколы в симуляторе кейса")
    b.add_argument("--scenario", default="all", help=f"{','.join(KINDS)} или all")
    b.add_argument("--rtt", type=float, default=80)
    b.add_argument("--loss", type=float, default=0.0)
    b.add_argument("--bandwidth", type=float, default=50)
    b.add_argument("--trees", type=int, default=1)
    b.add_argument("--seed", type=int, default=2026)
    b.add_argument("--protocols", default="baseline,s24", help="через запятую: baseline, classic, s24, s24wb")
    b.set_defaults(func=cmd_bench)

    a = p.parse_args()
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    a.func(a)


if __name__ == "__main__":
    main()
