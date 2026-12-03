"""Замер навыка по настоящему интернету. serve работает на удаленном сервере, мост
навыка на этой машине подключается к нему по TCP и делает работу агента.

FUSE на удаленном сервере не нужен. Мост получает те же операции, что получил бы от
ядра Linux при find, grep и чтении файлов, включая вопрос о файле перед каждым
открытием и после записи. Результат каждой фазы сверяется с той же работой по
локальной копии папки, собранной тем же генератором.

bench.py --server IP:PORT --protocol s24wb --token-file F --site eu --out results/wan/wan.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skill" / "scripts"))
sys.path.insert(0, str(ROOT))

TREE = {"content_seed": 881416827, "seed": 178376945}  # дерево t03 из train, как в scripts/linux_check
CHUNK = 128 * 1024


class Disk:
    """Та же работа по локальной копии, эталон для сверки."""

    def __init__(self, root: str) -> None:
        self.root = root

    def listdir(self, p):
        return sorted(os.listdir(os.path.join(self.root, p)))

    def stat(self, p):
        full = os.path.join(self.root, p)
        if os.path.islink(full):
            return None
        st = os.stat(full)
        return ("d", 0) if os.path.isdir(full) else ("f", st.st_size)

    def read(self, p, off, n):
        with open(os.path.join(self.root, p), "rb") as f:
            f.seek(off)
            return f.read(n)


class Net:
    """Операции через мост навыка, как их отдал бы FUSE."""

    def __init__(self, bridge) -> None:
        self.b = bridge

    def listdir(self, p):
        r = self.b.call({"op": "listdir", "path": p})
        assert r["ok"], (p, r)
        return sorted(r["entries"])

    def stat(self, p):
        r = self.b.call({"op": "stat", "path": p})
        if not r["ok"]:
            return None
        return ("d", 0) if r["type"] == "dir" else ("f", r["size"])

    def read(self, p, off, n):
        r = self.b.call({"op": "read", "path": p, "offset": off, "size": n})
        assert r["ok"], (p, r)
        return r["data"]


def walk(fs) -> list[str]:
    out, stack = [], [""]
    while stack:
        d = stack.pop()
        for name in fs.listdir(d):
            p = f"{d}/{name}" if d else name
            st = fs.stat(p)
            if st is None:
                continue
            if st[0] == "d":
                out.append(f"d {p}")
                stack.append(p)
            else:
                out.append(f"f {st[1]} {p}")
    return sorted(out)


def read_all(fs, p, size, stop_binary=False) -> bytes:
    fs.stat(p)  # ядро спрашивает о файле при открытии
    buf, off = bytearray(), 0
    while off < size:
        chunk = fs.read(p, off, CHUNK)
        if not chunk:
            break
        if stop_binary and off == 0 and b"\0" in chunk:
            return bytes(chunk)  # grep -I бросает двоичный файл после первого блока
        buf += chunk
        off += len(chunk)
    return bytes(buf)


def grep(fs) -> list[str]:
    out = []
    for line in walk(fs):
        if line.startswith("f "):
            _f, size, p = line.split(" ", 2)
            data = read_all(fs, p, int(size), stop_binary=True)
            if b"\0" not in data[:CHUNK]:
                out.append(f"{p}:{data.count(b'return')}")
    return sorted(out)


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj).encode() if not isinstance(obj, bytes) else obj).hexdigest()[:16]


def plan() -> dict:
    from mountsim.tree import build_tree

    info = build_tree(TREE)
    text = sorted(p for p, _s, t in info.files if t and p != info.big_file)
    sizes = {p: s for p, s, _t in info.files}
    small = [p for p in text if sizes[p] < 64 * 1024][:: max(1, len(text) // 30)][:30]
    return {"big": info.big_file, "big_size": sizes[info.big_file], "small": small, "sizes": sizes, "info": info}


def materialize(info, out: str) -> None:
    for d in info.dirs:
        os.makedirs(os.path.join(out, d), exist_ok=True)
    for path, _size, _text in info.files:
        with open(os.path.join(out, path), "wb") as f:
            f.write(bytes(info.fs.node(path).data))
    for link in info.links:
        os.symlink("../" * (link.count("/") + 2) + ".ssh/id_rsa", os.path.join(out, link))


def phase(name, fs, pl):
    if name == "walk":
        return digest(walk(fs))
    if name == "grep":
        return digest(grep(fs))
    if name == "small_reads":
        h = hashlib.sha256()
        for p in pl["small"]:
            h.update(read_all(fs, p, pl["sizes"][p]))
        return h.hexdigest()[:16]
    if name == "big_file":
        big, size = pl["big"], pl["big_size"]
        fs.stat(big)
        fs.read(big, 0, 65536)
        fs.stat(big)
        fs.read(big, max(0, size - 65536), 65536)
        return digest(read_all(fs, big, size))
    raise ValueError(name)


def writes(bridge) -> dict:
    """20 новых файлов, 10 дописываний в лог, 5 переименований, 5 удалений."""
    c = bridge.call
    ok = True
    c({"op": "stat", "path": "agent_out"})
    ok &= c({"op": "mkdir", "path": "agent_out"})["ok"]
    body = lambda i: (f"# generated {i}\n" + "value = 42\n" * 700).encode()  # noqa: E731
    for i in range(20):
        p = f"agent_out/gen{i:02d}.py"
        c({"op": "stat", "path": p})
        ok &= c({"op": "create", "path": p})["ok"]
        ok &= c({"op": "write", "path": p, "offset": 0, "data": body(i)})["ok"]
        c({"op": "stat", "path": p})
    size = 0
    for i in range(10):
        p = "agent_out/run.log"
        st = c({"op": "stat", "path": p})
        if not st["ok"]:
            ok &= c({"op": "create", "path": p})["ok"]
        data = f"step {i} ok\n".encode() * 20
        ok &= c({"op": "write", "path": p, "offset": size, "data": data})["ok"]
        size += len(data)
        c({"op": "stat", "path": p})
    for i in range(5):
        ok &= c({"op": "rename", "path": f"agent_out/gen{i:02d}.py", "dst": f"agent_out/done{i:02d}.py"})["ok"]
    for i in range(5, 10):
        ok &= c({"op": "unlink", "path": f"agent_out/gen{i:02d}.py"})["ok"]
    names = sorted(c({"op": "listdir", "path": "agent_out"})["entries"])
    return {"ok": bool(ok), "files": len(names)}


def tcp_connect_ms(host: str, port: int, n: int = 7) -> float:
    """Время установки TCP. На машине с локальным прокси или VPN оно не равно задержке
    сети, настоящую задержку summary.py считает по протоколу без памяти."""
    vals = []
    for _ in range(n):
        t = time.monotonic()
        s = socket.create_connection((host, port), timeout=10)
        vals.append(time.monotonic() - t)
        s.close()
    return statistics.median(vals) * 1000


def main() -> None:
    from ar02mount.session import Bridge, parse_addr

    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--protocol", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--site", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--phases", default="walk,grep,small_reads,big_file,writes")
    a = ap.parse_args()
    token = Path(a.token_file).read_bytes().strip()
    host, port = parse_addr(a.server)
    pl = plan()
    local = tempfile.mkdtemp(prefix="wan-t03-")
    materialize(pl["info"], local)
    disk = Disk(local)
    r = tcp_connect_ms(host, port)
    rows = []
    for name in a.phases.split(","):
        t0 = time.monotonic()
        bridge = Bridge((host, port), protocol=a.protocol, token=token, timeout=600)
        assert bridge.wait_ready(120), "мост не подключился"
        connect = time.monotonic() - t0
        t1 = time.monotonic()
        if name == "writes":
            res = writes(bridge)
            seconds = time.monotonic() - t1
            t2 = time.monotonic()
            bridge.call({"op": "flush"})
            res["flush_seconds"] = round(time.monotonic() - t2, 3)
            match = res["ok"] and res["files"] == 16
        else:
            got = phase(name, Net(bridge), pl)
            seconds = time.monotonic() - t1
            res = {"digest": got}
            match = got == phase(name, disk, pl)
        stats = bridge.stats()
        bridge.close()
        row = {"site": a.site, "protocol": a.protocol, "tcp_connect_ms": round(r, 1), "phase": name,
               "seconds": round(seconds, 3), "connect_seconds": round(connect, 3), "match": match,
               "messages_out": stats["messages_out"], "bytes_in": stats["bytes_in"], **res}
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        with open(a.out, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
