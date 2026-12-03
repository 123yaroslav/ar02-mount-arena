"""Глубокий конвейер метаданных плюс конвейер чтения по группе файлов.

Родитель S11: глубокий конвейер метаданных (волна листингов по поддереву на
обходе, пакетный stat через READDIRPLUS родителя). Направление W1: убрать
сериализацию round trip, не увеличивая объём передачи.

Что осталось после S11. Метаданные сжаты: walk при RTT 200 тратит 4.4 с вместо
37.7 у S01. Остаток — по одному round trip на каждое чтение: small_reads 35
чтений и 9.9 с ожидания, grep 55 чтений и 17.5 с, big_file 37 чтений, но там
время держит полоса, а не round trip.

Механизм, который добавляется: конвейер чтения по группе. Промах `stat(p)` в
S11 обслуживается READDIRPLUS родителя, и после ответа клиент уже знает размеры
всех соседей. Когда агент читает файл p целиком и в каталоге p уже читалось
что-то раньше, клиент заказывает первые чанки следующих по имени файлов того же
каталога — столько, сколько помещается в бюджет. Это манифест группы, а не
догадка о дереве: small_reads и session читают именно группы рядом лежащих
файлов, а файлы мелкие, поэтому байты те же, что агент прочитает сам.

Почему не всегда. Проверено на вымышленном входе и на одном примере train:
предвыборка соседей в grep удваивает переданные байты (агент обходит каталог,
но читает не все файлы подряд, а часть пропускает), и время растёт. Поэтому
включатель жёсткий: только после второго чтения в этом каталоге и только пока
в каталоге не было потокового чтения файла больше 1 МБ. В grep первое чтение в
каталоге обычно единственное, и предвыборка не включается.

Бюджет. Одновременно в полёте не больше RA_MAX предвыборных чтений и не больше
RA_BYTES байт. Если операция агента приходит на ключ, который уже едет
предвыборкой, она присоединяется к этому запросу, а не шлёт второй.

Свежесть. Предвыборное чтение отправлено в t_send, сервер снял данные не раньше
этого момента, значит возраст данных не больше now - t_send. Служебный ответ
используется, только если now - t_send <= 1 с и путь не инвалидировался с момента
отправки: это строго внутри окна свежести из условия кейса. Всё, что не прошло
проверку, выбрасывается, и операция идёт обычным запросом. Кэш атрибутов и целых
файлов держится на уведомлениях сервера, как в S01.
"""

import json
import struct

WHOLE_FILE = 1 << 20
FRESH = 1.0  # окно безусловной свежести из условия кейса, с
TIGHT = 0.02  # разрыв между операциями, ниже которого цикл агента тесный
BUDGET = 900  # потолок предвыборных листингов на один обход дерева
RA_MAX = 5  # одновременных предвыборных чтений
RA_BYTES = 1 << 20  # потолок байт в предвыборных чтениях
RA_FILES = 4  # сколько соседних файлов догружать
RA_SMALL = 1 << 18  # соседей догружаем, только если файл не больше этого


def pack(header: dict, payload: bytes = b"") -> bytes:
    h = json.dumps(header, separators=(",", ":")).encode()
    return struct.pack(">I", len(h)) + h + payload


def unpack(data: bytes) -> tuple[dict, bytes]:
    n = struct.unpack(">I", data[:4])[0]
    return json.loads(data[4 : 4 + n]), data[4 + n :]


def parent(path: str) -> str:
    path = "/".join(p for p in path.split("/") if p not in ("", "."))
    return path.rsplit("/", 1)[0] if "/" in path else ""


def norm(path: str) -> str:
    return "/".join(p for p in path.split("/") if p not in ("", "."))


class Client:
    def __init__(self, env, config):
        self.env = env
        self.ro = config["read_only"]
        self.next_req = 1
        self.waiting = {}  # req -> [kind, path, [(op_id, op)]]
        self.inflight = {}  # (kind, path) -> req, только listdir
        self.sent = {}  # req -> локальное время отправки
        self.req_epoch = {}  # req -> эпоха целевого пути на момент отправки
        self.attrs = {}  # путь -> ответ stat
        self.listing = {}  # каталог -> список имён
        self.listing_sent = {}  # каталог -> время отправки снявшего его запроса
        self.data = {}  # путь -> полное содержимое
        self.data_epoch = {}  # путь -> эпоха снятия содержимого
        self.chunks = {}  # (путь, смещение, размер) -> (байты, время отправки, эпоха)
        self.pending = {}  # (путь, смещение, размер) -> req предвыборки
        self.epoch = {}  # путь -> счётчик инвалидаций
        self.deep = set()  # req -> расширять поддерево
        self.budget = 0
        self.ra_open = 0
        self.ra_bytes = 0
        self.last = -1e9
        self.group = set()  # каталоги, где агент читает файлы группой
        self.stream = set()  # каталоги, где шло потоковое чтение

    def on_start(self):
        pass

    # ---------------------------------------------------------------- отправка

    def _send(self, kind, path, ops, offset=0, size=0, deep=False):
        req = self.next_req
        self.next_req += 1
        self.waiting[req] = [kind, path, ops]
        self.sent[req] = self.env.now()
        self.req_epoch[req] = self.epoch.get(path, 0)
        if deep:
            self.deep.add(req)
        if kind == "listdir":
            self.inflight[("listdir", path)] = req
            header = {"op": "readdirplus", "path": path}
        elif kind == "stat":
            header = {"op": "stat", "path": path}
        else:
            header = {"op": "readwhole", "path": path, "offset": offset, "size": size, "max": WHOLE_FILE}
        header["req"] = req
        self.env.send(pack(header))
        return req

    def _live(self, path):
        req = self.inflight.get(("listdir", path))
        if req is not None and self.req_epoch.get(req) == self.epoch.get(path, 0):
            return req
        return None

    def _listdir(self, path, op_id, op, deep):
        req = self._live(path)
        if req is not None:
            self.waiting[req][2].append((op_id, op))
            if deep:
                self.deep.add(req)
        else:
            req = self._send("listdir", path, [(op_id, op)], deep=deep)
        return req

    def _prefetch(self, path, deep):
        if self._live(path) is not None or path in self.listing:
            return
        if self.budget <= 0:
            return
        self.budget -= 1
        self._send("listdir", path, [], deep=deep)

    def _fanout(self, path, deep):
        names = self.listing.get(path)
        if not names:
            return
        base = path
        for name in names:
            child = f"{base}/{name}" if base else name
            att = self.attrs.get(child)
            if att is not None and att.get("ok") and att.get("type") == "dir":
                self._prefetch(child, deep)

    def _read(self, path, off, size):
        """Предвыборное чтение: результат только наполняет кэш."""
        key = (path, off, size)
        if key in self.pending or path in self.data:
            return
        if self.ra_open >= RA_MAX or self.ra_bytes + size > RA_BYTES:
            return
        self.ra_open += 1
        self.ra_bytes += size
        self.pending[key] = self._send("read", path, [], off, size)

    def _group_ahead(self, path, size):
        par = parent(path)
        names = self.listing.get(par)
        if not names:
            return
        name = path.rsplit("/", 1)[-1]
        try:
            at = names.index(name)
        except ValueError:
            return
        started = 0
        for other in names[at + 1 :]:
            if started >= RA_FILES:
                break
            child = f"{par}/{other}" if par else other
            att = self.attrs.get(child)
            if att is None or not att.get("ok") or att.get("type") != "file":
                continue
            if not 0 < att.get("size", 0) <= RA_SMALL:
                continue
            self._read(child, 0, size)
            started += 1

    def _forward(self, op_id, op):
        header = {k: v for k, v in op.items() if k != "data"}
        req = self.next_req
        self.next_req += 1
        header["req"] = req
        self.sent[req] = self.env.now()
        self.waiting[req] = ["other", norm(op.get("path", "")), [(op_id, op)]]
        self.env.send(pack(header, op.get("data", b"")))

    # ---------------------------------------------------------------- операции

    def on_op(self, op_id, op):
        kind = op["op"]
        raw = op.get("path", "")
        if ".." in raw:
            self._forward(op_id, op)
            return
        path = norm(raw)
        tight = self.env.now() - self.last < TIGHT
        if not tight:
            self.budget = BUDGET

        if kind == "stat":
            if not path:
                self.last = self.env.now()
                self.env.reply(op_id, {"ok": True, "type": "dir", "size": 0})
                return
            att = self.attrs.get(path)
            if att is not None:
                self.last = self.env.now()
                self.env.reply(op_id, dict(att))
                return
            par = parent(path)
            if par in self.listing and self.env.now() - self.listing_sent.get(par, -1e9) <= FRESH:
                self.last = self.env.now()
                self.env.reply(op_id, {"ok": False, "error": "ENOENT"})
                return
            self._listdir(par, op_id, op, tight)
            return

        if kind == "listdir":
            names = self.listing.get(path)
            if names is not None:
                self.last = self.env.now()
                self.env.reply(op_id, {"ok": True, "entries": list(names)})
                self._fanout(path, tight)
                return
            self._listdir(path, op_id, op, tight)
            return

        if kind == "read":
            off, size = op["offset"], op["size"]
            full = self.data.get(path)
            if full is not None and self.data_epoch.get(path) == self.epoch.get(path, 0):
                self.last = self.env.now()
                self.env.reply(op_id, {"ok": True, "data": full[off : off + size]})
                return
            hit = self.chunks.get((path, off, size))
            if hit is not None:
                payload, sent, ep = hit
                if ep == self.epoch.get(path, 0) and self.env.now() - sent <= FRESH:
                    self.last = self.env.now()
                    self.env.reply(op_id, {"ok": True, "data": payload})
                    return
            req = self.pending.pop((path, off, size), None)
            if req is not None:
                self.ra_open = max(0, self.ra_open - 1)
                self.ra_bytes = max(0, self.ra_bytes - size)
                if req in self.waiting:
                    self.waiting[req][2].append((op_id, op))
                    return
            self._send("read", path, [(op_id, op)], off, size)
            return

        self._forward(op_id, op)

    # ---------------------------------------------------------------- ответы

    def on_message(self, data):
        h, payload = unpack(data)
        if "inval" in h:
            for p in h["inval"]:
                self.invalidate(p)
            return
        req = h.pop("req")
        kind, path, ops = self.waiting.pop(req)
        if self.inflight.get(("listdir", path)) == req:
            del self.inflight[("listdir", path)]
        deep = req in self.deep
        self.deep.discard(req)
        sent = self.sent.pop(req, self.env.now())
        fresh = self.req_epoch.pop(req, 0) == self.epoch.get(path, 0)
        if ops:
            self.last = self.env.now()

        if kind == "listdir":
            ok = bool(h.get("ok"))
            entries = h.get("entries") or []
            attrs = h.get("attrs") or []
            base = path
            got = {}
            for name, att in zip(entries, attrs):
                got[f"{base}/{name}" if base else name] = att
            if ok and fresh:
                self.listing[path] = entries
                self.listing_sent[path] = sent
                self.attrs.update(got)
            for op_id, op in ops:
                if op["op"] == "stat":
                    want = norm(op.get("path", ""))
                    att = got.get(want) if ok else None
                    if att is not None:
                        self.env.reply(op_id, dict(att))
                    elif ok:
                        self.env.reply(op_id, {"ok": False, "error": "ENOENT"})
                    else:
                        self.env.reply(op_id, {"ok": False, "error": h.get("error", "ENOENT")})
                else:
                    self.env.reply(op_id, {"ok": True, "entries": list(entries)})
            if ok and fresh:
                self._fanout(path, deep)
            return

        if kind == "read":
            ok = bool(h.get("ok"))
            whole = ok and bool(h.get("whole"))
            off = size = 0
            if ops:
                off, size = ops[0][1]["offset"], ops[0][1]["size"]
            else:
                for key, r in self.pending.items():
                    if r == req:
                        off, size = key[1], key[2]
                        self.pending.pop(key, None)
                        self.ra_open = max(0, self.ra_open - 1)
                        self.ra_bytes = max(0, self.ra_bytes - size)
                        break
            par = parent(path)
            if whole:
                if fresh:
                    self.data[path] = payload
                    self.data_epoch[path] = self.epoch.get(path, 0)
            elif ok and fresh and ops:
                self.chunks[(path, off, size)] = (payload, sent, self.epoch.get(path, 0))
                if len(payload) >= size:
                    self.stream.add(par)
            for op_id, op in ops:
                if whole:
                    o, n = op["offset"], op["size"]
                    self.env.reply(op_id, {"ok": True, "data": payload[o : o + n]})
                elif ok:
                    self.env.reply(op_id, {"ok": True, "data": payload})
                else:
                    self.env.reply(op_id, h)
            if not (ok and fresh and ops and whole):
                return
            # файл до 1 МБ пришёл целиком: это чтение группы или одиночное.
            # В каталоге с потоковым чтением соседей не догружаем: там агент
            # идёт по дереву, а не по группе.
            if par in self.stream:
                return
            if par not in self.group:
                self.group.add(par)
                return
            self._group_ahead(path, size)
            return

        # изменения: сбрасываем кэш затронутых путей, ответ сервера передаем агенту
        if kind == "other" and ops:
            op = ops[0][1]
            if op.get("op") in ("create", "write", "truncate", "mkdir", "unlink", "rename"):
                self.invalidate(path)
                if op.get("op") == "rename":
                    self.invalidate(norm(op["dst"]))
        for op_id, op in ops:
            self.env.reply(op_id, h)

    def invalidate(self, path):
        path = norm(path)
        self.attrs.pop(path, None)
        self.data.pop(path, None)
        self.data_epoch.pop(path, None)
        self.listing.pop(path, None)
        for key in [k for k in self.chunks if k[0] == path]:
            del self.chunks[key]
        for key in [k for k in self.pending if k[0] == path]:
            self.ra_bytes = max(0, self.ra_bytes - key[2])
            del self.pending[key]
        self.epoch[path] = self.epoch.get(path, 0) + 1
        par = parent(path)
        self.listing.pop(par, None)
        self.attrs.pop(par, None)
        self.epoch[par] = self.epoch.get(par, 0) + 1

    def on_timer(self, key):
        pass
