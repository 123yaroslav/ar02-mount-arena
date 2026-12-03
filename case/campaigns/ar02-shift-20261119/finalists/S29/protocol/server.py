"""Сервер альтернативного протокола: версии каталогов вместо уведомлений.

Механизм не рассылает клиенту уведомлений об изменениях. Вместо этого сервер ведёт
монотонную версию каталога: любое изменение внутри каталога (состав, размер или
содержимое записи, правка пользователя) увеличивает её. Клиент приносит известную
ему версию и получает либо «не изменилось» (ответ в десятки байт), либо свежие
данные. Пока версия та же, клиентский кэш описывает ровно то состояние, что лежит
в папке.

Второе отличие от классической схемы: сервер умеет отдать листинги поддерева
(`tree`) и каталог целиком вместе с содержимым небольших текстовых файлов (`getf`)
одним ответом. Это убирает по round trip на каждый каталог и на каждый файл.

Третье: ответ на мутацию несёт новую версию затронутых каталогов, если клиент
прислал свою текущую. Тогда клиент правит листинг локально и не платит round trip
за подтверждение. Если версия клиента не совпала, сервер присылает листинг целиком.
"""

import json
import struct
import zlib

TREE_MAX_ENTRIES = 20000
TREE_MAX_BYTES = 400000
BATCH_MAX_BYTES = 700000
POST_MAX_ENTRIES = 500
SMALL_FILE = 1 << 20
COMPRESS_MIN = 512  # ниже этого сжимать нечего
PROBE = 2048  # сколько байт пробовать на сжимаемость
LEVEL_SMALL = 6  # мелкие блоки: процессора мало, выигрыш в байтах заметен
SMALL_MAX = 64 * 1024
LEVEL_BIG = 3  # крупные блоки: уровень 3 дает почти тот же коэффициент дешевле
BINARY = (
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".woff2", ".ttf", ".jar", ".zip",
    ".gz", ".pdf", ".bin", ".so", ".class", ".pyc", ".wasm",
)


def pack(header: dict, payload: bytes = b"") -> bytes:
    h = json.dumps(header, separators=(",", ":")).encode()
    return struct.pack(">I", len(h)) + h + payload


def unpack(data: bytes) -> tuple[dict, bytes]:
    n = struct.unpack(">I", data[:4])[0]
    return json.loads(data[4 : 4 + n]), data[4 + n :]


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def join(d: str, name: str) -> str:
    return d + "/" + name if d else name


def squeeze(data: bytes) -> tuple[bytes, int]:
    """Сжимает полезную нагрузку, если это окупается.

    Пробное сжатие головы отсекает бинарники за 2 КБ. Уровень 6 на мелких блоках
    и 3 на крупных: на 4 МБ разница в коэффициенте невелика, а процессор считается
    в total. Отказ, если выигрыш меньше 1/16.
    """
    n = len(data)
    if n < COMPRESS_MIN:
        return data, 0
    if n > 8192 and len(zlib.compress(data[:PROBE], 1)) > PROBE * 9 // 10:
        return data, 0
    out = zlib.compress(data, LEVEL_SMALL if n <= SMALL_MAX else LEVEL_BIG)
    if len(out) >= n - (n >> 4):
        return data, 0
    return out, 1


class Server:
    def __init__(self, env, fs, config):
        self.env = env
        self.fs = fs
        self.tick = 0
        self.ver = {}

    def on_start(self):
        pass

    def bump(self, d):
        self.tick += 1
        self.ver[d] = self.tick

    def ver_of(self, d):
        return self.ver.get(d, 0)

    def attr(self, path):
        try:
            st = self.fs.stat(path)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            if code is None:
                raise
            return ["e", code]
        if st["type"] == "dir":
            return ["d"]
        return ["f", st["size"]]

    def on_message(self, data):
        h, payload = unpack(data)
        if h.pop("z", 0):
            payload = zlib.decompress(payload)
        out = b""
        try:
            resp, out = self.execute(h, payload)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            if code is None:
                raise
            resp = {"ok": False, "error": code}
        if out:
            out, flag = squeeze(out)
            if flag:
                resp["z"] = 1
        resp["req"] = h["req"]
        self.env.send(pack(resp, out))

    def execute(self, h, payload):
        fs = self.fs
        op = h["op"]
        if op == "rd":
            return self.do_rd(h), b""
        if op == "rdx":
            return self.do_rdx(h)
        if op == "tree":
            return self.do_tree(h), b""
        if op == "getf":
            return self.do_getf(h)
        if op == "val":
            return {"ok": True, "v": [self.ver_of(d) for d in h["dirs"]]}, b""
        if op == "sync":
            # Барьер: сообщения обрабатываются в порядке прихода, поэтому ответ на
            # sync означает «всё отправленное до него применено».
            return {"ok": True}, b""
        if op == "whole":
            path = h["path"]
            st = fs.stat(path)
            if st["type"] != "file":
                fs.read(path, 0, 0)
            off = int(h["offset"])
            end = min(st["size"], off + int(h["max"]))
            data = fs.read(path, off, end - off) if end > off else b""
            return {"ok": True, "size": st["size"], "off": off, "v": self.ver_of(parent_of(path))}, data
        if op == "stat":
            st = fs.stat(h["path"])
            return {"ok": True, "type": st["type"], "size": st["size"]}, b""
        if op == "listdir":
            return {"ok": True, "entries": fs.listdir(h["path"])}, b""
        if op == "read":
            return {"ok": True}, fs.read(h["path"], int(h["offset"]), int(h["size"]))
        if op == "flush":
            return {"ok": True}, b""
        return self.do_mutate(h, payload)

    def do_mutate(self, h, payload):
        fs = self.fs
        op = h["op"]
        path = h.get("path")
        dirs = [parent_of(path)] if isinstance(path, str) else []
        if op == "rename":
            d2 = parent_of(h["dst"])
            if d2 not in dirs:
                dirs.append(d2)
        known = h.get("v") or {}
        agree = []
        for d in dirs:
            agree.append(d in known and known[d] == self.ver_of(d))
        if op == "create":
            fs.create(path)
        elif op == "write":
            fs.write(path, int(h["offset"]), payload)
        elif op == "truncate":
            fs.truncate(path, int(h["size"]))
        elif op == "mkdir":
            fs.mkdir(path)
        elif op == "unlink":
            fs.unlink(path)
        elif op == "rename":
            fs.rename(path, h["dst"])
        else:
            raise ValueError(op)
        out = []
        for i, d in enumerate(dirs):
            before = self.ver_of(d)
            self.bump(d)
            # Четвёртым элементом идёт версия, действовавшая до применения: по ней
            # клиент проверяет, что серверное состояние совпадало с его локальным.
            out.append([d, self.ver_of(d), agree[i], before])
        resp = {"ok": True, "v": out}
        # Листинг шлём только тем каталогам, где кэш клиента был, но устарел.
        # Если клиент версии не присылал, кэша у него нет либо он сам знает
        # состояние, и листинг ему не нужен.
        stale = [d for i, d in enumerate(dirs) if d in known and not agree[i]]
        if stale:
            resp["post"] = self.post(stale)
        return resp, b""

    def post(self, dirs):
        """Листинг каталогов, версию которых клиент не угадал."""
        out = []
        for d in dirs:
            try:
                names = self.fs.listdir(d)
            except Exception:  # noqa: BLE001
                continue
            if len(names) > POST_MAX_ENTRIES:
                continue
            out.append([d, names, [self.attr(join(d, n)) for n in names], self.ver_of(d)])
        return out

    def do_rd(self, h):
        d = h["path"]
        v = self.ver_of(d)
        if "v" in h and h["v"] == v:
            return {"ok": True, "same": True, "v": v}
        names = self.fs.listdir(d)
        return {"ok": True, "names": names, "attrs": [self.attr(join(d, n)) for n in names], "v": v}

    def do_rdx(self, h):
        """Листинг каталога и содержимое одного файла одним ответом.

        В `small_reads` агент делает `stat`+`read` одного файла, и это два round
        trip на файл. Ответ `rdx` закрывает оба: атрибуты всех записей приходят
        с листингом, а содержимое запрошенного файла — сразу в payload.

        Содержимое отдаётся только для обычного текстового файла не крупнее
        `SMALL_FILE`; для каталога, отсутствующего имени, бинарника или файла
        крупнее лимита приходит один листинг, и клиент ведёт себя как после `rd`.
        Это не перебор: агент и так собирался прочитать именно этот файл.
        """
        d = h["path"]
        name = h.get("name")
        v = self.ver_of(d)
        names = self.fs.listdir(d)
        attrs = [self.attr(join(d, n)) for n in names]
        resp = {"ok": True, "names": names, "attrs": attrs, "v": v}
        if name is None or name not in names:
            return resp, b""
        p = join(d, name)
        a = attrs[names.index(name)]
        if a[0] != "f" or a[1] > SMALL_FILE or name.endswith(BINARY):
            return resp, b""
        maxb = int(h.get("maxb", BATCH_MAX_BYTES))
        if a[1] > maxb:
            return resp, b""
        data = self.fs.read(p, 0, a[1])
        resp["files"] = [[name, a[1], 0, len(data)]]
        return resp, data

    def do_tree(self, h):
        """Листинги поддерева одним ответом: обход в ширину с ограничением объёма."""
        fs = self.fs
        root = h["path"]
        maxe = int(h.get("maxe", TREE_MAX_ENTRIES))
        maxb = int(h.get("maxb", TREE_MAX_BYTES))
        out = []
        queue = [root]
        qi = 0
        total = 0
        used = 0
        while qi < len(queue) and total < maxe and used < maxb:
            d = queue[qi]
            qi += 1
            try:
                names = fs.listdir(d)
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                if code is None:
                    raise
                out.append([d, None, None, 0, code])
                continue
            attrs = []
            for n in names:
                a = self.attr(join(d, n))
                attrs.append(a)
                total += 1
                used += 34 + 2 * len(n)
                if a[0] == "d":
                    queue.append(join(d, n))
            out.append([d, names, attrs, self.ver_of(d), None])
        return {"ok": True, "dirs": out}

    def do_getf(self, h):
        """Каталог целиком: атрибуты всех записей и содержимое небольших текстовых файлов."""
        fs = self.fs
        d = h["path"]
        v = self.ver_of(d)
        if "v" in h and h["v"] == v:
            return {"ok": True, "same": True, "v": v}, b""
        maxb = int(h.get("maxb", BATCH_MAX_BYTES))
        names = fs.listdir(d)
        attrs = []
        files = []
        blob = bytearray()
        for n in names:
            p = join(d, n)
            a = self.attr(p)
            attrs.append(a)
            if a[0] != "f" or a[1] > SMALL_FILE or n.endswith(BINARY):
                continue
            if len(blob) + a[1] > maxb:
                continue
            data = fs.read(p, 0, a[1])
            files.append([n, a[1], len(blob), len(data)])
            blob += data
        return {"ok": True, "names": names, "attrs": attrs, "files": files, "v": v}, bytes(blob)

    def on_local_change(self, path):
        # Правка пользователя меняет версию каталога. Клиенту уведомление не уходит:
        # он узнает об изменении, когда сам принесёт версию в очередном запросе.
        self.bump(parent_of(path))

    def on_timer(self, key):
        pass
