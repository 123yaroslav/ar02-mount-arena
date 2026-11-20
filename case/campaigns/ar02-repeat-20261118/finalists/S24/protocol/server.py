"""Сервер протокола монтирования. Работает на машине пользователя рядом с папкой.

Объединение M1 (зеркало метаданных) и M4 (дочитывание содержимого). По запросу
клиента сервер отдает снимок метаданных всего дерева: путь, тип узла и размер файла,
без содержимого. Снимок сжимается zlib и уходит одним сообщением.

Дочитывание содержимого. Если запрос read несет поле pf с бюджетами
[наибольший файл, всего байт], сервер после запрошенных байт досылает содержимое
следующих по алфавиту файлов того же каталога. Формат хвоста: на каждый файл
четырехбайтовая длина содержимого, само содержимое, двухбайтовая длина имени,
имя. Клиент разбирает хвост по dlen, который указывает длину основного ответа.

Об изменении папки пользователем сервер сообщает клиенту коротким уведомлением,
чтобы тот убрал затронутый путь из зеркала.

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

HEAD = struct.Struct(">I")
NAMELEN = struct.Struct(">H")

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



def pack(header, payload=b""):
    h = json.dumps(header, separators=(",", ":")).encode()
    return struct.pack(">I", len(h)) + h + payload


def unpack(data):
    n = struct.unpack(">I", data[:4])[0]
    return json.loads(data[4 : 4 + n]), data[4 + n :]


def parent_of(path):
    i = path.rfind("/")
    return path[:i] if i >= 0 else ""


def name_of(path):
    i = path.rfind("/")
    return path[i + 1 :]


def child_of(path, name):
    return name if not path else path + "/" + name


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
                p = child_of(d, name)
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

    # дочитывание содержимого

    def _packed(self, blob):
        """Байт флага, четырехбайтовая длина хранимого блока, затем сам блок.

        Длина нужна всегда: без нее нельзя найти границу несжатого блока в хвосте.
        """
        n = len(blob)
        if n >= MIN_COMPRESS and looks_text(blob):
            packed = zlib.compress(blob, LEVEL)
            if len(packed) + 8 < n:
                return b"\x01" + HEAD.pack(len(packed)) + packed
        return b"\x00" + HEAD.pack(n) + blob

    def _readahead(self, path, max_file, max_total):
        """Содержимое следующих по алфавиту файлов каталога после path."""
        fs = self.fs
        base = parent_of(path)
        name = name_of(path)
        try:
            entries = fs.listdir(base)
        except Exception:
            return b""
        i = 0
        n = len(entries)
        while i < n and entries[i] <= name:
            i += 1
        parts = []
        used = 0
        while i < n and used < max_total:
            child = child_of(base, entries[i])
            i += 1
            try:
                st = fs.stat(child)
            except Exception:
                continue
            if st["type"] != "file":
                continue
            size = st["size"]
            if size <= 0 or size > max_file or used + size > max_total:
                break
            try:
                data = fs.read(child, 0, size)
            except Exception:
                break
            blob = bytes(data)
            label = name_of(child).encode()
            if len(blob) != size or len(label) > 65535:
                break
            parts.append(self._packed(blob))
            parts.append(NAMELEN.pack(len(label)))
            parts.append(label)
            used += len(blob)
        return b"".join(parts)

    # операции

    def on_message(self, data):
        h, payload = unpack(data)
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

    def execute(self, h, payload):
        fs, op, path = self.fs, h["op"], h.get("path")
        if op == "stat":
            st = fs.stat(path)
            return {"ok": True, "type": st["type"], "size": st["size"]}, b""
        if op == "listdir":
            return {"ok": True, "entries": fs.listdir(path)}, b""
        if op == "read":
            data = fs.read(path, h["offset"], h["size"])
            main = self._packed(bytes(data))
            resp = {"ok": True, "has_data": True, "dlen": len(main)}
            hint = h.get("pf")
            if isinstance(hint, list) and len(hint) >= 2:
                try:
                    max_file, max_total = int(hint[0]), int(hint[1])
                except Exception:
                    return resp, main
                tail = self._readahead(path, max_file, max_total)
                if tail:
                    return resp, main + tail
            return resp, main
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

    def on_local_change(self, path):
        self.snap = None
        self.env.send(pack({"ntf": 1, "p": path}))

    def on_timer(self, key):
        pass
