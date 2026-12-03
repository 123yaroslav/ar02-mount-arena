"""Журнал отложенных записей на диске песочницы.

s24wb отвечает агенту на мутацию сразу и досылает ее серверу следом. Пока сервер не
подтвердил доставку, мутация живет в журнале моста. Здесь его копия на диске, чтобы
падение процесса mount не теряло уже подтвержденные агенту записи.

Устройство. Файл в формате JSONL, по строке на мутацию. Строка дописывается и
сбрасывается на диск через fsync до того, как агент получит ответ. Байты записи лежат в
base64. Когда сервер подтвердил все отложенные мутации, файл обрезается до нуля. Файл
всегда содержит все неподтвержденные мутации в порядке, в каком агент их сделал, и иногда
еще несколько уже доставленных перед ними. Повтор доставленной мутации в том же порядке
безопасен, а правку человека защищает сверка версии при досылке, см. session.Bridge.

Падение посреди дописывания оставляет оборванную последнюю строку. При чтении она
отбрасывается с предупреждением, ее мутация агенту подтверждена не была.

Один журнал держит один процесс, файл берется под flock.
"""

from __future__ import annotations

import base64
import fcntl
import json
import logging
import os

log = logging.getLogger("ar02mount")


def encode(op: dict) -> str:
    row = {k: v for k, v in op.items() if k != "data"}
    if op.get("data") is not None:
        row["data_b64"] = base64.b64encode(op["data"]).decode()
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False)


def decode(line: str) -> dict:
    row = json.loads(line)
    if not isinstance(row, dict) or "op" not in row:
        raise ValueError("строка журнала без op")
    if "data_b64" in row:
        row["data"] = base64.b64decode(row.pop("data_b64"))
    return row


class Journal:
    def __init__(self, path: str, fsync: bool = True) -> None:
        self.path = os.path.expanduser(path)
        self.fsync = fsync
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.f = open(self.path, "a+b")
        try:
            fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise SystemExit(f"журнал {self.path} занят другим процессом mount") from None
        self.lines = 0
        self.torn = 0

    def load(self) -> list[dict]:
        """Мутации, которые прошлый процесс не успел доставить."""
        self.f.seek(0)
        raw = self.f.read()
        ops: list[dict] = []
        rows = raw.split(b"\n")
        tail = rows.pop()  # после последнего перевода строки, у целого файла пусто
        for i, row in enumerate(rows):
            if not row.strip():
                continue
            try:
                ops.append(decode(row.decode()))
            except (ValueError, UnicodeDecodeError):
                self.torn += 1
                log.warning("журнал %s: строка %d испорчена, пропускаю", self.path, i + 1)
        if tail.strip():
            self.torn += 1
            log.warning("журнал %s: последняя строка оборвана при падении, ее мутация агенту не подтверждалась",
                        self.path)
        self.rewrite(ops)
        if ops:
            log.warning("журнал %s: %d недоставленных мутаций, дошлю после подключения", self.path, len(ops))
        return ops

    def _sync(self) -> None:
        self.f.flush()
        if self.fsync:
            os.fsync(self.f.fileno())

    def append(self, op: dict) -> None:
        self.f.seek(0, os.SEEK_END)
        self.f.write((encode(op) + "\n").encode())
        self._sync()
        self.lines += 1

    def clear(self) -> None:
        if self.lines == 0:
            return
        self.f.truncate(0)
        self._sync()
        self.lines = 0

    def rewrite(self, ops: list[dict]) -> None:
        """Заменить содержимое на ops. Новый файл рядом, fsync и rename, потом новый flock."""
        if not ops:
            self.f.truncate(0)
            self._sync()
            self.lines = 0
            return
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as t:
            for op in ops:
                t.write((encode(op) + "\n").encode())
            t.flush()
            os.fsync(t.fileno())
        os.replace(tmp, self.path)
        old = self.f
        self.f = open(self.path, "a+b")
        fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        old.close()
        self.lines = len(ops)

    def close(self) -> None:
        try:
            fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.f.close()
