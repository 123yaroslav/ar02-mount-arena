"""Сессия монтирования поверх TCP. Сервер у пользователя и мост клиента в песочнице.

Код протокола берется из protocols/<имя> без изменений. Три расширения для настоящей
ФС сделаны подклассами, а не правкой выращенного кода.

1. rmdir. В сценариях кейса каталоги не удаляются, поэтому в протоколе нет этой
   операции. Сервер выполняет ее как остальные мутации, клиент S24 считает ее мутацией
   и сбрасывает кэш пути.
2. Переименование каталога. В симуляторе оно запрещено, а на диске нужно. Клиент S24
   при сбросе каталога забывает и все пути под ним, иначе stat старого пути отвечал бы
   из кэша.
3. mtime. Протокол передает только тип и размер. Мост ставит пути время последнего
   сброса кэша, чтобы make и редакторы видели, что файл изменился.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hmac
import importlib
import itertools
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

from .cache import BoundedPrefixes
from .journal import Journal
from .loop import Conn, Env, Loop, tune_socket
from .realfs import FSError, RealFS, make_watcher, wait_until

log = logging.getLogger("ar02mount")
PROTOCOLS = Path(__file__).resolve().parents[1] / "protocols"
MUTATING = {"create", "write", "truncate", "mkdir", "unlink", "rmdir", "rename"}
_loaded: dict[str, tuple[type, type]] = {}


def load_protocol(name: str) -> tuple[type, type]:
    """Классы Client и Server протокола. В одном процессе живет один протокол."""
    if name in _loaded:
        return _loaded[name]
    if _loaded:
        raise RuntimeError("в одном процессе можно загрузить только один протокол")
    base = PROTOCOLS / name
    if not (base / "protocol" / "client.py").exists():
        raise SystemExit(f"нет протокола {name} в {PROTOCOLS}")
    sys.path.insert(0, str(base))
    client_mod = importlib.import_module("protocol.client")
    server_mod = importlib.import_module("protocol.server")
    if hasattr(client_mod, "MUTATIONS"):
        client_mod.MUTATIONS.add("rmdir")

    class MountServer(server_mod.Server):
        def execute(self, h, payload):
            if h.get("op") == "rmdir":
                self.fs.rmdir(h["path"])
                return {"ok": True}, b""
            return super().execute(h, payload)

    base = client_mod.Client

    def __init__(self, env, config):
        base.__init__(self, env, config)
        self.mtimes = {}

    def _invalidate(self, path):
        was_dir = self.meta.get(path) == ("d",) or path in self.kids
        base._invalidate(self, path)
        now = time.time()
        self.mtimes[path] = now
        self.mtimes[path.rsplit("/", 1)[0] if "/" in path else ""] = now
        if was_dir:
            prefix = path + "/" if path else ""
            for p in [p for p in self.meta if p.startswith(prefix)]:
                self.meta.pop(p, None)
                self.pre.pop(p, None)
                self.gen[p] = self.gen.get(p, 0) + 1
            for d in [d for d in self.kids if d.startswith(prefix)]:
                self.kids.pop(d, None)

    attrs = {"__init__": __init__}
    if hasattr(base, "_invalidate"):
        # Кэш путей есть только у S24. baseline и classic расширение 2 не нужно.
        attrs["_invalidate"] = _invalidate
    MountClient = type("MountClient", (base,), attrs)
    _loaded[name] = (MountClient, MountServer)
    return _loaded[name]


def parse_addr(addr: str, default_host: str = "127.0.0.1") -> tuple[str, int]:
    host, _, port = addr.rpartition(":")
    return host or default_host, int(port)


def _public(op: dict) -> dict:
    """Операция без служебных полей моста, в таком виде ее видит протокол."""
    return {k: v for k, v in op.items() if not k.startswith("_")}


def _paths(op: dict) -> list[str]:
    return [op[k] for k in ("path", "dst") if op.get(k) is not None]


def _wire(op: dict) -> dict:
    row = {k: v for k, v in _public(op).items() if k != "data"}
    if op.get("data") is not None:
        row["data_b64"] = base64.b64encode(op["data"]).decode()
    return row


def _unwire(row: dict) -> dict:
    op = {k: v for k, v in row.items() if k != "data_b64"}
    if "data_b64" in row:
        op["data"] = base64.b64decode(row["data_b64"])
    return op


class ServeSession:
    """Сервер у пользователя. Каждое подключение это своя сессия протокола.

    Сессии не мешают друг другу. Правку пользователя получают все. Свою мутацию сессия
    не получает обратно уведомлением, а остальные получают, как правку пользователя.

    Номера правок человека. Сервер считает правки, которые не сделала ни одна сессия.
    useq это номер последней такой правки, last_user[путь] номер последней правки пути.
    Номер запуска inst случаен, после перезапуска serve старые номера ничего не значат.
    Номер useq едет в каждом pong, так мост знает, какие правки уже учтены в его буфере.
    Перед досылкой журнала мост спрашивает, менял ли человек пути после этих номеров, и
    сервер сохраняет версию агента рядом с файлом, если менял.

    Перед каждой мутацией мост шлет base, номер последней правки человека, которую он
    видел. Сервер хранит его по соединению и сверяет каждую мутацию сессии, см. RealFS.
    Это закрывает короткую заминку связи без переподключения. Запись агента ждет в TCP,
    человек тем временем правит файл, и запись приходит уже после его правки.
    """

    def __init__(self, root: str, listen: tuple[str, int], protocol: str = "s24",
                 read_only: bool = False, watcher: str = "auto", token: bytes = b"",
                 sweep: float = 0.5) -> None:
        _client_cls, self.server_cls = load_protocol(protocol)
        self.token = token
        self.fs = RealFS(root, read_only)
        self.read_only = read_only
        self.loop = Loop()
        self.listener = socket.create_server(listen, reuse_port=False)
        self.listener.setblocking(False)
        self.address = self.listener.getsockname()[:2]
        self.sessions: dict[Conn, object] = {}
        self.inst = secrets.token_hex(8)
        self.useq = 0
        self.last_user: dict[str, int] = {}
        self.conflicts_saved = 0
        self.known: dict[Conn, int] = {}  # номер правки человека, известный мосту, по соединению
        self.diverted_now: list[str] = []  # пути, чьи мутации ушли в копию за текущую рамку
        self.dispatch_conn: Conn | None = None
        self.fs.on_divert = self._diverted
        self.watcher = make_watcher(self.fs.root, self._changed, watcher, sweep)
        import selectors

        self.loop.sel.register(self.listener, selectors.EVENT_READ, self._accept)

    def _accept(self, _mask: int) -> None:
        sock, addr = self.listener.accept()
        tune_socket(sock)
        log.info("подключение %s", addr)
        env = Env(self.loop)
        conn = Conn(self.loop, sock, lambda data: self._hello(conn, env, data), None)
        env.conn = conn
        if not self.token:
            self._hello(conn, env, b"")

    def _hello(self, conn: Conn, env: Env, data: bytes) -> None:
        """Первая рамка клиента это токен, если сервер запущен с токеном."""
        if self.token and not hmac.compare_digest(data, self.token):
            log.warning("неверный токен, соединение закрыто")
            conn.close()
            return
        server = self.server_cls(env, self.fs, {"read_only": self.read_only, "staleness_seconds": 1.0})
        env.obj = server
        first = [True]

        def on_message(frame: bytes) -> None:
            if first[0]:
                # первое сообщение сессии это запрос списка всех файлов
                first[0] = False
                with self.fs.walk_cache():
                    self._dispatch(conn, server, frame)
            else:
                self._dispatch(conn, server, frame)

        conn.on_message = on_message
        conn.on_close = lambda: self._closed(conn)
        conn.pong_extra = lambda: self.useq
        conn.on_ctrl = lambda obj: self._ctrl(conn, obj)
        self.sessions[conn] = server
        log.info("сессия началась, всего %d", len(self.sessions))
        # useq в hello нужен мосту без аренды, иначе до первой правки его base был бы 0
        conn.ctrl({"t": "hello", "inst": self.inst, "useq": self.useq,
                   "watch_delay": round(self.watcher.max_delay, 3)})
        server.on_start()

    def _ctrl(self, conn: Conn, obj: dict) -> None:
        kind, rid = obj.get("t"), obj.get("id")
        if kind == "base":
            # после перезапуска serve старые номера ничего не значат, считаем с нуля
            seq = obj.get("seq")
            self.known[conn] = int(seq) if obj.get("inst") == self.inst and seq is not None else 0
            return
        if kind == "guard":
            changed = sorted({path for path, inst, seq in obj.get("pairs", [])
                              if inst != self.inst or self.last_user.get(path, 0) > (seq if seq is not None else -1)})
            conn.ctrl({"t": "guard", "id": rid, "changed": changed})
        elif kind == "conflict":
            try:
                ops = [_unwire(row) for row in obj.get("ops", [])]
                saved, error = self.fs.save_conflict(obj["path"], ops), None
            except FSError as e:
                saved, error = None, e.code
            except Exception as e:  # noqa: BLE001
                log.exception("не вышло сохранить версию агента для %s", obj.get("path"))
                saved, error = None, type(e).__name__
            if saved:
                self.conflicts_saved += 1
                log.warning("конфликт в %s, правка человека сохранена, версия агента в %s", obj["path"], saved)
            conn.ctrl({"t": "conflict", "id": rid, "saved": saved, "error": error})

    def _dispatch(self, conn: Conn, server, frame: bytes) -> None:
        self.fs.writer = id(server)
        known = self.known.get(conn)
        if known is not None:
            self.fs.guard = lambda path: self.last_user.get(path, 0) > known
        self.diverted_now = []
        self.dispatch_conn = conn
        try:
            server.on_message(frame)
        finally:
            self.fs.writer = None
            self.fs.guard = None
            self.dispatch_conn = None
        for path in self.diverted_now:
            # ответ ok уже ушел, теперь клиент должен забыть свою версию пути
            server.on_local_change(path)

    def _diverted(self, path: str, saved: str | None, kind: str) -> None:
        if saved:
            self.conflicts_saved += 1
        self.diverted_now.append(path)
        if self.dispatch_conn is not None:
            # до ответа на мутацию, чтобы ближайший fsync агента уже вернул EIO
            self.dispatch_conn.ctrl({"t": "diverted", "path": path, "saved": saved, "op": kind})

    def _closed(self, conn: Conn) -> None:
        self.known.pop(conn, None)
        server = self.sessions.pop(conn, None)
        if server is not None:
            self.fs.forget_writer(id(server))
            log.info("сессия закончилась, осталось %d", len(self.sessions))

    def _changed(self, path: str) -> None:
        self.loop.call_soon_threadsafe(lambda: self._notify(path))

    def _notify(self, path: str) -> None:
        human = not self.fs.is_own_any(path)
        if human:
            self.useq += 1
            self.last_user[path] = self.useq
        for conn, server in list(self.sessions.items()):
            if not self.fs.is_own(path, id(server)):
                server.on_local_change(path)
            if human:
                # сразу за уведомлением, чтобы мост не ждал pong и не слал устаревший base
                conn.ctrl({"t": "useq", "seq": self.useq})

    def run(self) -> None:
        self.watcher.start()
        try:
            self.loop.run()
        finally:
            self.watcher.stop()

    def start_background(self) -> threading.Thread:
        t = threading.Thread(target=self.run, daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self.loop.stop()


class Bridge:
    """Клиент протокола в своем потоке. FUSE и тесты зовут call(op) из любых потоков.

    Переподключение. Обрыв замечают keepalive TCP и TCP_USER_TIMEOUT (Linux), см.
    loop.tune_socket. Медленную, но живую передачу они не рвут, потому что срабатывают
    только на тишину или на неподтвержденные данные. После обрыва мост сам дозванивается
    с паузами от 0,2 до 5 с. Новое подключение это новая сессия протокола со свежим
    снимком дерева, поэтому правки пользователя за время обрыва не теряются.

    Что видит агент. Операция ждет подключения не дольше timeout, потом получает EIO,
    так что монтирование не виснет навсегда. stat, listdir, read и flush, начатые до
    обрыва, повторяются после него. Мутация, начатая до обрыва, получает EIO, потому
    что неизвестно, дошла ли она. У s24wb подтвержденные агенту, но еще не доставленные
    мутации лежат в журнале и досылаются в новой сессии до любых других операций.
    Повтор create, write и truncate ничего не портит, а EEXIST от mkdir и ENOENT от
    unlink, rmdir и rename при повторе значат, что мутация уже дошла.

    Журнал на диске. С флагом journal подтвержденные агенту, но не доставленные мутации
    s24wb лежат еще и в файле, см. journal.py. Строка пишется с fsync до ответа агенту.
    Новый процесс mount читает файл и досылает его мутации первыми.

    Сверка версии при досылке. Каждая мутация агента получает базу, номер запуска сервера
    и номер последней правки человека, который мост знал на момент мутации (он приходит
    в pong). Перед досылкой мост одним служебным запросом спрашивает сервер, какие пути
    человек менял после этих номеров. Мутации остальных путей досылаются как раньше.
    Мутации измененных путей на файл человека не попадают. Сервер собирает из них версию
    агента и кладет рядом как <имя>.agent-conflict-<время>, мост пишет предупреждение и
    считает конфликты. unlink, rename и mkdir измененного пути пропускаются. Если сервер
    перезапускался, номера не сравнимы, и все пути журнала считаются измененными.

    Аренда свежести. Клиент протокола отвечает из своего буфера, пока сервер шлет
    уведомления о правках. Если связь молча пропала, уведомления не приходят, и буфер
    устаревает. Поэтому мост каждые PING_EVERY секунд шлет ping, сервер сразу отвечает
    pong. Pong идет по тому же соединению после всех уведомлений, отправленных раньше,
    значит, после pong на ping, отправленный в момент p, клиент знает обо всех правках
    до p минус задержка watcher. Операции идут в клиент протокола, только пока не истекла
    аренда p + LEASE, иначе ждут следующего pong. Обрыв мост объявляет сам после SILENCE
    секунд, за которые не пришло ни байта. Долгая пачка на медленном канале под это не
    попадает, байты идут, хотя pong стоит за ними в очереди.
    """

    RETRY = {"stat", "listdir", "read", "flush"}
    PING_EVERY = 0.25
    LEASE = 0.9  # окно свежести 1 с минус задержка watcher 0,05 с и запас
    MIN_LEASE = 0.3  # короче нельзя, ping идет раз в 0,25 с
    SILENCE = 5.0
    HELLO_WAIT = 120.0  # список всех файлов большой папки сервер собирает дольше SILENCE
    ALREADY = {"mkdir": "EEXIST", "unlink": "ENOENT", "rmdir": "ENOENT", "rename": "ENOENT"}

    def __init__(self, server: tuple[str, int], protocol: str = "s24", read_only: bool = False,
                 timeout: float = 120.0, token: bytes = b"", trace: str | None = None,
                 reconnect: bool = True, cache_bytes: int = 0, lease: bool = True,
                 journal: str | None = None, journal_fsync: bool = True) -> None:
        self.client_cls, _server_cls = load_protocol(protocol)
        self.server = server
        self.token = token
        self.timeout = timeout
        self.read_only = read_only
        self.reconnect = reconnect
        self.cache_bytes = cache_bytes  # предел буфера прочитанных файлов, 0 без предела
        self.lease = lease
        self.lease_until = 0.0
        self.ping_seq = itertools.count(1)
        self.pings: dict[int, float] = {}  # номер ping -> время отправки, ответа еще нет
        self.lease_waits = 0  # сколько операций ждали продления аренды
        # трасса операций в JSONL, по строке на операцию: время начала, длительность, итог
        trace = trace or os.environ.get("AR02MOUNT_TRACE")
        self.trace = open(trace, "a", buffering=1) if trace else None
        self.trace_lock = threading.Lock()
        self.loop = Loop()
        self.ids = itertools.count(1)
        self.futures: dict[int, concurrent.futures.Future] = {}
        self.inflight: dict[int, dict] = {}  # отданы текущему клиенту, ответа еще нет
        self.queued: list[tuple[int, dict]] = []  # пришли во время обрыва
        self.journal: list[dict] = []  # s24wb, подтверждены агенту, доставка не подтверждена
        self.pending_replay: list[dict] = []  # часть журнала, которую новая сессия еще не дослала
        self.pending_conflicts: list[tuple[str, list[dict]]] = []  # путь и мутации на сохранение рядом
        self.jfile = Journal(journal, journal_fsync) if journal else None
        if self.jfile is not None:
            self.journal = self.jfile.load()
        self.jids = itertools.count(max([op.get("_jid", 0) for op in self.journal] + [0]) + 1)
        self.server_inst: str | None = None
        self.lease_window = self.LEASE  # уточняется по задержке watcher из hello сервера
        self.useq_seen = 0  # номер последней правки человека, учтенной в буфере
        self.base_sent: tuple | None = None  # последний base, отправленный серверу
        self.ctrl_seq = itertools.count(1)
        self.ctrl_wait: dict[int, object] = {}
        self.conflicts = 0
        self.failed_deliveries = 0  # отложенные мутации, в которых сервер отказал
        self.unreported_failures: list = []  # еще не отданы агенту ошибкой flush
        self.fail_lock = threading.Lock()
        self.conflict_files: list[str] = []
        self.connected = threading.Event()
        self.closed = threading.Event()
        self.gen = 0
        self.ever_ready = False
        self.reconnects = 0
        self.replayed = 0
        self.conn: Conn | None = None
        self.client = None
        self.started = time.time()
        self.t0 = time.monotonic()
        self.attached_at = 0.0
        self.redial_delay = 0.2
        self.own_mtimes: dict[str, float] = {}
        sock = self._dial(30)
        self.thread = threading.Thread(target=self.loop.run, daemon=True)
        self.thread.start()
        self.loop.call_soon_threadsafe(lambda: self._attach(sock))

    # --- соединение, все методы ниже идут в потоке цикла -------------------
    def _dial(self, timeout: float) -> socket.socket:
        sock = socket.create_connection(self.server, timeout=timeout)
        tune_socket(sock)
        return sock

    def _attach(self, sock: socket.socket) -> None:
        self.gen += 1
        gen = self.gen
        self.attached_at = time.monotonic()
        holder: dict = {}
        env = Env(self.loop, reply=lambda op_id, result: self._reply(gen, op_id, result))
        conn = Conn(self.loop, sock, lambda data: self._got(holder["client"], data), lambda: self._lost(gen))
        conn.on_pong = lambda seq, extra=None: self._pong(gen, seq, extra)
        conn.on_ctrl = lambda obj: self._on_ctrl(gen, obj)
        self.ctrl_wait = {}
        self.useq_seen = 0
        env.conn = conn
        if self.token:
            conn.send(self.token)
        client = self.client_cls(env, {"read_only": self.read_only, "staleness_seconds": 1.0})
        holder["client"] = env.obj = client
        if self.cache_bytes and isinstance(getattr(client, "pre", None), dict):
            client.pre = BoundedPrefixes(self.cache_bytes)
        if hasattr(client, "_async_done"):
            self._watch_delivery(client)
        self.conn, self.client = conn, client
        self.lease_until = 0.0
        self.pings = {}
        if self.lease:
            self._tick(gen)
        client.on_start()
        if conn.closed or gen != self.gen:
            # соединение умерло, пока сессия поднималась. _lost уже вернул журнал на место
            return
        self.pending_replay, self.journal = self.journal, []
        self._guard(gen)

    def _on_ctrl(self, gen: int, obj: dict) -> None:
        if gen != self.gen:
            return
        if obj.get("t") == "hello":
            if self.server_inst is not None and obj.get("inst") != self.server_inst:
                log.warning("сервер перезапускался, номера правок начались заново")
            self.server_inst = obj.get("inst")
            self.useq_seen = max(self.useq_seen, int(obj.get("useq") or 0))
            # Чем дольше сервер замечает правку, тем короче аренда. Иначе правка, которую
            # опрос заметил через 0,3 с, могла бы прийти позже окна свежести 1 с.
            delay = float(obj.get("watch_delay", 0.05))
            self.lease_window = max(self.MIN_LEASE, min(self.LEASE, 0.95 - delay))
            if 0.95 - delay < self.MIN_LEASE:
                log.warning("сервер замечает правки за %.2f с, свежесть за 1 с не гарантирована, "
                            "поставьте watchdog на стороне serve", delay)
            elif self.lease_window < self.LEASE:
                log.info("сервер замечает правки за %.2f с, аренда %.2f с", delay, self.lease_window)
            return
        if obj.get("t") == "useq":
            self.useq_seen = max(self.useq_seen, int(obj.get("seq") or 0))
            return
        if obj.get("t") == "diverted":
            # мутация пришла на сервер позже правки человека, которую агент не видел. В файл
            # она не попала, поэтому ближайший fsync агента вернет EIO
            with self.fail_lock:
                self.unreported_failures.append((obj.get("path"), "conflict"))
            self.conflicts += 1
            if obj.get("saved"):
                self.conflict_files.append(obj["saved"])
                log.warning("человек менял %s, правка человека цела, версия агента в %s",
                            obj.get("path"), obj["saved"])
            else:
                log.warning("человек менял %s, %s агента пропущен", obj.get("path"), obj.get("op"))
            return
        cb = self.ctrl_wait.pop(obj.get("id"), None)
        if cb is not None:
            cb(obj)

    def _guard(self, gen: int) -> None:
        """Перед досылкой узнать у сервера, какие пути журнала человек менял."""
        if gen != self.gen:
            return
        if not self.pending_replay:
            self._replay(gen)
            return
        pairs = []
        for op in self.pending_replay:
            base = op.get("_base") or [None, None]
            for path in _paths(op):
                pairs.append([path, base[0], base[1]])
        rid = next(self.ctrl_seq)
        self.ctrl_wait[rid] = lambda obj: self._guarded(gen, set(obj.get("changed") or []))
        self.conn.ctrl({"t": "guard", "id": rid, "pairs": pairs})

    def _guarded(self, gen: int, changed: set) -> None:
        if gen != self.gen:
            return
        if changed:
            keep: list[dict] = []
            divert: dict[str, list[dict]] = {}
            for op in self.pending_replay:
                hit = [p for p in _paths(op) if p in changed]
                if not hit:
                    keep.append(op)
                elif op["op"] in ("write", "truncate", "create"):
                    divert.setdefault(op["path"], []).append(op)
                else:
                    self.conflicts += 1
                    log.warning("человек менял %s за время обрыва, %s агента не досылаю",
                                ", ".join(hit), op["op"])
            self.pending_replay = keep
            self.pending_conflicts = list(divert.items())
        self._save_conflicts(gen)

    def _save_conflicts(self, gen: int) -> None:
        """По одному пути отдать серверу мутации агента, он сохранит их рядом с файлом."""
        if gen != self.gen:
            return
        if not self.pending_conflicts:
            self._replay(gen)
            return
        path, ops = self.pending_conflicts[0]
        rid = next(self.ctrl_seq)

        def done(obj: dict) -> None:
            if gen != self.gen:
                return
            self.pending_conflicts.pop(0)
            self.conflicts += 1
            if obj.get("saved"):
                self.conflict_files.append(obj["saved"])
                log.warning("человек менял %s за время обрыва, его версия осталась, версия агента в %s",
                            path, obj["saved"])
            else:
                log.error("человек менял %s за время обрыва, версию агента сохранить не вышло, %s",
                          path, obj.get("error"))
            self._save_conflicts(gen)

        self.ctrl_wait[rid] = done
        self.conn.ctrl({"t": "conflict", "id": rid, "path": path, "ops": [_wire(op) for op in ops]})

    def _got(self, client, data: bytes) -> None:
        # хоть одно сообщение от сервера значит, что токен принят и сервер наш
        self.ever_ready = True
        client.on_message(data)

    def _watch_delivery(self, client) -> None:
        """Журнал s24wb пустеет, когда сервер подтвердил все отложенные мутации.

        Если сервер отказал в отложенной мутации (у человека кончилось место, он удалил
        каталог или запретил запись), агент уже получил ok, вернуть его нельзя. Мост пишет
        предупреждение, считает отказ в stats и отдает EIO на ближайший flush, то есть на
        fsync агента. Так потеря записи не проходит молча.
        """
        done = client._async_done

        def wrapped(req, header):
            path = (client.async_reqs.get(req) or (None, 0))[0]
            if not header.get("ok"):
                with self.fail_lock:
                    self.failed_deliveries += 1
                    self.unreported_failures.append((path, header.get("error")))
                log.warning("отложенная запись %s не дошла до пользователя, сервер ответил %s",
                            path, header.get("error"))
            done(req, header)
            if not client.async_reqs and client is self.client and self.connected.is_set():
                self._journal_clear()

        client._async_done = wrapped

    def _replay(self, gen: int) -> None:
        """Досылка журнала по одной мутации, потом операции, которые ждали подключения."""
        if gen != self.gen:
            return
        if not self.pending_replay:
            self._resume()
            return
        op = self.pending_replay.pop(0)
        op_id = -next(self.ids)

        def back(result: dict) -> None:
            if not result.get("ok") and result.get("error") != self.ALREADY.get(op["op"]):
                log.error("отложенная мутация %s %s не дошла после обрыва, %s",
                          op["op"], op.get("path"), result.get("error"))
            self.replayed += 1
            self._replay(gen)

        self.futures[op_id] = _Callback(back)
        self._send_base(op)
        self.inflight[op_id] = op
        self.client.on_op(op_id, _public(op))

    def _resume(self) -> None:
        if not getattr(self.client, "async_reqs", None):
            self._journal_clear()
        retry = sorted(self.inflight.items())
        self.inflight = {}
        self.connected.set()
        pending, self.queued = retry + sorted(self.queued), []
        for op_id, op in pending:
            self._submit(op_id, op, draining=True)

    # --- аренда свежести ---------------------------------------------------
    def _leased(self) -> bool:
        return not self.lease or self.loop.now() < self.lease_until

    def _tick(self, gen: int) -> None:
        conn = self.conn
        if gen != self.gen or self.closed.is_set() or conn is None or conn.closed:
            return
        now = self.loop.now()
        # пока список файлов не пришел, сервер занят обходом папки и на ping не отвечает
        silence = self.SILENCE if getattr(self.client, "ready", True) else self.HELLO_WAIT
        for seq in [k for k, t in self.pings.items() if now - t > 2 * silence]:
            del self.pings[seq]
        if self.pings and now - conn.last_rx > silence and now - min(self.pings.values()) > silence:
            log.warning("от сервера ни байта %.0f с, считаю связь потерянной", now - conn.last_rx)
            conn.close()  # дальше _lost и переподключение
            return
        seq = next(self.ping_seq)
        self.pings[seq] = now
        conn.ping(seq)
        self.loop.call_later(self.PING_EVERY, lambda: self._tick(gen))

    def _pong(self, gen: int, seq: int, useq: int | None = None) -> None:
        if gen != self.gen:
            return
        if useq is not None:
            self.useq_seen = max(self.useq_seen, useq)
        sent = self.pings.pop(seq, None)
        if sent is None:
            return
        for older in [k for k in self.pings if k < seq]:
            del self.pings[older]
        self.lease_until = max(self.lease_until, sent + self.lease_window)
        if self.queued and self.connected.is_set() and self._leased():
            pending, self.queued = sorted(self.queued), []
            for op_id, op in pending:
                self._submit(op_id, op, draining=True)

    def _lost(self, gen: int) -> None:
        if gen != self.gen:
            return
        resumed = self.connected.is_set()
        self.connected.clear()
        self.ctrl_wait = {}
        if resumed and not getattr(self.client, "async_reqs", None):
            # все отложенные мутации сервер уже подтвердил. Только если сессия успела
            # подняться, иначе журнал еще чужой, у нового клиента своих записей нет
            self.journal.clear()
        interrupted = []
        for op_id, op in sorted(self.inflight.items()):
            if op_id < 0:
                interrupted.append(op)  # досылка прервалась на этой мутации
                self.inflight.pop(op_id)
                self.futures.pop(op_id, None)
            elif op["op"] not in self.RETRY:
                self.inflight.pop(op_id)
                self._resolve(op_id, {"ok": False, "error": "EIO"})
        # порядок как у исходных мутаций. Досланные в этой сессии, прерванная, отложенные
        # на сохранение рядом, еще не досланные. Конфликт при следующей досылке найдется снова
        diverted = [op for _path, ops in self.pending_conflicts for op in ops]
        self.journal = self.journal + interrupted + diverted + self.pending_replay
        self.pending_replay, self.pending_conflicts = [], []
        if not self.journal and self.jfile is not None:
            self.jfile.clear()
        if self.closed.is_set() or not self.reconnect or not self.ever_ready:
            # первая сессия так и не началась, это неверный токен или чужой сервер
            self._fail_all()
            return
        if time.monotonic() - self.attached_at < 1.0:
            # сессия умерла сразу, сервер или туннель принимает и рвет. Не долбим его
            self.redial_delay = min(self.redial_delay * 2, 5.0)
        else:
            self.redial_delay = 0.2
        log.warning("связь с сервером потеряна, переподключаюсь")
        threading.Thread(target=self._redial, daemon=True).start()

    def _redial(self) -> None:
        delay = 0.2
        if self.redial_delay > 0.2:
            time.sleep(self.redial_delay)
        while not self.closed.is_set():
            try:
                sock = self._dial(10)
            except OSError:
                time.sleep(delay)
                delay = min(delay * 2, 5.0)
                continue
            self.reconnects += 1
            self.started = time.time()
            log.warning("переподключился, попытка %d", self.reconnects)
            self.loop.call_soon_threadsafe(lambda: self._attach(sock))
            return

    def _fail_all(self) -> None:
        self.closed.set()
        for op_id in list(self.inflight) + [i for i, _ in self.queued]:
            self._resolve(op_id, {"ok": False, "error": "EIO"})
        self.inflight, self.queued = {}, []

    def _submit(self, op_id: int, op: dict, draining: bool = False) -> None:
        if op_id not in self.futures:
            return  # вызывающий уже получил EIO по таймауту
        if not self.connected.is_set():
            if self.closed.is_set():
                self._resolve(op_id, {"ok": False, "error": "EIO"})
            else:
                self.queued.append((op_id, op))
            return
        if not self._leased() or (self.queued and not draining):
            # буфер клиента мог устареть, либо раньше в очереди уже стоят операции
            self.lease_waits += 1
            self.queued.append((op_id, op))
            return
        if op["op"] in MUTATING and "_base" not in op:
            # какие правки человека агент уже мог видеть, для сверки при досылке
            op["_base"] = [self.server_inst, self.useq_seen]
        self._send_base(op)
        self.inflight[op_id] = op
        self.client.on_op(op_id, _public(op))

    def _send_base(self, op: dict) -> None:
        """Перед мутацией сервер узнает, какие правки человека видел мост, когда агент ее сделал.

        base идет по тому же соединению перед рамкой мутации, клиент протокола шлет
        мутацию сразу в on_op. Сервер сверяет с ним каждую мутацию, см. ServeSession.
        """
        base = op.get("_base")
        if base is None or self.conn is None:
            return
        key = (self.gen, base[0], base[1])
        if key != self.base_sent:
            self.base_sent = key
            self.conn.ctrl({"t": "base", "inst": base[0], "seq": base[1]})

    def _reply(self, gen: int, op_id: int, result: dict) -> None:
        if gen != self.gen:
            return  # ответ старой сессии после обрыва
        op = self.inflight.pop(op_id, None)
        if op is not None and result.get("ok") and op["op"] in MUTATING:
            if getattr(self.client, "async_reqs", None):
                self.journal.append(op)
                if self.jfile is not None and "_jid" not in op:
                    # на диск до ответа агенту, иначе падение mount потеряет подтвержденную запись
                    op["_jid"] = next(self.jids)
                    self.jfile.append(op)
                    self._maybe_compact()
            else:
                self._journal_clear()
        self._resolve(op_id, result)

    def _journal_clear(self) -> None:
        """Все отложенные мутации доставлены. Файл обрезается, только если досылка закончена."""
        self.journal.clear()
        if self.jfile is not None and not self.pending_replay and not self.pending_conflicts \
                and not any(i < 0 for i in self.inflight):
            self.jfile.clear()

    def _maybe_compact(self) -> None:
        """При долгом непрерывном потоке записей файл растет, переписываем его по памяти."""
        live = len(self.journal) + len(self.pending_replay)
        if self.jfile is not None and self.jfile.lines > 2 * live + 256:
            replaying = [op for i, op in sorted(self.inflight.items()) if i < 0]
            diverted = [op for _path, ops in self.pending_conflicts for op in ops]
            self.jfile.rewrite(diverted + replaying + self.pending_replay + self.journal)

    def _resolve(self, op_id: int, result: dict) -> None:
        fut = self.futures.pop(op_id, None)
        if fut is not None and not fut.done():
            fut.set_result(result)

    # --- вызовы из любых потоков ----------------------------------------
    def call(self, op: dict) -> dict:
        if self.closed.is_set():
            return {"ok": False, "error": "EIO"}
        op_id = next(self.ids)
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.futures[op_id] = fut
        self.loop.call_soon_threadsafe(lambda: self._submit(op_id, op))
        t0 = time.monotonic()
        try:
            result = fut.result(self.timeout)
        except concurrent.futures.TimeoutError:
            self.futures.pop(op_id, None)
            result = {"ok": False, "error": "EIO"}
        if op["op"] == "flush" and result.get("ok"):
            with self.fail_lock:
                lost, self.unreported_failures = self.unreported_failures, []
            if lost:
                result = {"ok": False, "error": "EIO"}  # fsync узнает, что запись не дошла
        if self.trace is not None:
            self._record(op, result, t0)
        if result.get("ok") and op["op"] in MUTATING:
            now = time.time()
            for key in ("path", "dst"):
                if op.get(key) is not None:
                    path = op[key]
                    self.own_mtimes[path] = now
                    self.own_mtimes[path.rsplit("/", 1)[0] if "/" in path else ""] = now
        return result

    def _record(self, op: dict, result: dict, t0: float) -> None:
        row = {"t": round(t0 - self.t0, 6), "dt": round(time.monotonic() - t0, 6), "op": op["op"]}
        for key in ("path", "dst", "offset", "size"):
            if op.get(key) is not None:
                row[key] = op[key]
        if "data" in op:
            row["bytes"] = len(op["data"])
        if result.get("data") is not None:
            row["got"] = len(result["data"])
        row["ok"] = bool(result.get("ok"))
        if not row["ok"]:
            row["error"] = result.get("error")
        with self.trace_lock:
            self.trace.write(json.dumps(row) + "\n")

    def wait_ready(self, timeout: float = 60.0) -> bool:
        return wait_until(lambda: self.connected.is_set() and getattr(self.client, "ready", True), timeout)

    def mtime(self, path: str) -> float:
        seen = getattr(self.client, "mtimes", {}).get(path, 0.0)
        return max(self.started, seen, self.own_mtimes.get(path, 0.0))

    def stats(self) -> dict:
        conn = self.conn
        return {"messages_out": conn.messages_out, "messages_in": conn.messages_in,
                "bytes_out": conn.bytes_out, "bytes_in": conn.bytes_in,
                "reconnects": self.reconnects, "replayed": self.replayed, "lease_waits": self.lease_waits,
                "conflicts": self.conflicts, "journal": len(self.journal) + len(self.pending_replay),
                "failed_deliveries": self.failed_deliveries,
                **(self.client.pre.stats() if isinstance(getattr(self.client, "pre", None), BoundedPrefixes) else {})}

    def close(self) -> None:
        if self.connected.is_set() and not self.closed.is_set():
            self.call({"op": "flush"})
        self.closed.set()
        self.loop.call_soon_threadsafe(lambda: self.conn and self.conn.close())
        self.loop.stop()
        self.thread.join(5)
        if self.jfile is not None:
            self.jfile.close()


class _Callback:
    """Будущее для внутренних операций моста, ответ сразу уходит в функцию."""

    def __init__(self, fn) -> None:
        self.fn = fn

    def done(self) -> bool:
        return False

    def set_result(self, result: dict) -> None:
        self.fn(result)
