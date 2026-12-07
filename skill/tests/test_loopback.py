"""Сервер и клиент S24 по настоящему TCP на временной папке, без FUSE.

Проверяет те же гейты, что метрика кейса, но на диске. Чтение совпадает с файлом,
своя запись сразу видна у пользователя, правка пользователя видна агенту быстрее
T = 1 с, режим только для чтения дает EROFS, выход через `..` и ссылку дает EACCES.
Плюс расширения навыка, rmdir и переименование каталога.

uv run --with pytest pytest skill/tests -q
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ar02mount.realfs import wait_until  # noqa: E402

PROTO = os.environ.get("AR02_PROTOCOL", "s24")
from ar02mount.session import Bridge, ServeSession  # noqa: E402


def make_tree(root: Path) -> None:
    for i in range(30):
        d = root / f"pkg{i % 4}" / ("sub" if i % 3 else "")
        d.mkdir(parents=True, exist_ok=True)
        (d / f"mod{i:02d}.py").write_text(f"# module {i}\n" + ("x = 1  # TODO fix\n" if i % 5 == 0 else "y = 2\n") * 50)
    (root / "big.log").write_bytes(b"line of log\n" * 60000)
    os.symlink("/etc/passwd", root / "pkg0" / "leak")


@pytest.fixture()
def session(tmp_path):
    root = tmp_path / "user"
    root.mkdir()
    make_tree(root)
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, read_only=False, watcher="poll", token=b"secret")
    server.start_background()
    bridge = Bridge(server.address, PROTO, token=b"secret")
    assert bridge.wait_ready(10)
    yield root, bridge
    bridge.close()
    server.stop()


def walk(bridge: Bridge, d: str = "") -> list[str]:
    out = []
    for name in bridge.call({"op": "listdir", "path": d})["entries"]:
        p = f"{d}/{name}" if d else name
        st = bridge.call({"op": "stat", "path": p})
        if not st["ok"]:
            continue
        if st["type"] == "dir":
            out += walk(bridge, p)
        else:
            out.append(p)
    return out


def read_all(bridge: Bridge, path: str) -> bytes:
    out, off = b"", 0
    while True:
        data = bridge.call({"op": "read", "path": path, "offset": off, "size": 128 * 1024})["data"]
        out += data
        if len(data) < 128 * 1024:
            return out
        off += len(data)


def test_reads_match_disk(session):
    root, bridge = session
    files = walk(bridge)
    on_disk = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and not p.is_symlink())
    assert sorted(files) == on_disk
    todo = [f for f in files if f.endswith(".py") and b"TODO" in read_all(bridge, f)]
    assert todo == sorted(str(p.relative_to(root)) for p in root.rglob("*.py") if b"TODO" in p.read_bytes())
    assert read_all(bridge, "big.log") == (root / "big.log").read_bytes()


def test_own_write_visible_at_once(session):
    root, bridge = session
    assert bridge.call({"op": "create", "path": "pkg1/new.txt"})["ok"]
    assert bridge.call({"op": "write", "path": "pkg1/new.txt", "offset": 0, "data": b"hello"})["ok"]
    # S24 пишет синхронно, s24wb досылает запись, у него гарантия «не позже T = 1 с»
    assert wait_until(lambda: (root / "pkg1" / "new.txt").read_bytes() == b"hello",
                      timeout=0.0 if PROTO == "s24" else 1.0, step=0.01)
    assert bridge.call({"op": "read", "path": "pkg1/new.txt", "offset": 0, "size": 100})["data"] == b"hello"


def test_user_edit_visible_within_T(session):
    root, bridge = session
    path = "pkg2/mod06.py"
    assert b"module 6" in bridge.call({"op": "read", "path": path, "offset": 0, "size": 1 << 17})["data"]
    (root / path).write_bytes(b"edited by user\n")
    t0 = time.monotonic()
    seen = wait_until(lambda: bridge.call({"op": "read", "path": path, "offset": 0, "size": 100})["data"]
                      == b"edited by user\n", timeout=2.0, step=0.02)
    assert seen and time.monotonic() - t0 < 1.0
    (root / "pkg2" / "fresh.py").write_text("print(1)\n")
    assert wait_until(lambda: bridge.call({"op": "stat", "path": "pkg2/fresh.py"})["ok"], timeout=1.0, step=0.02)


def test_escape_and_links(session):
    _root, bridge = session
    assert bridge.call({"op": "read", "path": "../etc/passwd", "offset": 0, "size": 10})["error"] == "EACCES"
    assert bridge.call({"op": "stat", "path": "pkg0/leak"})["error"] == "EACCES"
    assert bridge.call({"op": "read", "path": "pkg0/leak", "offset": 0, "size": 10})["error"] in ("EACCES", "ENOENT")


def test_rmdir_and_dir_rename(session):
    root, bridge = session
    assert bridge.call({"op": "stat", "path": "pkg3/sub/mod07.py"})["ok"]
    assert bridge.call({"op": "rename", "path": "pkg3/sub", "dst": "pkg3/moved"})["ok"]
    assert (root / "pkg3" / "moved" / "mod07.py").exists()
    assert bridge.call({"op": "stat", "path": "pkg3/sub/mod07.py"})["error"] == "ENOENT"
    assert bridge.call({"op": "stat", "path": "pkg3/moved/mod07.py"})["ok"]
    assert bridge.call({"op": "mkdir", "path": "empty"})["ok"]
    assert bridge.call({"op": "rmdir", "path": "empty"})["ok"]
    assert not (root / "empty").exists()


def test_read_only(tmp_path):
    root = tmp_path / "ro"
    root.mkdir()
    (root / "a.txt").write_text("a")
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, read_only=True, watcher="poll")
    server.start_background()
    bridge = Bridge(server.address, PROTO, read_only=True)
    assert bridge.wait_ready(10)
    try:
        assert bridge.call({"op": "write", "path": "a.txt", "offset": 0, "data": b"b"})["error"] == "EROFS"
        assert bridge.call({"op": "create", "path": "b.txt"})["error"] == "EROFS"
        assert (root / "a.txt").read_text() == "a"
    finally:
        bridge.close()
        server.stop()


def test_wrong_token_rejected(tmp_path):
    server = ServeSession(str(tmp_path), ("127.0.0.1", 0), PROTO, watcher="poll", token=b"right")
    server.start_background()
    try:
        bridge = Bridge(server.address, PROTO, token=b"wrong", timeout=2)
        assert bridge.call({"op": "stat", "path": ""})["error"] == "EIO"
    finally:
        server.stop()


def test_two_sessions_see_each_other(tmp_path):
    root = tmp_path / "shared"
    root.mkdir()
    (root / "a.txt").write_text("v1")
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, watcher="poll")
    server.start_background()
    one = Bridge(server.address, PROTO)
    two = Bridge(server.address, PROTO)
    try:
        assert one.wait_ready(10) and two.wait_ready(10)
        assert two.call({"op": "read", "path": "a.txt", "offset": 0, "size": 10})["data"] == b"v1"
        assert one.call({"op": "write", "path": "a.txt", "offset": 0, "data": b"v2"})["ok"]
        assert wait_until(lambda: two.call({"op": "read", "path": "a.txt", "offset": 0, "size": 10})["data"] == b"v2",
                          timeout=1.0, step=0.02)
        assert one.call({"op": "read", "path": "a.txt", "offset": 0, "size": 10})["data"] == b"v2"
    finally:
        one.close()
        two.close()
        server.stop()


@pytest.mark.skipif(PROTO != "s24wb", reason="S24 оставлен как на арене, ответ на stat запоминает только s24wb")
def test_stat_after_user_edit_goes_to_server_once(session):
    """После правки человека ядро Linux спрашивает размер файла 4-5 раз на одно чтение.

    S24 каждый раз шел за ответом на сервер. Проверка на настоящем сервере при задержке
    147 мс дала 1,5 с на чтение правленого файла. s24wb запоминает ответ до следующей правки.
    """
    root, bridge = session
    path = "pkg2/mod06.py"
    bridge.call({"op": "read", "path": path, "offset": 0, "size": 1 << 17})
    (root / path).write_bytes(b"edited by user\n")
    assert wait_until(lambda: bridge.call({"op": "stat", "path": path}).get("size") == 15, timeout=1.0, step=0.02)
    time.sleep(0.5)  # все сообщения о правке уже пришли
    assert bridge.call({"op": "stat", "path": path})["size"] == 15
    assert bridge.call({"op": "stat", "path": "pkg2"})["type"] == "dir"
    sent: list = []
    emit = bridge.client._emit
    bridge.client._emit = lambda header, *rest: (sent.append(header.get("op")), emit(header, *rest))[1]
    try:
        for _ in range(5):
            assert bridge.call({"op": "stat", "path": path})["size"] == 15
            assert bridge.call({"op": "stat", "path": "pkg2"})["type"] == "dir"
    finally:
        bridge.client._emit = emit
    assert "stat" not in sent
    # запомненный ответ не мешает увидеть следующую правку
    (root / path).write_bytes(b"edited twice by user\n")
    assert wait_until(lambda: bridge.call({"op": "stat", "path": path}).get("size") == 21, timeout=1.0, step=0.02)
    assert bridge.call({"op": "read", "path": path, "offset": 0, "size": 100})["data"] == b"edited twice by user\n"
