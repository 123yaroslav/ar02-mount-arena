"""Сервер протокола монтирования. Работает на машине пользователя рядом с папкой.

Механизм M1, зеркало метаданных. По запросу клиента сервер отдает снимок метаданных
всего дерева: путь, тип узла и размер файла, без содержимого. Снимок сжимается
zlib и уходит одним сообщением.

Об изменении папки пользователем сервер сообщает клиенту коротким уведомлением,
чтобы тот убрал затронутый путь из зеркала.

Остальные операции выполняются над папкой как раньше, по одному запросу.

Интерфейс (его вызывает раннер, менять сигнатуры нельзя).
Server(env, fs, config)          env.now(), env.send(bytes), env.set_timer(delay, key)
                                 fs это папка пользователя: stat, listdir, read, create, write,
                                 truncate, mkdir, unlink, rename. Ошибка ФС приходит исключением
                                 с атрибутом code (ENOENT, EACCES, EROFS и другие).
on_start()                       сессия началась
on_message(data)                 пришло сообщение от клиента
on_local_change(path)            пользователь изменил path в своей папке (как inotify)
on_timer(key)                    сработал таймер
"""

import json
import struct
import zlib

MIN_COMPRESS = 512  # мельче сжатие не окупает накладных расходов
LEVEL = 3  # zlib: 4-5x на тексте кейса при ~200 МБ/с
TEXTBYTES = bytes(range(32, 127)) + b"\t\n\r\f\b"
SAMPLE = 512


def looks_text(block):
    """Дешевая проверка: доля непечатных байт в выборке не больше 5%."""
    sample = block[:SAMPLE]
    if not sample:
        return False
    return len(sample.translate(None, TEXTBYTES)) * 20 <= len(sample)


def parent_of(path):
    return path.rsplit("/", 1)[0] if "/" in path else ""


def name_of(path):
    return path.rsplit("/", 1)[-1]


def pack(header, payload=b""):
    h = json.dumps(header, separators=(",", ":")).encode()
    return struct.pack(">I", len(h)) + h + payload


def unpack(data):
    n = struct.unpack(">I", data[:4])[0]
    return json.loads(data[4 : 4 + n]), data[4 + n :]


class Server:
    def __init__(self, env, fs, config):
        self.env = env
        self.fs = fs
        self.config = config
        self.snap = None

    def on_start(self):
        pass

    # снимок метаданных

    def _tree(self):
        """Строки "путь<TAB>d", "путь<TAB>f<TAB>размер", "путь<TAB>l"."""
        fs = self.fs
        out = []
        stack = [""]
        while stack:
            d = stack.pop()
            try:
                names = fs.listdir(d)
            except Exception:
                continue
            for name in names:
                p = d + "/" + name if d else name
                try:
                    st = fs.stat(p)
                except Exception as e:
                    if getattr(e, "code", None) == "EACCES":
                        out.append(p + "\tl")
                        continue
                    raise
                if st["type"] == "dir":
                    out.append(p + "\td")
                    stack.append(p)
                else:
                    out.append(p + "\tf\t" + str(st["size"]))
        return "\n".join(out)

    def _snapshot(self):
        if self.snap is None:
            self.snap = zlib.compress(self._tree().encode(), 6)
        return self.snap

    # операции

    def on_message(self, data):
        h, payload = unpack(data)
        if h.get("t") == "mut":
            self.apply_one(h, payload)
            self.env.send(pack({"t": "ack", "s": h.get("s", 0)}))
            return
        req = h.pop("req")
        if h.get("op") == "snap":
            self.env.send(pack({"req": req, "snap": True}, self._snapshot()))
            return
        out = b""
        try:
            resp, out = self.execute(h, payload)
        except Exception as e:
            code = getattr(e, "code", None)
            if code is None:
                raise
            resp = {"ok": False, "error": code}
        resp["req"] = req
        self.env.send(pack(resp, out))

    def apply_one(self, h, payload):
        """Применить запись, которую клиент уже подтвердил агенту."""
        fs = self.fs
        op = h["op"]
        path = h.get("path")
        try:
            if op == "create":
                fs.create(path)
            elif op == "write":
                fs.write(path, h["offset"], payload)
            elif op == "truncate":
                fs.truncate(path, h["size"])
            elif op == "mkdir":
                fs.mkdir(path)
            elif op == "unlink":
                fs.unlink(path)
            elif op == "rename":
                fs.rename(path, h["dst"])
        except Exception as e:
            if getattr(e, "code", None) is None:
                raise

    def readahead(self, path, max_file, max_total):
        """Содержимое следующих по алфавиту файлов каталога после path."""
        base = parent_of(path)
        name = name_of(path)
        try:
            entries = self.fs.listdir(base)
        except Exception:
            return [], b""
        i = 0
        n = len(entries)
        while i < n and entries[i] <= name:
            i += 1
        blobs = []
        manifest = []
        used = 0
        while i < n and used < max_total:
            child = base + "/" + entries[i] if base else entries[i]
            i += 1
            try:
                st = self.fs.stat(child)
            except Exception:
                continue
            if st["type"] != "file":
                continue
            size = st["size"]
            if size <= 0 or size > max_file or used + size > max_total:
                break
            try:
                data = self.fs.read(child, 0, size)
            except Exception:
                break
            blobs.append(data)
            manifest.append([name_of(child), len(data)])
            used += len(data)
        return manifest, b"".join(blobs)

    def execute(self, h, payload):
        fs, op, path = self.fs, h["op"], h.get("path")
        if op == "stat":
            st = fs.stat(path)
            return {"ok": True, "type": st["type"], "size": st["size"]}, b""
        if op == "listdir":
            return {"ok": True, "entries": fs.listdir(path)}, b""
        if op == "read":
            body = fs.read(path, h["offset"], h["size"])
            resp = {"ok": True, "has_data": True, "dlen": len(body)}
            hint = h.get("pf")
            if isinstance(hint, list) and len(hint) >= 2:
                try:
                    max_file, max_total = int(hint[0]), int(hint[1])
                except Exception:
                    max_file = max_total = 0
                if max_total > 0:
                    manifest, blobs = self.readahead(path, max_file, max_total)
                    if manifest:
                        resp["pf"] = manifest
                        body = body + blobs
            return self._maybe_zip(resp, body)
        if op == "create":
            fs.create(path)
        elif op == "write":
            fs.write(path, h["offset"], payload)
        elif op == "truncate":
            fs.truncate(path, h["size"])
        elif op == "mkdir":
            fs.mkdir(path)
        elif op == "unlink":
            fs.unlink(path)
        elif op == "rename":
            fs.rename(path, h["dst"])
        elif op != "flush":
            raise ValueError(f"unknown op {op}")
        return {"ok": True}, b""

    def _maybe_zip(self, resp, body):
        """Сжать полезную нагрузку read, если это окупается. Признак текста берем из основного блока."""
        n = len(body)
        if n >= MIN_COMPRESS:
            head = body[: int(resp.get("dlen", n))]
            if looks_text(head):
                packed = zlib.compress(body, LEVEL)
                if len(packed) + 8 < n:
                    resp["z"] = True
                    return resp, packed
        return resp, body

    def on_local_change(self, path):
        self.snap = None
        self.env.send(pack({"ntf": 1, "p": path}))

    def on_timer(self, key):
        pass
