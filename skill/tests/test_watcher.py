"""Сверка папки. Система потеряла событие о правке, а агент все равно видит новый файл.

inotify и FSEvents иногда теряют события. Раньше агент в таком случае видел старый
файл, пока тот не изменится снова. Теперь сервер раз в полсекунды сверяет папку с тем,
о чем уже сообщил. Тесты идут без пакета watchdog, потерю события изображает watcher,
который не слышит ничего.

uv run --with pytest pytest skill/tests -q
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ar02mount.realfs import Sweeper, wait_until  # noqa: E402
from ar02mount.session import Bridge, ServeSession  # noqa: E402

PROTO = os.environ.get("AR02_PROTOCOL", "s24")


def make_tree(root: Path) -> None:
    for i in range(12):
        d = root / f"pkg{i % 3}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"mod{i:02d}.py").write_text(f"# module {i}\n" + "y = 2\n" * 40)


class DeafWatcher:
    """Watcher, у которого система потеряла все события. Работает только сверка."""

    max_delay = 0.05

    def __init__(self, root: str, callback) -> None:
        self.sweeper = Sweeper(root, callback, period=0.2)

    def start(self) -> None:
        self.sweeper.start()

    def stop(self) -> None:
        self.sweeper.stop()


def test_sweep_finds_change_without_event(tmp_path):
    make_tree(tmp_path)
    seen: list[str] = []
    sw = Sweeper(str(tmp_path), seen.append, period=0.2)
    assert sw.sweep() == []  # ничего не менялось, сверка молчит
    (tmp_path / "pkg0" / "mod00.py").write_text("edited\n")
    (tmp_path / "pkg1" / "new.py").write_text("print(1)\n")
    (tmp_path / "pkg2" / "mod02.py").unlink()
    assert sw.sweep() == ["pkg0/mod00.py", "pkg1/new.py", "pkg2/mod02.py"]
    assert seen == ["pkg0/mod00.py", "pkg1/new.py", "pkg2/mod02.py"]
    assert sw.sweep() == []  # об одной правке сверка сообщает один раз


def test_sweep_silent_when_event_arrived(tmp_path):
    make_tree(tmp_path)
    seen: list[str] = []
    sw = Sweeper(str(tmp_path), seen.append, period=0.2)
    (tmp_path / "pkg0" / "mod00.py").write_text("edited\n")
    sw.remember("pkg0/mod00.py")  # событие пришло, watcher уже сообщил
    (tmp_path / "pkg1" / "mod01.py").unlink()
    sw.remember("pkg1/mod01.py")
    assert sw.sweep() == [] and seen == [] and sw.hits == 0


def test_sweep_waits_for_event_in_flight(tmp_path):
    """Сверка заметила правку раньше события. Событие пришло за время ожидания, повтора нет."""
    make_tree(tmp_path)
    seen: list[str] = []
    sw = Sweeper(str(tmp_path), seen.append, period=0.2)
    (tmp_path / "pkg0" / "mod00.py").write_text("edited\n")
    import threading

    threading.Timer(0.03, lambda: sw.remember("pkg0/mod00.py")).start()
    assert sw.sweep() == [] and seen == []


def test_agent_sees_edit_when_all_events_lost(tmp_path):
    """Сквозной случай. Сервер без единого события, агент все равно видит правку и новый файл."""
    root = tmp_path / "user"
    root.mkdir()
    make_tree(root)
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, read_only=False, watcher="poll", token=b"secret")
    server.watcher = DeafWatcher(server.fs.root, server._changed)
    server.start_background()
    bridge = Bridge(server.address, PROTO, token=b"secret")
    assert bridge.wait_ready(10)
    try:
        path = "pkg0/mod00.py"
        assert b"module 0" in bridge.call({"op": "read", "path": path, "offset": 0, "size": 1 << 17})["data"]
        (root / path).write_bytes(b"edited by user\n")
        t0 = time.monotonic()
        seen = wait_until(lambda: bridge.call({"op": "read", "path": path, "offset": 0, "size": 100})["data"]
                          == b"edited by user\n", timeout=3.0, step=0.02)
        assert seen and time.monotonic() - t0 < 1.0
        (root / "pkg1" / "fresh.py").write_text("print(1)\n")
        assert wait_until(lambda: bridge.call({"op": "stat", "path": "pkg1/fresh.py"})["ok"], timeout=1.0, step=0.02)
        (root / "pkg2" / "mod02.py").unlink()
        assert wait_until(lambda: not bridge.call({"op": "stat", "path": "pkg2/mod02.py"})["ok"], timeout=1.0, step=0.02)
    finally:
        bridge.close()
        server.stop()


def _walk(fs) -> list:
    """Так протокол собирает список всех файлов, парами listdir и stat."""
    from ar02mount.realfs import FSError

    out, stack = [], [""]
    while stack:
        d = stack.pop()
        for name in fs.listdir(d):
            path = f"{d}/{name}" if d else name
            try:
                info = fs.stat(path)
            except FSError:
                out.append([path, "l", 0])
                continue
            out.append([path, info["type"], info["size"]])
            if info["type"] == "dir":
                stack.append(path)
    return out


def test_fast_walk_gives_same_list(tmp_path):
    """Быстрый обход для списка всех файлов дает тот же список, что обычный, со ссылками и пустыми каталогами."""
    from ar02mount.realfs import RealFS

    make_tree(tmp_path)
    (tmp_path / "empty").mkdir()
    (tmp_path / "pkg0" / "deep" / "er").mkdir(parents=True)
    (tmp_path / "pkg0" / "deep" / "er" / "x.txt").write_text("x" * 7)
    os.symlink("/etc/passwd", tmp_path / "pkg1" / "leak")
    os.symlink(tmp_path / "pkg2", tmp_path / "dirlink")
    fs = RealFS(str(tmp_path), False)
    slow = _walk(fs)
    with fs.walk_cache():
        fast = _walk(fs)
    assert fast == slow and ["pkg1/leak", "l", 0] in fast and ["dirlink", "l", 0] in fast
    # после блока память обхода пуста, stat снова идет на диск
    (tmp_path / "pkg0" / "deep" / "er" / "x.txt").write_text("y" * 9)
    assert fs.stat("pkg0/deep/er/x.txt")["size"] == 9


def test_slow_file_list_does_not_break_connect(tmp_path):
    """Список файлов большой папки сервер собирает дольше, чем мост ждет ответа на ping.

    На 100 тысячах файлов мост через 5 с тишины считал связь потерянной, подключался
    заново, сервер снова начинал обход, и агент не подключался никогда.
    """
    root = tmp_path / "user"
    root.mkdir()
    make_tree(root)
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, read_only=False, watcher="poll", token=b"secret")

    class SlowList(server.server_cls):
        def _snapshot(self):
            time.sleep(1.5)
            return super()._snapshot()

    class Impatient(Bridge):
        SILENCE = 0.5

    server.server_cls = SlowList
    server.start_background()
    bridge = Impatient(server.address, PROTO, token=b"secret")
    try:
        assert bridge.wait_ready(6)
        assert bridge.call({"op": "stat", "path": "pkg0/mod00.py"})["ok"]
    finally:
        bridge.close()
        server.stop()
