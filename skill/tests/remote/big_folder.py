"""Большая папка. Подключается ли навык к 100 тысячам файлов и сколько это стоит.

Создает папку из N маленьких файлов в 10 тысячах каталогов, поднимает serve и мост в одном
процессе по настоящему TCP и меряет подключение, размер списка всех файлов, время до
правки и память. Печатает одну строку JSON.

На ноутбуке 100 тысяч файлов занимают 400 МБ, поэтому замер идет на сервере из vm.sh.

skill/tests/remote/vm.sh ssh 'docker run --rm ar02-mount:local python /skill/tests/remote/big_folder.py 100000'

До исправления от 07.12 навык к такой папке не подключался. Сервер собирал список файлов
дольше 5 с, мост за это время объявлял связь потерянной и начинал сначала.
"""
import json
import os
import resource
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from ar02mount.realfs import scan_tree, wait_until  # noqa: E402
from ar02mount.session import Bridge, ServeSession  # noqa: E402

n = int(sys.argv[1]) if len(sys.argv) > 1 else 100000
root = tempfile.mkdtemp(prefix="ar02big.")
out = {"files": n}
try:
    for i in range(n):
        d = os.path.join(root, f"pkg{i % 400:03d}", f"sub{(i // 400) % 25:02d}")
        if i < 10000:
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"mod{i:06d}.py"), "w") as f:
            f.write("x = 1\n")
    server = ServeSession(root, ("127.0.0.1", 0), "s24wb", watcher="auto", token=b"t")
    out["watcher"] = type(server.watcher).__name__
    server.start_background()
    time.sleep(25)  # слежение за всеми каталогами уже настроено
    t0 = time.time()
    bridge = Bridge(server.address, "s24wb", token=b"t")
    assert bridge.wait_ready(120), "не подключился за 120 с"
    bridge.call({"op": "stat", "path": ""})  # список уже разобран
    out["connect_s"] = round(time.time() - t0, 2)
    out["entries"] = len(bridge.client.meta)
    out["list_bytes"] = bridge.stats().get("bytes_in")
    path = "pkg001/sub00/mod000001.py"
    bridge.call({"op": "read", "path": path, "offset": 0, "size": 100})
    with open(os.path.join(root, path), "w") as f:
        f.write("edited by user\n")
    t0 = time.time()
    seen = wait_until(lambda: bridge.call({"op": "read", "path": path, "offset": 0, "size": 100})["data"] == b"edited by user\n", 5, 0.005)
    out["edit_seen_s"] = round(time.time() - t0, 3) if seen else None
    t0 = time.time()
    scan_tree(root, dir_meta=False)
    out["one_sweep_s"] = round(time.time() - t0, 2)
    sweeper = getattr(server.watcher, "sweeper", None)
    if sweeper is not None:
        out["sweep_period_s"] = round(sweeper.period, 1)
    # на Linux ru_maxrss в килобайтах, на macOS в байтах
    out["memory_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1e3 if sys.platform == "linux" else 1e6))
    bridge.close()
    server.stop()
finally:
    shutil.rmtree(root, ignore_errors=True)
print(json.dumps(out, ensure_ascii=False))
