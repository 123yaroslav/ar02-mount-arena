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
человека, его файл не затирает. Следующие записи той же сессии в этот путь идут в ту же
копию, пока они приходят чаще чем раз в DIVERT_HOLD секунд. Новое создание или усечение
до нуля, когда мост уже видел правку человека, снова пишет в сам файл.
"""

from __future__ import annotations

import errno
import logging
import os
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
        self.diverted: dict[tuple, tuple[str, float]] = {}  # (сессия, путь) -> (копия, время)
        self.on_divert: Callable[[str, str | None, str], None] | None = None
        self.lock = threading.Lock()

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
        info = os.lstat(self._abs(path))
        if st.S_ISDIR(info.st_mode):
            return {"type": "dir", "size": 0, "mtime": info.st_mtime}
        if st.S_ISREG(info.st_mode):
            return {"type": "file", "size": info.st_size, "mtime": info.st_mtime}
        raise FSError("EACCES")

    def listdir(self, path: str) -> list[str]:
        p = self._abs(path)
        try:
            return sorted(os.listdir(p))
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
    DIVERT_HOLD = 2.0

    def _divert(self, op: dict) -> bool:
        """True, если мутация ушла в копию рядом или пропущена из-за правки человека."""
        if self.guard is None and not self.diverted:
            return False
        kind, path = op["op"], op["path"]
        paths = [path] + ([op["dst"]] if op.get("dst") else [])
        hit = self.guard is not None and any(self.guard(p) for p in paths)
        key = (self.writer, path)
        held = self.diverted.get(key)
        now = time.monotonic()
        if held is not None and now - held[1] > self.DIVERT_HOLD:
            del self.diverted[key]
            held = None
        content = kind in ("create", "write", "truncate")
        if not hit:
            if held is None:
                return False
            if not content or kind == "create" or (kind == "truncate" and int(op.get("size", 1)) == 0):
                del self.diverted[key]  # мост уже видел правку человека и пишет файл заново
                return False
        if not content:
            log.warning("человек менял %s, %s агента пропущен", ", ".join(paths), kind)
            if self.on_divert is not None:
                self.on_divert(path, None, kind)
            return True
        if held is None:
            saved = self.save_conflict(path, [op])
            if saved is None:
                return False
            self.diverted[key] = (saved, now)
            log.warning("человек менял %s, версия агента в %s", path, saved)
            if self.on_divert is not None:
                self.on_divert(path, saved, kind)
            return True
        copy = self._abs(held[0], allow_missing=True)
        try:
            if kind == "create":
                open(copy, "wb").close()
            elif kind == "truncate":
                os.truncate(copy, int(op["size"]))
            else:
                with open(copy, "r+b") as f:
                    f.seek(int(op["offset"]))
                    f.write(op.get("data", b""))
        except OSError as e:
            raise FSError(_code(e)) from None
        self.diverted[key] = (held[0], now)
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
        """Сохранить версию агента рядом с файлом, который человек поменял за время обрыва.

        Файл человека не трогается. Рядом появляется <имя>.agent-conflict-<время>. Если
        первая мутация агента create или truncate до нуля, агент переписал файл целиком, и
        копия собирается с пустого места. Иначе агент правил часть файла, и его записи
        накладываются на нынешнюю версию человека, копию стоит просмотреть глазами.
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
        buf = bytearray()
        if not full:
            try:
                with open(self._abs(path), "rb") as f:
                    buf = bytearray(f.read())
            except (FSError, OSError):
                buf = bytearray()
        for op in content:
            if op["op"] == "create":
                buf = bytearray()
            elif op["op"] == "truncate":
                size = int(op["size"])
                buf = buf[:size] + bytearray(max(0, size - len(buf)))
            else:
                off, data = int(op["offset"]), op.get("data", b"")
                if len(buf) < off:
                    buf += bytearray(off - len(buf))
                buf[off : off + len(data)] = data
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
        try:
            with open(os.path.join(folder, name), "xb") as f:
                f.write(bytes(buf))
        except OSError as e:
            raise FSError(_code(e)) from None
        return f"{parent}/{name}" if parent else name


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
        out: dict[str, tuple] = {}
        stack = [""]
        while stack:
            rel = stack.pop()
            try:
                entries = list(os.scandir(os.path.join(self.root, rel) if rel else self.root))
            except OSError:
                continue
            for e in entries:
                path = f"{rel}/{e.name}" if rel else e.name
                try:
                    info = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                out[path] = (st.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)
                if e.is_dir(follow_symlinks=False):
                    stack.append(path)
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
    """inotify на Linux, FSEvents на macOS, ReadDirectoryChangesW на Windows."""

    max_delay = 0.05  # события приходят за миллисекунды, 0,05 с это запас

    def __init__(self, root: str, callback: Callable[[str], None]) -> None:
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
        self.observer = Observer()
        self.observer.schedule(Handler(), root, recursive=True)

    def _emit(self, raw: str) -> None:
        rel = os.path.relpath(raw, self.root)
        if rel == ".":
            rel = ""
        if rel.startswith(".."):
            return
        self.callback(rel.replace(os.sep, "/"))

    def start(self) -> None:
        self.observer.start()

    def stop(self) -> None:
        self.observer.stop()


def make_watcher(root: str, callback: Callable[[str], None], kind: str = "auto"):
    if kind in ("auto", "watchdog"):
        try:
            return WatchdogWatcher(root, callback)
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
