"""Обрыв связи между мостом и сервером. Между ними встает прокси, который умеет рвать
соединения, глотать данные клиента и не пускать новые подключения.

Проверяется следующее. После обрыва мост сам переподключается. Правка пользователя за
время обрыва видна после него. Операция во время обрыва ждет не дольше timeout. Запись,
начатая до обрыва, у S24 получает EIO и не применяется, а у s24wb уже подтверждена агенту
и досылается из журнала.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ar02mount.realfs import wait_until  # noqa: E402

PROTO = os.environ.get("AR02_PROTOCOL", "s24")
from ar02mount.session import Bridge, ServeSession  # noqa: E402


class Proxy:
    def __init__(self, target: tuple[str, int]) -> None:
        self.target = target
        self.lsock = socket.create_server(("127.0.0.1", 0))
        self.address = self.lsock.getsockname()[:2]
        self.pairs: list[tuple[socket.socket, socket.socket]] = []
        self.lock = threading.Lock()
        self.is_up = threading.Event()
        self.is_up.set()
        self.blackhole = False
        self.partition = False  # данные пропадают в обе стороны, соединение не закрывается
        self.stalled = False  # данные ждут в прокси и доходят потом, как повтор TCP после заминки
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                return
            if not self.is_up.is_set():
                c.close()
                continue
            s = socket.create_connection(self.target)
            with self.lock:
                self.pairs.append((c, s))
            threading.Thread(target=self._pump, args=(c, s, True), daemon=True).start()
            threading.Thread(target=self._pump, args=(s, c, False), daemon=True).start()

    def _pump(self, a: socket.socket, b: socket.socket, upstream: bool) -> None:
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                if (upstream and self.blackhole) or self.partition:
                    continue
                while self.stalled:
                    time.sleep(0.01)
                b.sendall(data)
        except OSError:
            pass
        self._drop(a, b)

    @staticmethod
    def _drop(*socks: socket.socket) -> None:
        for x in socks:
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            x.close()

    def cut(self) -> None:
        with self.lock:
            pairs, self.pairs = self.pairs, []
        for c, s in pairs:
            self._drop(c, s)

    def down(self) -> None:
        self.is_up.clear()
        self.cut()

    def down_seen(self, bridge: Bridge) -> None:
        """Обрыв, и ждем, пока мост его заметит. Иначе S24 успеет ответить из снимка."""
        self.down()
        assert wait_until(lambda: not bridge.connected.is_set(), timeout=5)

    def up(self) -> None:
        self.blackhole = False
        self.partition = False
        self.stalled = False
        self.is_up.set()

    def close(self) -> None:
        self.lsock.close()
        self.cut()


@pytest.fixture()
def net(tmp_path):
    root = tmp_path / "user"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("v1\n")
    (root / "pkg" / "b.py").write_text("old\n")
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, watcher="poll", token=b"secret")
    server.start_background()
    proxy = Proxy(server.address)
    bridge = Bridge(proxy.address, PROTO, token=b"secret", timeout=10)
    assert bridge.wait_ready(10)
    yield root, proxy, bridge
    bridge.close()
    proxy.close()
    server.stop()


def read(bridge: Bridge, path: str) -> bytes | None:
    return bridge.call({"op": "read", "path": path, "offset": 0, "size": 1000}).get("data")


def test_reconnect_sees_edits_made_during_outage(net):
    root, proxy, bridge = net
    assert read(bridge, "pkg/a.py") == b"v1\n"
    proxy.down_seen(bridge)
    (root / "pkg" / "a.py").write_text("v2\n")
    (root / "pkg" / "new.py").write_text("fresh\n")
    result = {}
    t = threading.Thread(target=lambda: result.update(bridge.call({"op": "stat", "path": "pkg/new.py"})))
    t.start()
    time.sleep(1.0)
    assert t.is_alive(), "операция во время обрыва должна ждать, а не падать сразу"
    proxy.up()
    t.join(10)
    assert result.get("ok"), result
    assert read(bridge, "pkg/a.py") == b"v2\n"
    assert bridge.stats()["reconnects"] >= 1


def test_operation_gives_up_after_timeout(tmp_path):
    root = tmp_path / "user"
    root.mkdir()
    (root / "a.txt").write_text("x")
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, watcher="poll")
    server.start_background()
    proxy = Proxy(server.address)
    bridge = Bridge(proxy.address, PROTO, timeout=1.0)
    try:
        assert bridge.wait_ready(10)
        proxy.down_seen(bridge)
        t0 = time.monotonic()
        assert bridge.call({"op": "stat", "path": "a.txt"})["error"] == "EIO"
        assert time.monotonic() - t0 < 3
        proxy.up()
        assert wait_until(lambda: bridge.call({"op": "stat", "path": "a.txt"}).get("ok"), timeout=10, step=0.2)
    finally:
        bridge.close()
        proxy.close()
        server.stop()


def test_write_in_flight_during_outage(net):
    root, proxy, bridge = net
    assert read(bridge, "pkg/b.py") == b"old\n"
    proxy.blackhole = True  # запись уходит в никуда, ответа сервера не будет
    result = {}
    t = threading.Thread(target=lambda: result.update(
        bridge.call({"op": "write", "path": "pkg/b.py", "offset": 0, "data": b"new\n"})))
    t.start()
    time.sleep(0.5)
    proxy.cut()
    t.join(10)
    proxy.up()
    if PROTO == "s24wb":
        # отложенная запись уже подтверждена агенту, мост дошлет ее из журнала
        assert result.get("ok"), result
        assert wait_until(lambda: (root / "pkg" / "b.py").read_bytes() == b"new\n", timeout=10, step=0.05)
        assert bridge.stats()["replayed"] >= 1
    else:
        # синхронная запись не получила ответа, агент видит ошибку, диск не тронут
        assert result.get("error") == "EIO", result
        assert wait_until(lambda: bridge.call({"op": "stat", "path": "pkg/b.py"}).get("ok"), timeout=10, step=0.1)
        assert (root / "pkg" / "b.py").read_bytes() == b"old\n"
    assert read(bridge, "pkg/b.py") == (root / "pkg" / "b.py").read_bytes()


def test_silent_partition_never_serves_stale_cache(net):
    """Тихий разрыв. Байты пропадают, соединение живо, уведомление о правке не дойдет.

    Без аренды клиент отдавал бы старое содержимое из буфера, пока TCP не заметит обрыв.
    С арендой чтение, начатое позже правки больше чем на 1 с, либо ждет, либо получает
    новую версию, либо EIO по таймауту, но не старую версию.
    """
    root, proxy, bridge = net
    assert read(bridge, "pkg/a.py") == b"v1\n"
    proxy.partition = True
    time.sleep(0.2)
    (root / "pkg" / "a.py").write_text("v2\n")
    edit = time.monotonic()
    stale_late = []
    end = edit + 3.0
    while time.monotonic() < end:
        t0 = time.monotonic()
        data = read(bridge, "pkg/a.py")
        if data == b"v1\n" and t0 - edit > 1.0:
            stale_late.append(round(t0 - edit, 2))
        time.sleep(0.05)
    assert not stale_late, stale_late
    proxy.up()
    assert wait_until(lambda: read(bridge, "pkg/a.py") == b"v2\n", timeout=20, step=0.2)


def test_long_silence_triggers_reconnect(net):
    """5 с без единого байта от сервера мост сам объявляет обрыв и дозванивается."""
    root, proxy, bridge = net
    assert read(bridge, "pkg/a.py") == b"v1\n"
    proxy.partition = True
    t0 = time.monotonic()
    # прокси принимает новые подключения, поэтому мост дозванивается сразу
    assert wait_until(lambda: bridge.stats()["reconnects"] >= 1, timeout=Bridge.SILENCE + 3, step=0.05)
    assert time.monotonic() - t0 > Bridge.SILENCE - 0.5
    (root / "pkg" / "a.py").write_text("v3\n")
    proxy.up()
    assert wait_until(lambda: read(bridge, "pkg/a.py") == b"v3\n", timeout=20, step=0.2)
