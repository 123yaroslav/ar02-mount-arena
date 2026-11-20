"""Цикл событий и транспорт. Протокол написан без ввода-вывода, здесь его окружение.

Протокол вызывает env.now(), env.send(bytes), env.set_timer(delay, key) и у клиента
env.reply(op_id, result). В симуляторе эти вызовы обслуживает раннер с виртуальным
временем, здесь их обслуживает один поток с selectors и настоящим временем. Сообщение
протокола идет по TCP рамкой из 4 байт длины и тела.

Кроме сообщений протокола транспорт возит ping и pong для аренды свежести. Их рамка
это служебное значение вместо длины и 8 байт номера. Протокол их не видит. Conn на
любой стороне сразу отвечает pong на ping, а pong отдает в on_pong. Поэтому serve и
mount должны быть одной версии навыка.
"""

from __future__ import annotations

import collections
import heapq
import itertools
import logging
import selectors
import socket
import struct
import threading
import time
from typing import Callable

log = logging.getLogger("ar02mount")

PING = 0xFFFFFFF0  # служебные значения поля длины, сообщения протокола такой длины не бывает
PONG = 0xFFFFFFF1


def tune_socket(sock: socket.socket, idle: int = 5, interval: int = 2, count: int = 3,
                user_timeout_ms: int = 20000) -> None:
    """Как соединение замечает обрыв.

    Keepalive шлет пробу после idle секунд тишины и рвет соединение после count проб без
    ответа, всего через idle + interval * count секунд. TCP_USER_TIMEOUT на Linux рвет
    соединение, если отправленные данные не подтверждены дольше user_timeout_ms. Медленная
    передача, у которой подтверждения идут, ни под одно правило не попадает.
    """
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", idle), ("TCP_KEEPALIVE", idle), ("TCP_KEEPINTVL", interval),
                        ("TCP_KEEPCNT", count), ("TCP_USER_TIMEOUT", user_timeout_ms)):
        opt = getattr(socket, name, None)
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, opt, value)
        except OSError:
            pass


class Loop:
    """Однопоточный цикл. Все вызовы протокола идут только из его потока."""

    def __init__(self) -> None:
        self.sel = selectors.DefaultSelector()
        self.timers: list[tuple[float, int, Callable[[], None]]] = []
        self.calls: collections.deque[Callable[[], None]] = collections.deque()
        self.lock = threading.Lock()
        self.seq = itertools.count()
        self.running = False
        self._r, self._w = socket.socketpair()
        self._r.setblocking(False)
        self._w.setblocking(False)
        self.sel.register(self._r, selectors.EVENT_READ, self._wakeup)

    @staticmethod
    def now() -> float:
        return time.monotonic()

    def call_later(self, delay: float, cb: Callable[[], None]) -> None:
        heapq.heappush(self.timers, (self.now() + max(0.0, delay), next(self.seq), cb))

    def call_soon_threadsafe(self, cb: Callable[[], None]) -> None:
        with self.lock:
            self.calls.append(cb)
        try:
            self._w.send(b"x")
        except (BlockingIOError, OSError):
            pass

    def _wakeup(self, _mask: int) -> None:
        try:
            while self._r.recv(4096):
                pass
        except (BlockingIOError, OSError):
            pass

    def _guard(self, cb: Callable[[], None]) -> None:
        try:
            cb()
        except Exception:  # noqa: BLE001
            log.exception("ошибка в обработчике цикла")

    def run(self) -> None:
        self.running = True
        while self.running:
            timeout = None
            if self.timers:
                timeout = max(0.0, self.timers[0][0] - self.now())
            if self.calls:
                timeout = 0.0
            for key, mask in self.sel.select(timeout):
                self._guard(lambda: key.data(mask))
            now = self.now()
            while self.timers and self.timers[0][0] <= now:
                _t, _s, cb = heapq.heappop(self.timers)
                self._guard(cb)
            while True:
                with self.lock:
                    if not self.calls:
                        break
                    cb = self.calls.popleft()
                self._guard(cb)

    def stop(self) -> None:
        self.running = False
        self.call_soon_threadsafe(lambda: None)


class Conn:
    """Рамочное соединение поверх неблокирующего сокета."""

    def __init__(self, loop: Loop, sock: socket.socket, on_message: Callable[[bytes], None],
                 on_close: Callable[[], None] | None = None) -> None:
        self.loop = loop
        self.sock = sock
        self.on_message = on_message
        self.on_close = on_close
        self.rbuf = bytearray()
        self.wbuf = bytearray()
        self.closed = False
        self.bytes_out = 0
        self.bytes_in = 0
        self.messages_out = 0
        self.messages_in = 0
        self.pings = 0
        self.last_rx = loop.now()
        self.on_pong: Callable[[int], None] | None = None
        sock.setblocking(False)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        loop.sel.register(sock, selectors.EVENT_READ, self._ready)

    def send(self, data: bytes) -> None:
        if self.closed:
            return
        if len(data) >= PING:
            raise ValueError("сообщение протокола слишком большое для рамки")
        self.wbuf += struct.pack(">I", len(data))
        self.wbuf += data
        self.bytes_out += len(data) + 4
        self.messages_out += 1
        self._flush()

    def ping(self, seq: int) -> None:
        self._control(PING, seq)

    def _control(self, kind: int, seq: int) -> None:
        if self.closed:
            return
        self.wbuf += struct.pack(">IQ", kind, seq)
        self.bytes_out += 12
        self._flush()

    def _flush(self) -> None:
        while self.wbuf:
            try:
                n = self.sock.send(self.wbuf)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                return
            del self.wbuf[:n]
        events = selectors.EVENT_READ | (selectors.EVENT_WRITE if self.wbuf else 0)
        self.loop.sel.modify(self.sock, events, self._ready)

    def _ready(self, mask: int) -> None:
        if mask & selectors.EVENT_WRITE:
            self._flush()
        if not mask & selectors.EVENT_READ or self.closed:
            return
        try:
            chunk = self.sock.recv(1 << 20)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.close()
            return
        self.rbuf += chunk
        self.bytes_in += len(chunk)
        self.last_rx = self.loop.now()
        while len(self.rbuf) >= 4:
            n = struct.unpack(">I", self.rbuf[:4])[0]
            if n in (PING, PONG):
                if len(self.rbuf) < 12:
                    break
                seq = struct.unpack(">Q", self.rbuf[4:12])[0]
                del self.rbuf[:12]
                if n == PING:
                    self.pings += 1
                    self._control(PONG, seq)
                elif self.on_pong is not None:
                    self.on_pong(seq)
                if self.closed:
                    return
                continue
            if len(self.rbuf) < 4 + n:
                break
            frame = bytes(self.rbuf[4 : 4 + n])
            del self.rbuf[: 4 + n]
            self.messages_in += 1
            self.on_message(frame)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.loop.sel.unregister(self.sock)
        except (KeyError, ValueError):
            pass
        self.sock.close()
        if self.on_close:
            self.on_close()


class Env:
    """Окружение протокола: настоящее время, отправка в соединение, таймеры цикла."""

    def __init__(self, loop: Loop, conn: Conn | None = None,
                 reply: Callable[[int, dict], None] | None = None) -> None:
        self.loop = loop
        self.conn = conn
        self._reply = reply
        self.obj = None

    def now(self) -> float:
        return self.loop.now()

    def send(self, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("send принимает только bytes")
        if self.conn is not None:
            self.conn.send(bytes(data))

    def set_timer(self, delay: float, key=None) -> None:
        obj = self.obj
        self.loop.call_later(float(delay), lambda: obj.on_timer(key))

    def reply(self, op_id: int, result: dict) -> None:
        if self._reply is None:
            raise RuntimeError("reply доступен только клиенту")
        self._reply(op_id, result)
