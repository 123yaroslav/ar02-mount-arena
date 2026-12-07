"""Папка пользователя на настоящем диске и слежение за ее правками.

RealFS повторяет фасад симулятора (mountsim/fs.py, LocalFS). Путь относительный, без
ведущего слеша, выход за корень через `..` или ссылку дает EACCES, запись в режиме
только для чтения дает EROFS. Ошибка ФС приходит исключением FSError с полем code,
как ждет серверная часть протокола.

Watcher сообщает серверу о правках пользователя. Свои записи сессии он отсеивает
по состоянию пути. После каждой мутации RealFS запоминает размер, тип и mtime пути и
его родителя вместе с сессией, которая ее сделала. Событие, после которого состояние
совпадает с запомненным, этой сессии не шлется. Другим сессиям оно шлется, для них
это чужая правка.

Сверка версии для каждой мутации. Перед мутацией сессии сервер ставит guard, функцию,
которая по пути отвечает, менял ли человек этот путь после правок, известных мосту.
Если менял, запись, усечение и создание файла уходят в копию рядом
<имя>.agent-conflict-<время>, а unlink, rename, mkdir и rmdir пропускаются. Так запись
агента, которая застряла в TCP на время короткой заминки связи и пришла позже правки
человека, его файл не затирает. Следующие такие записи той же сессии в этот путь идут в
ту же копию. Запись, которую мост сделал, уже зная о правке человека, идет в сам файл.
Копию и ее каталог RealFS записывает в own с пометкой CONFLICT, поэтому они не считаются
правкой человека, но уведомление о них получают все сессии.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import shutil
import stat as st
import threading
import time
from typing import Callable

log = logging.getLogger("ar02mount")


class FSError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def split_path(path: str) -> list[str]:
    if not isinstance(path, str) or path.startswith("/") or "\x00" in path:
        raise FSError("EACCES")
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise FSError("EACCES")
            parts.pop()
        else:
            parts.append(part)
    return parts


def _code(e: OSError) -> str:
    return errno.errorcode.get(e.errno or 0, "EIO")


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


class RealFS:
    def __init__(self, root: str, read_only: bool = False) -> None:
        self.root = os.path.realpath(root)
        self.read_only = read_only
        self.own: dict[str, tuple] = {}
        self.writer = None  # сессия, чья мутация сейчас выполняется
        self.guard: Callable[[str], bool] | None = None  # человек менял путь после правок, известных мосту
        self.diverted: dict[tuple, str] = {}  # (сессия, путь) -> копия конфликта
        self.on_divert: Callable[[str, str | None, str], None] | None = None
        self.lock = threading.Lock()
        self._walk: dict[str, os.stat_result] | None = None

    # --- обход всей папки -------------------------------------------------
    @contextlib.contextmanager
    def walk_cache(self):
        """Быстрый обход папки на время одного сообщения, им сервер собирает список всех файлов.

        Протокол обходит папку парами listdir и stat. Обычный stat проверяет каждую часть
        пути отдельным обращением к диску, на 100 тысячах файлов список собирался дольше
        5 с, и агент не мог подключиться. Внутри этого блока listdir читает каталог одним
        scandir и запоминает сведения о файлах, а stat берет их из памяти. Память живет
        только до конца сообщения, поэтому устареть не успевает.
        """
        self._walk = {}
        try:
            yield
        finally:
            self._walk = None

    # --- пути -----------------------------------------------------------
    def _abs(self, path: str, allow_missing: bool = False) -> str:
        parts = split_path(path)
        cur = self.root
        for i, part in enumerate(parts):
            cur = os.path.join(cur, part)
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                if allow_missing and i == len(parts) - 1:
                    return cur
                raise FSError("ENOENT") from None
            except OSError as e:
                raise FSError(_code(e)) from None
            if st.S_ISLNK(info.st_mode):
                raise FSError("EACCES")
            if i < len(parts) - 1 and not st.S_ISDIR(info.st_mode):
                raise FSError("ENOTDIR")
        return cur

    def _writable(self) -> None:
        if self.read_only:
            raise FSError("EROFS")

    # --- чтение ---------------------------------------------------------
    def stat(self, path: str) -> dict:
        info = self._walk.get(path) if self._walk is not None else None
        if info is None:
            info = os.lstat(self._abs(path))
        if st.S_ISDIR(info.st_mode):
            return {"type": "dir", "size": 0, "mtime": info.st_mtime}
        if st.S_ISREG(info.st_mode):
            return {"type": "file", "size": info.st_size, "mtime": info.st_mtime}
        raise FSError("EACCES")

    def listdir(self, path: str) -> list[str]:
        p = self._abs(path)
        try:
            if self._walk is None:
                return sorted(os.listdir(p))
            names = []
            with os.scandir(p) as it:
                for e in it:
                    names.append(e.name)
                    try:
                        # родитель уже проверен в _abs, значит, путь до файла без ссылок
                        self._walk[f"{path}/{e.name}" if path else e.name] = e.stat(follow_symlinks=False)
                    except OSError:
                        pass
            return sorted(names)
        except OSError as e:
            raise FSError(_code(e)) from None

    def read(self, path: str, offset: int = 0, size: int = 1 << 62) -> bytes:
        if offset < 0 or size < 0:
            raise FSError("EINVAL")
        p = self._abs(path)
        try:
            with open(p, "rb") as f:
                f.seek(offset)
                return f.read(size)
        except OSError as e:
            raise FSError(_code(e)) from None

    # --- изменения ------------------------------------------------------
    CONFLICT = "conflict"  # пометка в own для копий, которые делает сам сервер

    def _record_own(self, paths: list[str], writer) -> None:
        with self.lock:
            for path in paths:
                for q in (path, parent_of(path)):
                    self.own[q] = (self.state(q), writer)

    def forget_writer(self, writer) -> None:
        """Сессия закончилась, ее копии конфликта больше не продолжаются."""
        for key in [k for k in self.diverted if k[0] == writer]:
            del self.diverted[key]

    def _divert(self, op: dict) -> bool:
        """True, если мутация ушла в копию рядом или пропущена из-за правки человека."""
        if self.guard is None or self.read_only:
            return False
        kind, path = op["op"], op["path"]
        paths = [path] + ([op["dst"]] if op.get("dst") else [])
        key = (self.writer, path)
        if not any(self.guard(p) for p in paths):
            self.diverted.pop(key, None)  # мост уже видел правку человека, пишем в сам файл
            return False
        content = kind in ("create", "write", "truncate")
        if not content:
            log.warning("человек менял %s, %s агента пропущен", ", ".join(paths), kind)
            if self.on_divert is not None:
                self.on_divert(path, None, kind)
            return True
        held = self.diverted.get(key)
        if held is not None:
            try:
                self._apply_ops(self._abs(held, allow_missing=True), [op])
            except FSError:
                held = None  # копию успели удалить, заводим новую
            else:
                self._record_own([held], self.CONFLICT)
                return True
        saved = self.save_conflict(path, [op])
        if saved is None:
            return False
        self.diverted[key] = saved
        log.warning("человек менял %s, версия агента в %s", path, saved)
        if self.on_divert is not None:
            self.on_divert(path, saved, kind)
        return True

    def _mutate(self, paths: list[str], action: Callable[[], None]) -> None:
        self._writable()
        try:
            action()
        except OSError as e:
            raise FSError(_code(e)) from None
        with self.lock:
            for path in paths:
                for q in (path, parent_of(path)):
                    self.own[q] = (self.state(q), self.writer)

    def create(self, path: str) -> None:
        p = self._abs(path, allow_missing=True)
        if os.path.isdir(p):
            raise FSError("EISDIR")
        if self._divert({"op": "create", "path": path}):
            return
        self._mutate([path], lambda: open(p, "wb").close())

    def write(self, path: str, offset: int, data: bytes) -> None:
        if offset < 0:
            raise FSError("EINVAL")
        self._abs(path, allow_missing=True)  # проверка пути до сверки, файла может уже не быть
        if self._divert({"op": "write", "path": path, "offset": offset, "data": data}):
            return
        p = self._abs(path)

        def act() -> None:
            with open(p, "r+b") as f:
                f.seek(offset)
                f.write(data)

        self._mutate([path], act)

    def truncate(self, path: str, size: int) -> None:
        if size < 0:
            raise FSError("EINVAL")
        self._abs(path, allow_missing=True)
        if self._divert({"op": "truncate", "path": path, "size": size}):
            return
        p = self._abs(path)
        self._mutate([path], lambda: os.truncate(p, size))

    def mkdir(self, path: str) -> None:
        p = self._abs(path, allow_missing=True)
        if self._divert({"op": "mkdir", "path": path}):
            return
        self._mutate([path], lambda: os.mkdir(p))

    def unlink(self, path: str) -> None:
        p = self._abs(path)
        if os.path.isdir(p):
            raise FSError("EISDIR")
        if self._divert({"op": "unlink", "path": path}):
            return
        self._mutate([path], lambda: os.unlink(p))

    def rmdir(self, path: str) -> None:
        p = self._abs(path)
        if self._divert({"op": "rmdir", "path": path}):
            return
        self._mutate([path], lambda: os.rmdir(p))

    def rename(self, src: str, dst: str) -> None:
        a = self._abs(src)
        b = self._abs(dst, allow_missing=True)
        if self._divert({"op": "rename", "path": src, "dst": dst}):
            return
        self._mutate([src, dst], lambda: os.replace(a, b))
        if os.path.isdir(b):
            # Watcher сообщит и о путях внутри каталога. Без этого они выглядели бы правкой
            # человека, и следующие записи агента в них уходили бы в копию конфликта.
            inner = []
            for top, dirs, files in os.walk(b):
                rel = os.path.relpath(top, b)
                for name in dirs + files:
                    tail = name if rel == "." else f"{rel}/{name}"
                    inner += [f"{dst}/{tail}", f"{src}/{tail}"]
            self._record_own(inner, self.writer)

    # --- состояние для отсева своих событий ----------------------------
    def state(self, path: str) -> tuple:
        try:
            info = os.lstat(os.path.join(self.root, path) if path else self.root)
        except OSError:
            return ("absent",)
        return (st.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)

    def is_own(self, path: str, writer=None) -> bool:
        with self.lock:
            known = self.own.get(path)
        return known is not None and known[1] == writer and known[0] == self.state(path)

    def is_own_any(self, path: str) -> bool:
        """Нынешнее состояние пути оставила мутация какой-то сессии, а не человек."""
        with self.lock:
            known = self.own.get(path)
        return known is not None and known[0] == self.state(path)

    # --- конфликт при досылке ------------------------------------------
    def save_conflict(self, path: str, ops: list[dict]) -> str | None:
        """Сохранить версию агента рядом с файлом, который человек поменял.

        Файл человека не трогается. Рядом появляется <имя>.agent-conflict-<время>. Если
        первая мутация агента create или truncate до нуля, агент переписал файл целиком, и
        копия собирается с пустого места. Иначе агент правил часть файла, и его записи
        накладываются на нынешнюю версию человека, копию стоит просмотреть глазами. Копия
        собирается на диске, а не в памяти, большой файл память не съест.
        """
        self._writable()
        parts = split_path(path)
        if not parts:
            raise FSError("EINVAL")
        content = [op for op in ops if op.get("op") in ("create", "truncate", "write")]
        if not content:
            return None
        first = content[0]
        full = first["op"] == "create" or (first["op"] == "truncate" and int(first.get("size", 1)) == 0)
        parent = "/".join(parts[:-1])
        try:
            folder = self._abs(parent) if parent else self.root
            if not os.path.isdir(folder):
                raise FSError("ENOTDIR")
        except FSError:
            parent, folder = "", self.root  # каталог человек успел удалить, кладем в корень
        stamp = time.strftime("%Y%m%d-%H%M%S")
        name = f"{parts[-1]}.agent-conflict-{stamp}"
        n = 1
        while os.path.lexists(os.path.join(folder, name)):
            n += 1
            name = f"{parts[-1]}.agent-conflict-{stamp}-{n}"
        copy = os.path.join(folder, name)
        try:
            with open(copy, "xb") as out:
                if not full:
                    try:
                        with open(self._abs(path), "rb") as src:
                            shutil.copyfileobj(src, out)
                    except (FSError, OSError):
                        pass  # файла человека уже нет, копия с пустого места
        except OSError as e:
            raise FSError(_code(e)) from None
        self._apply_ops(copy, content)
        saved = f"{parent}/{name}" if parent else name
        self._record_own([saved], self.CONFLICT)
        return saved

    @staticmethod
    def _apply_ops(target: str, ops: list[dict]) -> None:
        """Наложить create, truncate и write на файл копии."""
        try:
            for op in ops:
                if op["op"] == "create":
                    open(target, "wb").close()
                elif op["op"] == "truncate":
                    os.truncate(target, int(op["size"]))
                elif op["op"] == "write":
                    with open(target, "r+b") as f:
                        f.seek(int(op["offset"]))
                        f.write(op.get("data", b""))
        except OSError as e:
            raise FSError(_code(e)) from None


def _signature(info: os.stat_result, dir_meta: bool) -> tuple:
    kind = st.S_IFMT(info.st_mode)
    if kind == st.S_IFDIR and not dir_meta:
        return (kind,)
    return (kind, info.st_size, info.st_mtime_ns)


def scan_tree(root: str, dir_meta: bool = True) -> dict[str, tuple]:
    """Обход папки. Путь от корня и подпись, это тип, размер и время правки.

    При dir_meta=False у каталога в подписи только тип. Время правки каталога меняется
    от каждого файла внутри, а файлы обход видит и сам.
    """
    out: dict[str, tuple] = {}
    stack = [""]
    while stack:
        rel = stack.pop()
        try:
            entries = list(os.scandir(os.path.join(root, rel) if rel else root))
        except OSError:
            continue
        for e in entries:
            path = f"{rel}/{e.name}" if rel else e.name
            try:
                info = e.stat(follow_symlinks=False)
            except OSError:
                continue
            out[path] = _signature(info, dir_meta)
            if e.is_dir(follow_symlinks=False):
                stack.append(path)
    return out


class Sweeper:
    """Сверка папки на случай, когда система потеряла событие о правке.

    inotify теряет события при переполнении очереди, FSEvents при всплеске правок. Без
    сверки агент видел бы старый файл, пока тот не изменится снова. Сверка раз в period
    секунд обходит папку и сравнивает ее с тем, о чем watcher уже сообщил. Если подпись
    файла другая, сверка ждет GRACE секунд, вдруг событие в пути, и только потом сообщает
    сама. Так при живых событиях сверка молчит и не шлет ничего дважды.

    Обход занимает не больше 5% времени. На большой папке период растет сам.
    """

    GRACE = 0.15

    def __init__(self, root: str, callback: Callable[[str], None], period: float = 0.5) -> None:
        self.root = root
        self.callback = callback
        self.base_period = period
        self.period = period
        self.scan_seconds = 0.0
        self.hits = 0
        self.lock = threading.Lock()
        self.known = scan_tree(root, dir_meta=False)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    @property
    def max_delay(self) -> float:
        """За сколько сверка найдет потерянное событие, в худшем случае."""
        return self.period + self.GRACE + 2 * self.scan_seconds

    def _stat(self, rel: str) -> tuple | None:
        try:
            return _signature(os.lstat(os.path.join(self.root, rel)), False)
        except OSError:
            return None

    def remember(self, rel: str) -> None:
        """Watcher сообщил о пути. Запоминаем его подпись, чтобы сверка не сообщала повторно."""
        sig = self._stat(rel)
        with self.lock:
            if sig is None:
                self.known.pop(rel, None)
            else:
                self.known[rel] = sig

    def sweep(self) -> list[str]:
        """Один проход. Возвращает пути, о которых сообщила сама сверка."""
        t0 = time.monotonic()
        cur = scan_tree(self.root, dir_meta=False)
        self.scan_seconds = max(self.scan_seconds, time.monotonic() - t0)
        self.period = max(self.base_period, 20 * self.scan_seconds)
        with self.lock:
            suspects = [p for p in cur.keys() | self.known.keys() if cur.get(p) != self.known.get(p)]
        if not suspects or self.stopped.wait(self.GRACE):
            return []
        found = []
        for path in sorted(suspects):
            sig = self._stat(path)
            with self.lock:
                if self.known.get(path) == sig:
                    continue  # событие успело прийти
                if sig is None:
                    self.known.pop(path, None)
                else:
                    self.known[path] = sig
            found.append(path)
        for path in found:
            self.hits += 1
            log.warning("сверка нашла правку без события, %s", path)
            self.callback(path)
        return found

    def _run(self) -> None:
        while not self.stopped.wait(self.period):
            self.sweep()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()


class PollWatcher:
    """Опрос дерева раз в interval секунд. Запасной вариант без внешних пакетов.

    Правка видна опросу не позже чем через interval плюс два обхода дерева, если она
    случилась во время обхода после того, как он прошел этот файл. max_delay это оценка
    этой задержки по самому долгому обходу, ее сервер сообщает мосту, и мост укорачивает
    аренду свежести.
    """

    def __init__(self, root: str, callback: Callable[[str], None], interval: float = 0.2) -> None:
        self.root = root
        self.callback = callback
        self.interval = interval
        self.scan_seconds = 0.0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.prev = self._scan()

    @property
    def max_delay(self) -> float:
        return self.interval + 2 * self.scan_seconds

    def _scan(self) -> dict[str, tuple]:
        t0 = time.monotonic()
        out = scan_tree(self.root)
        self.scan_seconds = max(self.scan_seconds, time.monotonic() - t0)
        return out

    def _run(self) -> None:
        prev = self.prev
        while not self.stopped.wait(self.interval):
            cur = self._scan()
            for path in set(prev) | set(cur):
                if prev.get(path) != cur.get(path):
                    self.callback(path)
            prev = cur

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()


class WatchdogWatcher:
    """inotify на Linux, FSEvents на macOS, ReadDirectoryChangesW на Windows.

    События система иногда теряет, поэтому рядом работает сверка папки, см. Sweeper.
    sweep это ее период в секундах, 0 выключает.
    """

    max_delay = 0.05  # события приходят за миллисекунды, 0,05 с это запас

    def __init__(self, root: str, callback: Callable[[str], None], sweep: float = 0.5) -> None:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        self.root = root
        outer = self

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):  # noqa: ANN001
                if event.event_type not in ("created", "deleted", "modified", "moved"):
                    return
                for raw in (event.src_path, getattr(event, "dest_path", "")):
                    if raw:
                        outer._emit(os.fsdecode(raw))

        self.callback = callback
        self.sweeper = Sweeper(root, callback, sweep) if sweep > 0 else None
        self.observer = Observer()
        self.observer.schedule(Handler(), root, recursive=True)

    def _emit(self, raw: str) -> None:
        rel = os.path.relpath(raw, self.root)
        if rel == ".":
            rel = ""
        if rel.startswith(".."):
            return
        rel = rel.replace(os.sep, "/")
        if self.sweeper is not None and rel:
            self.sweeper.remember(rel)
        self.callback(rel)

    def start(self) -> None:
        self.observer.start()
        if self.sweeper is not None:
            self.sweeper.start()

    def stop(self) -> None:
        if self.sweeper is not None:
            self.sweeper.stop()
        self.observer.stop()


def make_watcher(root: str, callback: Callable[[str], None], kind: str = "auto", sweep: float = 0.5):
    if kind in ("auto", "watchdog"):
        try:
            return WatchdogWatcher(root, callback, sweep)
        except ImportError:
            if kind == "watchdog":
                raise
            log.warning("watchdog не установлен, слежу опросом раз в 0.2 с")
    return PollWatcher(root, callback)


def wait_until(pred: Callable[[], bool], timeout: float, step: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()
