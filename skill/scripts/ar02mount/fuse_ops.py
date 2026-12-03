"""FUSE-обертка клиента. Вызовы ядра превращаются в операции агента из кейса.

Операции протокола это stat, listdir, read не больше 128 КБ за раз, create, write,
truncate, mkdir, unlink, rmdir, rename и flush. Чтение FUSE режется на куски по
границам 128 КБ, так S24 узнает последовательное чтение и догружает остаток файла.

Кэш ядра выключен (attr_timeout, entry_timeout и negative_timeout равны 0). Иначе
ядро само отвечало бы на stat из своей памяти до секунды, и вместе с запаздыванием
протокола правка пользователя могла бы стать видна позже T = 1 с. Кэш страниц ядро
сбрасывает при каждом open, потому что keep_cache не включен.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import time

from fuse import FUSE, FuseOSError, Operations  # fusepy

from .session import Bridge

log = logging.getLogger("ar02mount")
CHUNK = 128 * 1024


def _rel(path: str) -> str:
    return path.lstrip("/")


class MountOps(Operations):
    def __init__(self, bridge: Bridge, read_only: bool) -> None:
        self.bridge = bridge
        self.read_only = read_only
        self.uid = os.getuid()
        self.gid = os.getgid()

    def _call(self, **op) -> dict:
        res = self.bridge.call(op)
        if not res.get("ok"):
            raise FuseOSError(getattr(errno, str(res.get("error")), errno.EIO))
        return res

    # --- чтение ---------------------------------------------------------
    def getattr(self, path, fh=None):
        res = self._call(op="stat", path=_rel(path))
        t = self.bridge.mtime(_rel(path))
        common = {"st_uid": self.uid, "st_gid": self.gid, "st_atime": t, "st_mtime": t, "st_ctime": t}
        if res["type"] == "dir":
            return {**common, "st_mode": stat.S_IFDIR | 0o755, "st_nlink": 2, "st_size": 0}
        mode = 0o444 if self.read_only else 0o644
        size = int(res["size"])
        return {**common, "st_mode": stat.S_IFREG | mode, "st_nlink": 1, "st_size": size,
                "st_blocks": (size + 511) // 512, "st_blksize": CHUNK}

    def readdir(self, path, fh):
        res = self._call(op="listdir", path=_rel(path))
        return [".", "..", *res["entries"]]

    def open(self, path, flags):
        if self.read_only and flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC):
            raise FuseOSError(errno.EROFS)
        return 0

    def read(self, path, size, offset, fh):
        out = bytearray()
        rel = _rel(path)
        pos, end = offset, offset + size
        while pos < end:
            n = min(end, (pos // CHUNK + 1) * CHUNK) - pos
            data = self._call(op="read", path=rel, offset=pos, size=n)["data"]
            out += data
            if len(data) < n:
                break
            pos += n
        return bytes(out)

    def readlink(self, path):
        raise FuseOSError(errno.EACCES)

    def statfs(self, path):
        return {"f_bsize": CHUNK, "f_frsize": 4096, "f_blocks": 1 << 24, "f_bfree": 1 << 23,
                "f_bavail": 1 << 23, "f_files": 1 << 20, "f_ffree": 1 << 19, "f_namemax": 255}

    def access(self, path, amode):
        if self.read_only and amode & os.W_OK:
            raise FuseOSError(errno.EROFS)
        self.getattr(path)
        return 0

    # --- изменения ------------------------------------------------------
    def create(self, path, mode, fi=None):
        self._call(op="create", path=_rel(path))
        return 0

    def write(self, path, data, offset, fh):
        self._call(op="write", path=_rel(path), offset=offset, data=bytes(data))
        return len(data)

    def truncate(self, path, length, fh=None):
        self._call(op="truncate", path=_rel(path), size=length)

    def mkdir(self, path, mode):
        self._call(op="mkdir", path=_rel(path))

    def unlink(self, path):
        self._call(op="unlink", path=_rel(path))

    def rmdir(self, path):
        self._call(op="rmdir", path=_rel(path))

    def rename(self, old, new):
        self._call(op="rename", path=_rel(old), dst=_rel(new))

    # Права, владельцы и время протокол не передает. Принимаем молча, чтобы cp -p,
    # touch и tar не падали, и говорим об этом в SKILL.md.
    def chmod(self, path, mode):
        return 0

    def chown(self, path, uid, gid):
        return 0

    def utimens(self, path, times=None):
        return 0

    def symlink(self, target, source):
        raise FuseOSError(errno.EACCES)

    def link(self, target, source):
        raise FuseOSError(errno.EACCES)

    def mknod(self, path, mode, dev):
        raise FuseOSError(errno.EACCES)

    # У S24 записи синхронные, к ответу на write байты уже на диске пользователя. У s24wb
    # close не ждет доставки, запись и так дойдет за 1 с и лежит в журнале. А fsync ждет,
    # пока сервер подтвердит все отложенные записи, так программа знает, что байты у
    # пользователя. Во время обрыва fsync ждет связи не дольше --op-timeout, потом EIO.
    def flush(self, path, fh):
        return 0

    def fsync(self, path, datasync, fh):
        self._call(op="flush")
        return 0

    def release(self, path, fh):
        return 0

    def destroy(self, path):
        self.bridge.close()


def mount(bridge: Bridge, mountpoint: str, read_only: bool, threads: bool = True) -> None:
    started = time.monotonic()
    if not bridge.wait_ready(60):
        log.warning("снимок метаданных не пришел за 60 с, монтирую без него")
    log.info("снимок получен за %.2f с", time.monotonic() - started)
    # fusepy превращает True в «-o имя», а False в «имя=False», поэтому ro только если нужен
    extra = {"ro": True} if read_only else {}
    FUSE(MountOps(bridge, read_only), mountpoint, foreground=True, nothreads=not threads,
         fsname="ar02mount", attr_timeout=0, entry_timeout=0, negative_timeout=0,
         big_writes=True, max_read=CHUNK, **extra)
