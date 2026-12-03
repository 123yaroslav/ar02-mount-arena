"""Клиент альтернативного протокола: проверка версии вместо уведомлений.

Отличие от классической схемы (S01 держит кэш до уведомления сервера). Уведомлений
здесь нет вовсе, поэтому большая передача в обратную сторону не может задержать
инвалидацию. Сервер ведёт монотонную версию каталога: любое изменение состава,
размера или содержимого записи увеличивает её. Клиент хранит вместе с кэшем ту
версию, которую сервер подтвердил, и время подтверждения по своим часам (время
отправки запроса). Кэш годен, пока с момента подтверждения прошло не больше FRESH.
Если больше, клиент приносит версию серверу и получает «не изменилось» (кэш
остаётся) либо свежие данные тем же round trip.

Почему это корректно. Пусть версия V подтверждена в момент t_s (часы клиента),
кэш использован в t0, t0 - t_s <= FRESH. Запрос обработан сервером в r >= t_s,
и в r действовало состояние V, значит t0 - r <= FRESH < T, то есть r > t0 - T.
Если V сменилось в r_e > r, то r_e > t0 - T, и V действовало внутри окна
[t0 - T, t1]. Если не сменилось, V действует и в t1. Правка пользователя меняет
состояние в e, а версию в e + 0.05 (задержка inotify), поэтому нужен запас
FRESH <= T - 0.05 - eps: тогда из t0 < e + 0.05 + FRESH следует e > t0 - T.
Свои подтверждённые записи клиент инвалидирует сам, поэтому нижняя граница окна
не поднимается выше t0 - T. В обоих случаях ответ совпадает с версией пути из окна:
возраст кэша ограничен моментом последней проверки версии, а не доставкой
уведомления.

Второе отличие: сервер отдаёт листинги поддерева (`tree`) и каталог целиком вместе
с содержимым небольших текстовых файлов (`getf`) одним ответом. Это снимает по
round trip на каждый каталог и на каждый файл.
"""

import json
import struct
import zlib

FRESH = 0.85
BIG = 1 << 20
WIN_MIN = 262144
WIN_MAX = 4 << 20
TREE_MAXE = 20000
TREE_MAXB = 400000
GETF_MAX = 700000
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


def norm(path: str) -> str:
    return "/".join(p for p in path.split("/") if p not in ("", "."))


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def join(d: str, name: str) -> str:
    return d + "/" + name if d else name


def is_binary(name: str) -> bool:
    return name.endswith(BINARY)


def squeeze(data: bytes) -> tuple[bytes, int]:
    """Сжимает, если это окупается. Возвращает (payload, признак сжатия).

    Текст кода и логов сжимается в 3-8 раз, бинарники остаются сырыми: проба
    головы отсекает их за 2 КБ. Уровень 6 на мелких блоках (там процессора мало,
    а выигрыш в байтах заметен) и 3 на крупных: на 4 МБ разница в коэффициенте
    невелика, а процессор считается в total.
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


class Client:
    def __init__(self, env, config):
        self.env = env
        self.ro = config["read_only"]
        self.seq = 1
        self.waiting = {}
        self.lst = {}  # каталог -> {"names": [...], "idx": {имя: атрибут}}
        self.ver = {}  # каталог -> подтверждённая версия
        self.ts = {}  # каталог -> когда версия подтверждена (часы клиента)
        self.dat = {}  # файл -> {"buf", "start", "end", "fsz", "d"}
        self.rdc = {}  # каталог -> сколько чтений файлов из него уже было
        self.listed = {}  # каталог -> агент сам перечислял его
        self.done = {}  # каталог -> версия, содержимое которой уже отдано целиком
        self.tried = set()
        self.bad = set()
        self.batch_dirs = []  # каталоги, пришедшие пакетным обходом

    def on_start(self):
        pass

    def on_timer(self, key):
        pass

    # отправка и приём
    def send(self, header, handler, ctx, payload=b""):
        req = self.seq
        self.seq += 1
        header = dict(header)
        header["req"] = req
        self.waiting[req] = (handler, ctx, self.env.now())
        self.env.send(pack(header, payload))

    def on_message(self, data):
        h, payload = unpack(data)
        if h.pop("z", 0):
            payload = zlib.decompress(payload)
        req = h.pop("req", None)
        if req is None:
            return
        item = self.waiting.pop(req, None)
        if item is None:
            return
        handler, ctx, ts = item
        handler(h, payload, ctx, ts)

    # годность кэша
    def fresh(self, d, t0):
        return d in self.lst and t0 - self.ts.get(d, -1e18) <= FRESH

    def cond(self, d):
        if d not in self.ver:
            return {}
        return {"v": self.ver[d]}

    def take(self, d, names, attrs, v, ts):
        if self.ver.get(d) != v:
            self.drop_data(d)
        idx = {}
        for name, at in zip(names, attrs):
            idx[name] = at
        self.lst[d] = {"names": list(names), "idx": idx}
        self.ver[d] = v
        self.ts[d] = ts

    def drop_data(self, d):
        for p in [q for q, c in self.dat.items() if c["d"] == d]:
            self.dat.pop(p, None)

    def forget(self, d):
        self.drop_data(d)
        self.lst.pop(d, None)
        self.ver.pop(d, None)
        self.ts.pop(d, None)
        self.done.pop(d, None)

    @staticmethod
    def covers(c, off, size):
        if off < c["start"]:
            return False
        if c["end"] >= off + size:
            return True
        return c["end"] == c["fsz"]

    @staticmethod
    def safe(raw):
        return isinstance(raw, str) and ".." not in raw and not raw.startswith("/") and "\x00" not in raw

    # точка входа
    def on_op(self, op_id, op):
        kind = op.get("op")
        if kind == "flush":
            self.env.reply(op_id, {"ok": True})
            return
        if kind in ("create", "write", "truncate", "mkdir", "unlink", "rename"):
            self.mutate(op_id, op)
            return
        if kind not in ("stat", "listdir", "read") or not self.safe(op.get("path")):
            self.plain(op_id, op)
            return
        self.dispatch(op_id, op, 0)

    def dispatch(self, op_id, op, n):
        if n > 5:
            self.plain(op_id, op)
            return
        p = norm(op["path"])
        ctx = {"op_id": op_id, "op": op, "n": n}
        if op["op"] == "stat":
            self.do_stat(ctx, p)
        elif op["op"] == "listdir":
            self.do_listdir(ctx, p)
        else:
            self.do_read(ctx, p)

    # три операции чтения
    def do_stat(self, ctx, p):
        if p == "":
            self.plain(ctx["op_id"], ctx["op"])
            return
        t0 = self.env.now()
        d = parent_of(p)
        if self.fresh(d, t0):
            self.emit_attr(ctx, self.lst[d]["idx"].get(p.rsplit("/", 1)[-1]))
            return
        # Промах листинга: просим листинг вместе с содержимым этого файла.
        # В small_reads агент делает stat+read одного файла, и это две операции
        # по round trip. Один `rdx` отвечает на stat и наполняет буфер, поэтому
        # следующий read приходит из кэша. Сервер сам решает, отдавать ли
        # содержимое: только для обычного текстового файла до 1 МБ, иначе
        # приходит один листинг, как от `rd`.
        self.need_listing(ctx, d, False, p.rsplit("/", 1)[-1])

    def do_listdir(self, ctx, p):
        t0 = self.env.now()
        if self.fresh(p, t0):
            self.listed[p] = True
            self.env.reply(ctx["op_id"], {"ok": True, "entries": list(self.lst[p]["names"])})
            return
        self.need_listing(ctx, p, True)

    def do_read(self, ctx, p):
        op = ctx["op"]
        off = int(op["offset"])
        size = int(op["size"])
        if p == "":
            self.plain(ctx["op_id"], op)
            return
        t0 = self.env.now()
        d = parent_of(p)
        c = self.dat.get(p)
        if c is not None and self.covers(c, off, size) and self.fresh(d, t0):
            self.env.reply(ctx["op_id"], {"ok": True, "data": c["buf"][off - c["start"] : off - c["start"] + size]})
            return
        if not self.fresh(d, t0):
            if d in self.lst and self.batch_ok(d):
                self.send({"op": "getf", "path": d, "maxb": GETF_MAX}, self.on_getf, dict(ctx, d=d))
            else:
                self.need_listing(ctx, d, False)
            return
        at = self.lst[d]["idx"].get(p.rsplit("/", 1)[-1])
        if at is None:
            self.env.reply(ctx["op_id"], {"ok": False, "error": "ENOENT"})
            return
        if at[0] == "e":
            self.env.reply(ctx["op_id"], {"ok": False, "error": at[1]})
            return
        if at[0] == "d":
            self.env.reply(ctx["op_id"], {"ok": False, "error": "EISDIR"})
            return
        if c is not None and self.covers(c, off, size):
            # байты есть, но версия не подтверждена: спрашиваем версию, а не данные
            self.send({"op": "val", "dirs": [d]}, self.on_val, dict(ctx, d=d))
            return
        self.rdc[d] = self.rdc.get(d, 0) + 1
        if self.batch_ok(d):
            self.send({"op": "getf", "path": d, "maxb": GETF_MAX}, self.on_getf, dict(ctx, d=d))
            return
        start, end = self.window(p, at[1], off, size)
        self.send({"op": "whole", "path": p, "offset": start, "max": max(1, end - start)}, self.on_whole, dict(ctx, p=p, d=d, start=start))

    def emit_attr(self, ctx, at):
        if at is None:
            self.env.reply(ctx["op_id"], {"ok": False, "error": "ENOENT"})
        elif at[0] == "e":
            self.env.reply(ctx["op_id"], {"ok": False, "error": at[1]})
        elif at[0] == "d":
            self.env.reply(ctx["op_id"], {"ok": True, "type": "dir", "size": 0})
        else:
            self.env.reply(ctx["op_id"], {"ok": True, "type": "file", "size": at[1]})

    def window(self, p, fsz, off, size):
        """Сколько байт просить одним окном с этого смещения.

        Файл не крупнее потолка окна забираем целиком: сервер и так обрежет ответ
        по настоящему размеру, поэтому просить больше бесплатно. Для файлов
        крупнее потолка так нельзя: чтение головы или хвоста по 64 КБ потянуло бы
        за собой 4 МБ, поэтому там окно начинается с шага агента и удваивается на
        последовательном продолжении.

        Размер из атрибута служит только подсказкой для размера запроса. Ответ
        сервера никогда не обрезается по нему: сколько байт пришло, столько и
        запоминается, а `covers` сверяет с полным размером из ответа. Поэтому
        устаревший (меньший) атрибут стоит лишнего round trip, но не нарушения.
        """
        want = max(WIN_MIN, size)
        if fsz <= WIN_MAX:
            want = max(want, fsz - off)
        prev = self.dat.get(p)
        if prev is not None and off == prev["end"] and prev["end"] > prev["start"]:
            want = max(want, (prev["end"] - prev["start"]) * 2)
        return off, off + min(want, WIN_MAX)

    def batch_ok(self, d):
        """Пакетная выдача каталога уместна только если агент сам его перечислил.

        В small_reads агент читает 3-15 файлов из каталога, не делая listdir: там
        выдача всего каталога была бы перебором в разы. В grep и session listdir
        есть, и агент всё равно прочтёт все файлы, поэтому там пакет выгоден.
        """
        e = self.lst.get(d)
        if e is None or self.done.get(d) == self.ver.get(d):
            return False
        if not self.listed.get(d):
            return False
        n = 0
        for name, at in e["idx"].items():
            if at[0] == "f" and at[1] <= BIG and not is_binary(name):
                n += 1
                if n >= 2:
                    return True
        return False

    # прочее
    def plain(self, op_id, op):
        h = {k: v for k, v in op.items() if k != "data"}
        self.send(h, self.on_plain, {"op_id": op_id, "kind": op["op"]})

    def mutate(self, op_id, op):
        h = {k: v for k, v in op.items() if k != "data"}
        d = parent_of(norm(op["path"])) if self.safe(op.get("path")) else None
        if d is not None and d in self.ver:
            h["v"] = {d: self.ver[d]}
        if op["op"] == "rename" and self.safe(op.get("dst")):
            d2 = parent_of(norm(op["dst"]))
            if d2 != d and d2 in self.ver:
                h["v"] = dict(h.get("v") or {})
                h["v"][d2] = self.ver[d2]
        self.send(h, self.on_mut, {"op_id": op_id, "op": op}, op.get("data", b""))

    def need_listing(self, ctx, d, subtree, want=None):
        if d in self.bad:
            self.plain(ctx["op_id"], ctx["op"])
            return
        if subtree and d not in self.lst and d not in self.tried:
            self.tried.add(d)
            self.send({"op": "tree", "path": d, "maxe": TREE_MAXE, "maxb": TREE_MAXB}, self.on_tree, dict(ctx, d=d))
            return
        # Каталог уже известен, но версия протухла. Если он пришёл из пакетного
        # обхода, вместе с ним протухли и соседи: проверяем их одним запросом,
        # иначе долгий walk платит по round trip на каждый каталог.
        stale = [q for q in self.batch_dirs if q in self.lst and not self.fresh(q, self.env.now())]
        if subtree and len(stale) >= 3:
            self.send({"op": "val", "dirs": stale}, self.on_valmany, dict(ctx, d=d, dirs=stale))
            return
        if want is not None:
            # Промах stat: листинг и содержимое запрошенного файла одним ответом.
            self.send({"op": "rdx", "path": d, "name": want, "maxb": GETF_MAX},
                      self.on_rdx, dict(ctx, d=d, p=join(d, want)))
            return
        self.send({"op": "rd", "path": d, **self.cond(d)}, self.on_rd, dict(ctx, d=d))

    # ответы сервера
    def on_plain(self, h, payload, ctx, ts):
        out = {k: v for k, v in h.items() if k != "has_data"}
        if ctx["kind"] == "read" and out.get("ok"):
            out["data"] = payload
        self.env.reply(ctx["op_id"], out)

    def on_mut(self, h, payload, ctx, ts):
        op = ctx["op"]
        if h.get("ok"):
            for d, v, was_ok in h.get("v") or []:
                if was_ok and d in self.lst:
                    # клиент угадал версию: листинг тот же по составу, версию
                    # и время подтверждения просто обновляем
                    self.ver[d] = v
                    self.ts[d] = ts
            for raw in (op.get("path"), op.get("dst")):
                if not self.safe(raw):
                    continue
                d = parent_of(norm(raw))
                if d not in self.lst:
                    continue
                if self.was_ok(h, d):
                    self.drop_data(d)
                    self.local_edit(d, norm(raw), op)
                else:
                    self.forget(d)
            for d, names, attrs, v in h.get("post") or []:
                self.take(d, names, attrs, v, ts)
        self.env.reply(ctx["op_id"], {k: v for k, v in h.items() if k not in ("has_data", "post", "v")})

    @staticmethod
    def was_ok(h, d):
        for item in h.get("v") or []:
            if item[0] == d:
                return bool(item[2])
        return False

    def local_edit(self, d, p, op):
        """Своя запись при угаданной версии: состав и размеры знаем без сервера."""
        e = self.lst.get(d)
        if e is None:
            return
        name = p.rsplit("/", 1)[-1]
        kind = op["op"]
        if kind == "rename":
            src = norm(op["path"]).rsplit("/", 1)[-1]
            e["idx"][name] = e["idx"].pop(src, ["f", 0])
            e["names"] = sorted(n for n in e["names"] if n != src) + [name]
            e["names"] = sorted(set(e["names"]))
            return
        if kind == "unlink":
            e["idx"].pop(name, None)
            e["names"] = [n for n in e["names"] if n != name]
            return
        if name not in e["idx"]:
            e["idx"][name] = ["f", 0]
            e["names"] = sorted(e["names"] + [name])
        at = e["idx"][name]
        if kind == "mkdir":
            e["idx"][name] = ["d"]
        elif kind == "create":
            e["idx"][name] = ["f", 0]
        elif kind == "truncate":
            e["idx"][name] = ["f", int(op["size"])]
        elif kind == "write":
            e["idx"][name] = ["f", max(at[1] if at[0] == "f" else 0, int(op["offset"]) + len(op.get("data", b"")))]

    def on_tree(self, h, payload, ctx, ts):
        d0 = ctx["d"]
        if not h.get("ok"):
            self.bad.add(d0)
            self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)
            return
        seen = False
        for item in h["dirs"]:
            d, names, attrs, v, err = item
            if names is None:
                self.bad.add(d)
                continue
            self.take(d, names, attrs, v, ts)
            if d not in self.batch_dirs:
                self.batch_dirs.append(d)
            if d == d0:
                seen = True
        if not seen:
            self.bad.add(d0)
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)

    def on_rd(self, h, payload, ctx, ts):
        d = ctx["d"]
        if not h.get("ok"):
            self.bad.add(d)
            self.forget(d)
            self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)
            return
        if h.get("same"):
            self.ts[d] = ts
        else:
            self.take(d, h["names"], h["attrs"], h["v"], ts)
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)

    def on_rdx(self, h, payload, ctx, ts):
        """Ответ на `rdx`: листинг каталога плюс, возможно, содержимое файла.

        Разжимание payload уже сделано в `on_message`. `files` содержит одну
        запись `[имя, размер, смещение, длина]`, если сервер счёл файл подходящим;
        иначе его нет и ответ ведёт себя как обычный `rd`.
        """
        d = ctx["d"]
        p = ctx["p"]
        if not h.get("ok"):
            self.bad.add(d)
            self.forget(d)
            self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)
            return
        if h.get("same"):
            self.ts[d] = ts
        else:
            self.take(d, h["names"], h["attrs"], h["v"], ts)
        for name, fsz, o, ln in h.get("files") or []:
            if o + ln > len(payload):
                continue
            self.dat[join(d, name)] = {
                "buf": payload[o:o + ln], "start": 0, "end": ln, "fsz": fsz, "d": d,
            }
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)

    def on_valmany(self, h, payload, ctx, ts):
        dirs = ctx["dirs"]
        if h.get("ok") and h.get("v") is not None:
            vals = h["v"]
            for i, d in enumerate(dirs):
                if i < len(vals) and vals[i] == self.ver.get(d):
                    self.ts[d] = ts
                else:
                    self.forget(d)
        else:
            for d in dirs:
                self.forget(d)
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)

    def on_val(self, h, payload, ctx, ts):
        d = ctx["d"]
        if not h.get("ok") or h.get("v") != [self.ver.get(d)]:
            self.forget(d)
        else:
            self.ts[d] = ts
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)

    def on_whole(self, h, payload, ctx, ts):
        p = ctx["p"]
        d = ctx["d"]
        if not h.get("ok"):
            self.env.reply(ctx["op_id"], {"ok": False, "error": h.get("error", "EIO")})
            return
        v = h.get("v")
        if v is not None:
            if self.ver.get(d) != v:
                self.drop_data(d)
            self.ver[d] = v
            self.ts[d] = ts
        start = int(h.get("off", ctx["start"]))
        self.dat[p] = {"buf": payload, "start": start, "end": start + len(payload), "fsz": int(h.get("size", start + len(payload))), "d": d}
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)

    def on_getf(self, h, payload, ctx, ts):
        d = ctx["d"]
        if not h.get("ok"):
            self.env.reply(ctx["op_id"], {"ok": False, "error": h.get("error", "EIO")})
            return
        if h.get("same"):
            self.ts[d] = ts
            self.done[d] = self.ver.get(d)
            self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)
            return
        self.take(d, h["names"], h["attrs"], h["v"], ts)
        for name, fsz, o, ln in h["files"]:
            self.dat[join(d, name)] = {"buf": payload[o : o + ln], "start": 0, "end": ln, "fsz": fsz, "d": d}
        self.done[d] = h["v"]
        self.dispatch(ctx["op_id"], ctx["op"], ctx["n"] + 1)
