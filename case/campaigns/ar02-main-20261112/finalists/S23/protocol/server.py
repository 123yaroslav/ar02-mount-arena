"""Сервер протокола монтирования. Снимок метаданных дерева и пакетные чтения.

Механизм. На запрос hello сервер обходит папку и возвращает список путей с типом и
размером. Это обычный обход через фасад fs, никакого доступа к симулятору нет.

На запрос batch сервер выполняет список чтений и склеивает результаты в один ответ:
в заголовке лежит по элементу на каждое чтение, в полезной нагрузке идут куски
подряд. Элемент это [длина] при успехе и [0, код] при ошибке ФС. Ошибка одного
элемента не рушит пакет: остальные выполняются, а клиент получает код только для
своего первого элемента. Это важно, потому что предвыборка соседних файлов может
наткнуться на каталог, ссылку или исчезнувший путь, и это не повод срывать
основное чтение.

Остальные операции выполняются как в baseline.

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

FLAG_Z = 1 << 31  # старший бит длины заголовка: полезная нагрузка сжата
LEVEL = 6  # 94 МБ/с на тексте и 5.2x против 3.6x у level 1
SNAP_LEVEL = 1  # снимок жмется один раз за сессию, тут важнее процессор
MIN_SIZE = 512  # мельче заголовок сжатия дороже выигрыша
SAMPLE = 2048  # проба сжимаемости
MIN_SAVE = 12  # процентов экономии, иначе ответ идет сырым


def pack(header: dict, payload: bytes = b"", compressed: bool = False) -> bytes:
    h = json.dumps(header, separators=(",", ":")).encode()
    n = len(h) | (FLAG_Z if compressed else 0)
    return struct.pack(">I", n) + h + payload


def unpack(data: bytes) -> tuple[dict, bytes]:
    n = struct.unpack(">I", data[:4])[0]
    compressed = n & FLAG_Z
    n &= 0x7FFFFFFF
    header = json.loads(data[4 : 4 + n])
    payload = data[4 + n :]
    if compressed:
        payload = zlib.decompress(payload)
    return header, payload


def shrink(data: bytes, hint: dict, key, level: int = LEVEL):
    """Сжатая форма data или None, если сжатие не окупается. hint кэширует вердикт."""
    if len(data) < MIN_SIZE:
        return None
    verdict = hint.get(key)
    if verdict is False:
        return None
    if verdict is None:
        sample = data[:SAMPLE]
        if len(zlib.compress(sample, 1)) * 100 > len(sample) * 85:
            hint[key] = False
            return None
    packed = zlib.compress(data, level)
    if len(packed) * 100 > len(data) * (100 - MIN_SAVE):
        hint[key] = False
        return None
    hint[key] = True
    return packed


class Server:
    def __init__(self, env, fs, config):
        self.env = env
        self.fs = fs
        self.config = config
        self.hint = {}  # вердикты сжимаемости по ключам

    def on_start(self):
        pass

    def _snapshot(self):
        out = []
        stack = [""]
        while stack:
            directory = stack.pop()
            try:
                names = self.fs.listdir(directory)
            except Exception:  # noqa: BLE001
                continue
            for name in names:
                path = f"{directory}/{name}" if directory else name
                try:
                    st = self.fs.stat(path)
                except Exception:  # noqa: BLE001
                    out.append([path, "l", 0])
                    continue
                if st["type"] == "dir":
                    out.append([path, "d", 0])
                    stack.append(path)
                else:
                    out.append([path, "f", st["size"]])
        return out

    def _batch(self, h: dict):
        specs = []
        chunks = []
        for item in h.get("items") or []:
            try:
                path, offset, size = item[0], int(item[1]), int(item[2])
                data = self.fs.read(path, offset, size)
                total = self.fs.stat(path)["size"]
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                if code is None:
                    raise
                specs.append([0, code])
                continue
            # [сколько байт, код ошибки или None, размер файла на момент чтения]
            specs.append([len(data), None, total])
            chunks.append(data)
        return {"ok": True, "items": specs}, b"".join(chunks)

    def on_message(self, data):
        h, payload = unpack(data)
        op = h.get("op")
        if op == "hello":
            body = json.dumps(self._snapshot(), separators=(",", ":")).encode()
            self.env.send(pack({"req": h["req"], "ok": True},
                               zlib.compress(body, SNAP_LEVEL), True))
            return
        if op == "batch":
            try:
                resp, out = self._batch(h)
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                if code is None:
                    raise
                resp, out = {"ok": False, "error": code}, b""
            resp["req"] = h["req"]
            # Уровень сжатия выбирает клиент: он единственный, кто измеряет цену
            # байта в этой сессии. z=0 значит «не сжимать», это выгодно, когда
            # полоса дешевле процессора (широкая сеть без потерь).
            level = int(h.get("z", 0) or 0)
            # Ключ кэша уникален для запроса: вердикт сжимаемости относится к
            # конкретному содержимому. Общий ключ по (уровень, длина) делил бы
            # вердикт между разными пакетами, и один бинарный пакет выключал бы
            # сжатие всем последующим того же размера.
            packed = shrink(out, self.hint, (level, h["req"]), level) if level else None
            if packed is not None:
                self.env.send(pack(resp, packed, True))
            else:
                self.env.send(pack(resp, out))
            return
        out = b""
        try:
            resp, out = self.execute(h, payload)
        except Exception as e:
            code = getattr(e, "code", None)
            if code is None:
                raise
            resp = {"ok": False, "error": code}
        resp["req"] = h["req"]
        self.env.send(pack(resp, out))

    def execute(self, h: dict, payload: bytes) -> tuple[dict, bytes]:
        fs, op, path = self.fs, h["op"], h.get("path")
        if op == "stat":
            st = fs.stat(path)
            return {"ok": True, "type": st["type"], "size": st["size"]}, b""
        if op == "listdir":
            return {"ok": True, "entries": fs.listdir(path)}, b""
        if op == "read":
            return {"ok": True, "has_data": True}, fs.read(path, h["offset"], h["size"])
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
        self.env.send(pack({"req": 0, "ok": True, "op": "inval", "path": path}))

    def on_timer(self, key):
        pass
