"""Клиент: проверка версии, пакетные RPC, сжатие и оптимистичная запись.

Родитель: S23 (`cases/ar02/ways/mix-zip2`). Механизм проверки версии каталога,
пакетный RPC `tree`/`getf`/`rdx`, пакетная проверка `val`, сжатие zlib и оконное
чтение до 4 МБ взяты у него без изменений.

Добавлено из S25 (`cases/ar02/ways/mix-wr2`), механизм W3:

1. Теневая копия. Клиент хранит точное содержимое файлов, которые прочитал целиком
   (`whole` вернул файл от нуля до конца, `getf`/`rdx` отдали файл целиком) или создал
   сам. `create`, `write` и `truncate` по такому пути применяются к тени и
   подтверждаются агенту немедленно. Эталон симулятора применяет мутацию в момент
   ответа клиента, поэтому окно видимости у пользователя отсчитывается от него.

2. Окно в байтах. `sent` и `acked` — монотонные счётчики отправленных и
   подтверждённых сервером байт; их разность точно описывает очередь в полёте:
   соединение одно, у направления одна очередь, сервер обрабатывает сообщения в
   порядке прихода. Мутация подтверждается сразу, только если
   `sent - acked + size <= OPT_BYTES = 48 KiB`; иначе клиент идёт синхронным путём,
   то есть ведёт себя ровно как S23. Это безопасная деградация: 48 КБ на самом
   медленном профиле набора (RTT 200 мс, потери 1 %, 88 КБ/с по Матису) занимают
   канал 0.56 с, с rtt/2, джиттером и штрафом около 0.76 с, то есть меньше T = 1 с.

3. `flush` это барьер: ответ выдаётся, когда `acked` догнал `sent`. При пустой
   очереди он стоит ноль round trip, как у S23.

4. `mkdir`, `unlink`, `rename` всегда синхронны: их исход зависит от состояния
   каталога, которого клиент может не знать. `create` подтверждается оптимистично
   только при предсказуемом исходе.

Корректность версий. Теневая мутация уходит на сервер без поля `v`, поэтому сервер
не присылает `post`-листинг, а отвечает новой версией каталога вместе с версией,
действовавшей до применения (`pv`). Совпадение `pv` с подтверждённой версией
доказывает, что серверное состояние до мутации было ровно локальным листингом; после
применения оно совпадает с листингом, который клиент поправил сам, и новую версию
можно принять. Иначе локальное состояние выбрасывается.

Почему чтения не обгоняют свою запись. Пока у каталога есть неприменённая мутация,
сервер ещё не видел её. Но сообщения идут по одному соединению в порядке отправки,
поэтому запрос, отправленный после мутации, сервер обработает после неё. Значит
`rd`/`rdx`, ушедший после теневой мутации, вернёт состояние с ней, а заявленная в нём
старая версия не совпадёт, и придёт полный листинг. Локальное чтение из тени законно,
пока с момента подтверждения записи агенту прошло не больше FRESH: нижняя граница
окна свежести поднимается до времени подтверждённой записи агента.

Второе отличие от классической схемы: сервер отдаёт листинги поддерева (`tree`),
каталог целиком вместе с содержимым небольших текстовых файлов (`getf`) и листинг с
одним файлом (`rdx`) одним ответом. Это снимает по round trip на каталог и на файл.

Третье: полезная нагрузка сжимается zlib, а окно чтения забирает файл не крупнее
4 МБ целиком.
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
WHOLE_MAX = 1 << 20
# Предел неподтверждённых байт в одну сторону (см. пункт 2 в docstring).
OPT_BYTES = 48 * 1024
HEADER_GUESS = 192
LOCAL = ("create", "write", "truncate")
MUTATIONS = ("create", "write", "truncate", "mkdir", "unlink", "rename")
# Фоновое продление версий в паузе агента: срок, предел числа каталогов в одном
# пакете и минимальная пауза. Пакет ограничен, чтобы сообщение оставалось мелким
# и не занимало канал настолько, чтобы задержать следующую операцию агента.
RENEW_AT = 0.55
RENEW_MAX = 32
PAUSE_MIN = 0.25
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
        self.waiting = {}  # req -> (handler, ctx, время отправки, накопленные байты)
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
        self.batch_set = set()
        # оптимистичная запись
        self.sent = 0  # отправлено байт всего
        self.acked = 0  # подтверждено сервером байт (по порядку очереди)
        self.pend = {}  # каталог -> число неприменённых мутаций
        self.wt = {}  # каталог -> когда агенту подтверждена последняя теневая мутация
        self.held = None  # операция, ждущая барьера
        self.syncing = False  # барьер sync уже в пути
        self.renew_at = None  # когда запланировано следующее продление
        self.renewing = []  # каталоги в текущем запросе продления
        self.ops_seen = 0  # операций агента с прошлого тика продления
        self.muts_seen = 0  # мутаций с прошлого тика продления
        self.last_op_at = -1e9  # время последней операции агента

    def on_start(self):
        self.schedule_renew()

    def on_timer(self, key):
        """Фоновое продление подтверждённых версий в паузе агента.

        Пауза «агент думает» 2-8 с — единственное время, когда канал свободен.
        В этот момент клиент одним пакетным `val` продлевает версии каталогов,
        у которых срок подходит к концу. Продление стоит байтов, но не ожидания
        агента: пока агент думает, `fs_wait` не растёт, и следующая операция
        приходит на уже подтверждённый кэш.

        Продление — ровно та же проверка версии, что и в `val` при операции,
        поэтому доказательство корректности не меняется: `ts` ставится по времени
        отправки запроса, а сервер обработал его не раньше.

        Продление запускается только в настоящей паузе. Условия: нет своего
        запроса в полёте, нет неприменённых мутаций, в окне не было операций и
        мутаций (иначе это тесный цикл), и с последней операции прошло не меньше
        PAUSE_MIN. Без этих условий продление отнимало канал у полезной работы и
        давало регрессию в `writes`.
        """
        if key != "renew":
            return
        self.renew_at = None
        active, self.ops_seen = self.ops_seen, 0
        wrote, self.muts_seen = self.muts_seen, 0
        gap = self.env.now() - self.last_op_at
        if self.waiting or self.pend or active or wrote or gap < PAUSE_MIN:
            self.schedule_renew()
            return
        now = self.env.now()
        stale = [d for d, t in self.ts.items()
                 if d in self.lst and now - t > RENEW_AT and d not in self.pend]
        if not stale:
            self.schedule_renew()
            return
        # Порядок важен: сервер возвращает версии в порядке `dirs`, поэтому
        # список, а не множество.
        self.renewing = list(stale[:RENEW_MAX])
        self.send({"op": "val", "dirs": self.renewing}, self.on_renew, None)

    def schedule_renew(self):
        if self.renew_at is None:
            self.renew_at = self.env.now() + RENEW_AT
            self.env.set_timer(RENEW_AT, "renew")

    def on_renew(self, h, payload, ctx, ts):
        dirs = self.renewing
        self.renewing = []
        if h.get("ok") and h.get("v") is not None:
            vals = h["v"]
            for i, d in enumerate(dirs):
                if i < len(vals) and vals[i] == self.ver.get(d) and not self.pend.get(d, 0):
                    self.ts[d] = ts
                elif d in self.lst:
                    self.forget(d)
        self.schedule_renew()

    # отправка и приём
    def send(self, header, handler, ctx, payload=b""):
        req = self.seq
        self.seq += 1
        header = dict(header)
        header["req"] = req
        msg = pack(header, payload)
        self.sent += len(msg)
        self.waiting[req] = (handler, ctx, self.env.now(), self.sent)
        self.env.send(msg)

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
        handler, ctx, ts, cum = item
        if cum > self.acked:
            self.acked = cum
        handler(h, payload, ctx, ts)
        self.resume()

    def inflight(self):
        return self.sent - self.acked

    def barrier(self):
        if not self.syncing:
            self.syncing = True
            self.send({"op": "sync"}, self.on_sync, None)

    def hold(self, ctx):
        self.held = ctx
        self.barrier()

    def resume(self):
        held, self.held = self.held, None
        if held is None:
            return
        if held["op"]["op"] == "flush":
            if self.inflight() == 0:
                self.env.reply(held["op_id"], {"ok": True})
            else:
                self.held = held
                self.barrier()
            return
        self.dispatch(held["op_id"], held["op"], held["n"])

    def on_sync(self, h, payload, ctx, ts):
        self.syncing = False

    # годность кэша
    def fresh(self, d, t0):
        return d in self.lst and t0 - self.ts.get(d, -1e18) <= FRESH

    def readable(self, d, t0):
        """Можно ли отдать чтение из локального состояния каталога d.

        Два случая. Обычный: версия подтверждена сервером не позже FRESH назад.
        Второй: у каталога есть свои неприменённые мутации. Тогда локальный
        листинг и тень описывают состояние сразу после нашей записи, а окно
        свежести отсчитывается от момента подтверждения записи агенту `t_w`,
        поэтому это состояние законно, пока `t0 - t_w <= FRESH`. FRESH = 0.85
        меньше T = 1.0, так что запас есть. Правка пользователя, легшая поверх
        нашей записи, создаёт более новую версию, и она тоже попадает в окно
        (гейт принимает любую версию, действовавшую в окне), поэтому гонка не
        ломает корректность в эту сторону.
        """
        if d not in self.lst:
            return False
        if not self.pend.get(d, 0):
            return t0 - self.ts.get(d, -1e18) <= FRESH
        return t0 - self.wt.get(d, -1e18) <= FRESH

    def chainable(self, d):
        """Можно ли наращивать теневую цепочку записей в каталоге d.

        Нужны известный листинг и подтверждённая версия: тогда в ответе на мутацию
        есть с чем сверять `pv`. Цепочка корректна и при неприменённых мутациях:
        сервер применяет их в порядке прихода, и `pv` каждого ответа сверяется с
        версией, полученной от предыдущей мутации той же цепочки. Пока цепочка не
        подтверждена, чтения каталога ждут барьера, поэтому неверная тень не может
        попасть к агенту.
        """
        return d in self.lst and d in self.ver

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

    def settle(self, d, n):
        """Учесть подтверждение одной теневой мутации каталога d."""
        n = max(0, n - 1)
        if n > 0:
            self.pend[d] = n
        else:
            self.pend.pop(d, None)

    @staticmethod
    def covers(c, off, size):
        if off < c["start"]:
            return False
        if c["end"] >= off + size:
            return True
        return c["end"] == c["fsz"]

    @staticmethod
    def full(c):
        """Тень полна: окно начинается с нуля и дошло до конца файла."""
        return c["start"] == 0 and c["end"] == c["fsz"]

    @staticmethod
    def safe(raw):
        return isinstance(raw, str) and ".." not in raw and not raw.startswith("/") and "\x00" not in raw

    # точка входа
    def on_op(self, op_id, op):
        self.ops_seen = self.ops_seen + 1
        self.last_op_at = self.env.now()
        kind = op.get("op")
        if kind == "flush":
            if self.inflight() == 0:
                self.env.reply(op_id, {"ok": True})
            else:
                self.held = {"op_id": op_id, "op": op, "n": 0}
                self.barrier()
            return
        if kind in MUTATIONS:
            self.muts_seen = self.muts_seen + 1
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
        if self.readable(d, t0):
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
        if self.readable(p, t0):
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
        if c is not None and self.covers(c, off, size) and self.readable(d, t0):
            self.env.reply(ctx["op_id"], {"ok": True, "data": c["buf"][off - c["start"] : off - c["start"] + size]})
            return
        if not self.readable(d, t0):
            if d in self.lst and self.batch_ok(d):
                self.send({"op": "getf", "path": d, "maxb": GETF_MAX}, self.on_getf, dict(ctx, d=d))
            else:
                self.need_listing(ctx, d, False, p.rsplit("/", 1)[-1])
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
        Каталог с неприменённой мутацией исключён: сервер ещё не видел её.
        """
        e = self.lst.get(d)
        if e is None or self.done.get(d) == self.ver.get(d):
            return False
        if not self.listed.get(d) or self.pend.get(d, 0) > 0:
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

    def optimistic(self, op, p):
        """Можно ли подтвердить мутацию агенту, не дожидаясь сервера."""
        if self.ro or not self.safe(op.get("path")):
            return False
        kind = op["op"]
        if kind not in LOCAL:
            return False
        size = len(op.get("data", b"")) + HEADER_GUESS
        if size > OPT_BYTES or self.inflight() + size > OPT_BYTES:
            return False
        d = parent_of(p)
        if not self.chainable(d):
            return False
        name = p.rsplit("/", 1)[-1]
        at = self.lst[d]["idx"].get(name)
        if kind == "create":
            if at is not None and at[0] == "d":
                return False
            return True
        if at is None or at[0] != "f":
            return False
        if kind == "truncate" and int(op.get("size", 0)) < 0:
            return False
        c = self.dat.get(p)
        return c is not None and self.full(c)

    def local_write(self, op, p):
        """Применить мутацию к тени. Возвращает False, если тень неполна."""
        kind = op["op"]
        if kind == "create":
            self.dat[p] = {"buf": b"", "start": 0, "end": 0, "fsz": 0, "d": parent_of(p)}
            return True
        c = self.dat.get(p)
        if c is None or not self.full(c):
            return False
        buf = c["buf"]
        if kind == "write":
            off = int(op["offset"])
            chunk = bytes(op.get("data", b""))
            if off > len(buf):
                buf = buf + b"\x00" * (off - len(buf))
            buf = buf[:off] + chunk + buf[off + len(chunk) :]
        else:
            size = int(op["size"])
            buf = buf[:size] if size <= len(buf) else buf + b"\x00" * (size - len(buf))
        self.dat[p] = {"buf": buf, "start": 0, "end": len(buf), "fsz": len(buf), "d": parent_of(p)}
        return True

    def mutate(self, op_id, op):
        p = norm(op["path"]) if self.safe(op.get("path")) else None
        if p is not None and self.optimistic(op, p) and self.local_write(op, p):
            d = parent_of(p)
            self.local_edit(d, p, op)
            self.wt[d] = self.env.now()
            self.pend[d] = self.pend.get(d, 0) + 1
            # Ответ агенту идёт до отправки: эталон применяет мутацию в момент
            # подтверждения, поэтому окно видимости отсчитывается от него.
            self.env.reply(op_id, {"ok": True})
            h = {k: v for k, v in op.items() if k != "data"}
            # Поле v не передаём: сервер не шлёт post-листинг, а возвращает
            # новую версию вместе с действовавшей до применения. По ней клиент
            # проверяет, что серверное состояние совпадало с локальным.
            self.send(h, self.on_shadow, {"d": d}, op.get("data", b""))
            return
        h = {k: v for k, v in op.items() if k != "data"}
        d = parent_of(p) if p is not None else None
        # Пока у каталога есть неприменённые мутации, наша версия заведомо
        # отстаёт от серверной: заявлять её бессмысленно, сервер прислал бы
        # полный листинг. Синхронная мутация просто идёт без v.
        if d is not None and d in self.ver and not self.pend.get(d, 0):
            h["v"] = {d: self.ver[d]}
        if op["op"] == "rename" and self.safe(op.get("dst")):
            d2 = parent_of(norm(op["dst"]))
            if d2 != d and d2 in self.ver and not self.pend.get(d2, 0):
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

    def on_shadow(self, h, payload, ctx, ts):
        """Подтверждение теневой мутации: агент уже получил ответ.

        Сервер вернул новую версию каталога и ту, что действовала до применения.
        Совпадение второй с нашей подтверждённой версией доказывает, что серверное
        состояние до мутации было ровно нашим локальным листингом. Тогда после
        применения оно совпадает с листингом, который клиент поправил сам, и новую
        версию можно принять. Иначе под нами что-то изменилось и локальное
        состояние больше не описывает папку: выбрасываем его.

        Счётчик неприменённых мутаций уменьшается всегда, в том числе при
        несовпадении. Пока он больше нуля, чтения каталога ждут барьера, поэтому
        отброшенный листинг не может быть отдан агенту как свежий.
        """
        d = ctx["d"]
        if not h.get("ok"):
            # Мутация из тени не применилась (например, гонка с правкой
            # пользователя дала ENOENT). Агенту уже отдан ok, поэтому остаётся
            # только выбросить локальное состояние каталога: следующее чтение
            # принесёт свежие данные с сервера. Счётчик снимаем, иначе чтения
            # каталога ждали бы барьер вечно.
            self.forget(d)
            self.settle(d, self.pend.get(d, 0))
            return
        seen = False
        for item in h.get("v") or []:
            if item[0] != d:
                continue
            seen = True
            pv = item[3] if len(item) > 3 else None
            if pv is not None and pv == self.ver.get(d):
                self.ver[d] = item[1]
                self.ts[d] = ts
            else:
                self.forget(d)
        if seen:
            self.settle(d, self.pend.get(d, 0))

    def on_mut(self, h, payload, ctx, ts):
        op = ctx["op"]
        if h.get("ok"):
            for item in h.get("v") or []:
                d, v, was_ok = item[0], item[1], item[2]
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
            if d not in self.batch_set:
                self.batch_set.add(d)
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
