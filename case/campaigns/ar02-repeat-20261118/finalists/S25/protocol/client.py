"""Клиент протокола монтирования. Работает в сандбоксе рядом с агентом.

Механизм M1, зеркало метаданных. На старте сессии клиент одним сообщением получает
снимок метаданных всего дерева: путь, тип узла и размер файла. Содержимое файлов в
снимок не входит. Дальше stat и listdir путей, которые есть в зеркале, отвечаются
локально, без сети, поэтому ожидание агента на них равно нулю.

Свои правки агента клиент применяет к зеркалу сам, потому что сервер уже подтвердил
результат операции. О правке пользователя сервер присылает уведомление; по нему
затронутый путь становится неизвестным, а список детей его родителя требует
перечитывания.

Версия 2 добавляет локальные отрицательные ответы. Отсутствующий путь даёт ENOENT,
ссылка и выход за папку дают EACCES, чтение каталога даёт EISDIR, listdir файла даёт
ENOTDIR, а в режиме ro запись даёт EROFS. Если список детей каталога помечен
устаревшим после правки пользователя, ответ про отсутствующий путь не выдаётся
локально: он идёт на сервер. Содержимое файлов не кешируется, каждый успешный read
идёт на сервер.

Интерфейс (его вызывает раннер, менять сигнатуры нельзя).
Client(env, config)              env.now(), env.send(bytes), env.set_timer(delay, key), env.reply(op_id, result)
on_start()                       сессия началась, агент еще думает над первым шагом
on_op(op_id, op)                 операция агента, ответить env.reply(op_id, result) сейчас или позже
on_message(data)                 пришло сообщение от сервера
on_timer(key)                    сработал таймер
"""

import json
import struct
import zlib

MUTATIONS = ("create", "write", "truncate", "mkdir", "unlink", "rename")
TYPES = {"d": "dir", "f": "file", "l": "link"}
PF_START = 32768  # начальный бюджет дочитывания содержимого, байт
PF_MIN = 8192  # нижний предел бюджета дочитывания
PF_MAX = 196608  # верхний предел бюджета дочитывания
PF_FILE = 65536  # файл крупнее не дочитывается
WB_BUDGET = 40960  # окно неприменённых записей, проводных байт: 0,67 с на худшем профиле
MSS = 1448


def wire_bytes(n):
    """Оценка проводных байт сообщения с полезной нагрузкой n."""
    packets = (n + 160) // MSS + 1
    return n + 160 + packets * 74


def pack(header, payload=b""):
    h = json.dumps(header, separators=(",", ":")).encode()
    return struct.pack(">I", len(h)) + h + payload


def unpack(data):
    n = struct.unpack(">I", data[:4])[0]
    return json.loads(data[4 : 4 + n]), data[4 + n :]


def split_path(path):
    """Нормализация пути как у папки пользователя. None означает EACCES."""
    if not isinstance(path, str) or path.startswith("/") or "\x00" in path:
        return None
    parts = []
    for part in path.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return parts


def parent_of(path):
    i = path.rfind("/")
    return path[:i] if i >= 0 else ""


def name_of(path):
    i = path.rfind("/")
    return path[i + 1 :]


class Client:
    def __init__(self, env, config):
        self.env = env
        self.config = config
        self.read_only = bool(config.get("read_only"))
        self.next_req = 1
        self.want = 0
        self.waiting = {}
        self.nodes = {"": ("d", 0)}
        self.kids = {"": set()}
        self.dirty = set()
        self.stale = set()
        self.pre = []
        self.ready = False
        self.contents = {}
        self.budget = PF_START
        self.pf_sent = 0
        self.pf_used = 0
        # write-behind: записи, подтверждённые агенту, но ещё не применённые сервером
        self.seq = 0
        self.done = 0
        self.wb_sent = 0
        self.wb_done = 0
        self.wb_pending = {}
        self.barrier = {}

    # снимок дерева

    def on_start(self):
        req = self.next_req
        self.next_req += 1
        self.want = req
        self.env.send(pack({"op": "snap", "req": req}))

    def _load(self, blob):
        nodes = {"": ("d", 0)}
        kids = {"": set()}
        for line in zlib.decompress(blob).decode().split("\n"):
            if not line:
                continue
            f = line.split("\t")
            p = f[0]
            tag = f[1]
            if tag == "d":
                nodes[p] = ("d", 0)
                kids[p] = set()
            elif tag == "f":
                nodes[p] = ("f", int(f[2]))
            else:
                nodes[p] = ("l", 0)
            par = parent_of(p)
            s = kids.get(par)
            if s is None:
                s = kids[par] = set()
            s.add(name_of(p))
        self.nodes = nodes
        self.kids = kids
        self.ready = True
        for op in self.pre:
            self._apply(op)
        self.pre = []

    # разбор пути по зеркалу

    def _walk(self, parts):
        """("o", узел, путь) известного пути, ("e", код) ошибки, ("m",) для отсутствующего пути."""
        nodes = self.nodes
        kids = self.kids
        dirty = self.dirty
        cur = ""
        for part in parts:
            if cur in dirty:
                return None
            node = nodes.get(cur)
            if node is None:
                return None
            if node[0] != "d":
                return ("e", "EACCES" if node[0] == "l" else "ENOTDIR")
            s = kids.get(cur)
            if s is None:
                return None
            if part not in s:
                if cur in self.stale:
                    return None
                return ("m",)
            cur = cur + "/" + part if cur else part
        if cur in dirty:
            return None
        node = nodes.get(cur)
        if node is None:
            return None
        if node[0] == "l":
            return ("e", "EACCES")
        return ("o", node, cur)

    def _local(self, kind, op):
        if not self.ready:
            return None
        parts = split_path(op.get("path"))
        if parts is None:
            return {"ok": False, "error": "EACCES"}
        st = self._walk(parts)
        if st is None:
            return None
        if st[0] == "e":
            return {"ok": False, "error": st[1]}
        if st[0] == "m":
            return {"ok": False, "error": "ENOENT"}
        node, path = st[1], st[2]
        if kind == "stat":
            return {"ok": True, "type": TYPES[node[0]], "size": node[1]}
        if node[0] != "d":
            return {"ok": False, "error": "ENOTDIR"}
        if path in self.stale:
            return None
        s = self.kids.get(path)
        if s is None:
            return None
        return {"ok": True, "entries": sorted(s)}

    def _local_read(self, op):
        """Локально отвечаем на ошибочные исходы чтения и на дочитанное содержимое."""
        if not self.ready:
            return None
        parts = split_path(op.get("path"))
        if parts is None:
            return {"ok": False, "error": "EACCES"}
        st = self._walk(parts)
        if st is None:
            return None
        if st[0] == "e":
            return {"ok": False, "error": st[1]}
        if st[0] == "m":
            return {"ok": False, "error": "ENOENT"}
        node, path = st[1], st[2]
        if node[0] == "d":
            return {"ok": False, "error": "EISDIR"}
        data = self.contents.get(path)
        if data is None:
            return None
        offset = int(op.get("offset", 0))
        size = int(op.get("size", 0))
        self.pf_used += min(len(data), size)
        return {"ok": True, "data": data[offset : offset + size]}

    # операции агента

    def on_op(self, op_id, op):
        kind = op["op"]
        if kind == "stat" or kind == "listdir":
            res = self._local(kind, op)
            if res is not None:
                self.env.reply(op_id, res)
                return
        elif kind == "read":
            res = self._local_read(op)
            if res is not None:
                self.env.reply(op_id, res)
                return
        elif kind in MUTATIONS:
            if self.read_only:
                bad = split_path(op.get("path")) is None
                if kind == "rename":
                    bad = bad or split_path(op.get("dst")) is None
                self.env.reply(op_id, {"ok": False, "error": "EACCES" if bad else "EROFS"})
                return
            data = op.get("data") or b""
            cost = wire_bytes(len(data))
            if cost <= WB_BUDGET and self.wb_sent - self.wb_done + cost <= WB_BUDGET:
                # Подтвердить сразу и отправить запись без ожидания ответа.
                self.seq += 1
                self.wb_sent += cost
                self.wb_pending[self.seq] = cost
                header = {k: v for k, v in op.items() if k != "data"}
                header["t"] = "mut"
                header["s"] = self.seq
                if data:
                    header["dl"] = len(data)
                self.env.send(pack(header, data))
                self._apply(op)
                self.env.reply(op_id, {"ok": True})
                return
        req = self.next_req
        self.next_req += 1
        self.waiting[req] = (op_id, op)
        header = {k: v for k, v in op.items() if k != "data"}
        header["t"] = "q"
        self.barrier[req] = self.seq
        if kind == "read":
            hint = self._read_hint(op.get("path"))
            if hint is not None:
                header["pf"] = hint
        header["req"] = req
        self.env.send(pack(header, op.get("data", b"")))

    def _advance(self, seq):
        """Отметить применёнными все записи до seq включительно."""
        if seq > self.seq:
            seq = self.seq
        while self.done < seq:
            self.done += 1
            cost = self.wb_pending.pop(self.done, None)
            if cost is not None:
                self.wb_done += cost

    def _read_hint(self, path):
        """Бюджет дочитывания для этого read либо None, если дочитывать нечего."""
        if self.budget <= 0:
            return None
        parts = split_path(path)
        if not parts:
            return None
        p = "/".join(parts)
        node = self.nodes.get(p)
        if node is None or node[0] != "f" or node[1] > PF_FILE:
            return None
        if not self.kids.get(parent_of(p)):
            return None
        return [PF_FILE, self.budget]

    def _tune(self):
        """Полезность дочитывания задает бюджет: много прочитанного растит его, мало режет."""
        if self.pf_sent < 16384:
            return
        ratio = self.pf_used / self.pf_sent
        if ratio > 0.7:
            self.budget = min(PF_MAX, self.budget * 2)
        elif ratio < 0.35:
            self.budget = max(PF_MIN, self.budget // 2)
        self.pf_sent = 0
        self.pf_used = 0

    def _absorb_read(self, path, header, payload):
        """Хвост ответа read: сначала запрошенные байты, затем дочитанные соседи."""
        manifest = header.get("pf")
        if not isinstance(manifest, list):
            return
        at = int(header.get("dlen", 0))
        if at < 0 or at > len(payload):
            return
        base = parent_of(path)
        for row in manifest:
            if not isinstance(row, list) or len(row) < 2:
                return
            name, n = row[0], int(row[1])
            if n < 0 or at + n > len(payload):
                return
            child = name if not base else base + "/" + name
            self.contents[child] = payload[at : at + n]
            self.pf_sent += n
            at += n

    def on_message(self, data):
        header, payload = unpack(data)
        if header.get("ntf"):
            self._drop(header["p"])
            return
        if header.get("t") == "ack":
            self._advance(int(header.get("s", 0)))
            return
        req = header.pop("req", None)
        if req is None:
            return
        if header.get("snap"):
            if req == self.want:
                self._load(payload)
            return
        op_id, op = self.waiting.pop(req, None)
        if op_id is None:
            return
        self._advance(self.barrier.pop(req, 0))
        if header.pop("has_data", False):
            if header.pop("z", False):
                payload = zlib.decompress(payload)
            dlen = header.get("dlen")
            if op["op"] == "read" and isinstance(dlen, int) and 0 <= dlen <= len(payload):
                # Хвост payload после dlen это дочитанные соседи, а не ответ на read.
                header["data"] = payload[:dlen]
            else:
                header["data"] = payload
        kind = op["op"]
        if header.get("ok"):
            if kind in MUTATIONS:
                self._apply(op)
            elif kind == "stat":
                self._learn_stat(op.get("path"), header)
            elif kind == "listdir":
                self._learn_dir(op.get("path"), header.get("entries") or ())
            elif kind == "read":
                self._absorb_read(op.get("path"), header, payload)
                self._tune()
        self.env.reply(op_id, header)

    def on_timer(self, key):
        pass

    # поддержка зеркала

    def _drop(self, p):
        """Путь и его потомки становятся неизвестными, список детей родителя требует перечитывания."""
        nodes = self.nodes
        kids = self.kids
        nodes.pop(p, None)
        kids.pop(p, None)
        pre = p + "/"
        for k in [k for k in nodes if k.startswith(pre)]:
            del nodes[k]
        for k in [k for k in kids if k.startswith(pre)]:
            del kids[k]
        for k in [k for k in self.contents if k.startswith(pre)]:
            del self.contents[k]
        self.contents.pop(p, None)
        self.dirty.add(p)
        self.stale.add(parent_of(p))

    def _learn_stat(self, path, header):
        parts = split_path(path)
        if parts is None:
            return
        p = "/".join(parts)
        if header.get("type") == "dir":
            self.nodes[p] = ("d", 0)
            if p not in self.kids:
                # списка детей нет: listdir должен спросить сервер, а не вернуть пусто
                self.stale.add(p)
        else:
            self.nodes[p] = ("f", int(header.get("size", 0)))
        self.dirty.discard(p)
        par = parent_of(p)
        s = self.kids.get(par)
        if s is not None:
            s.add(name_of(p))

    def _learn_dir(self, path, entries):
        parts = split_path(path)
        if parts is None:
            return
        p = "/".join(parts)
        new = set(entries)
        old = self.kids.get(p)
        if old is not None:
            for name in old - new:
                self._forget(p + "/" + name if p else name)
        self.kids[p] = new
        self.nodes[p] = ("d", 0)
        self.stale.discard(p)
        self.dirty.discard(p)
        par = parent_of(p)
        s = self.kids.get(par)
        if s is not None:
            s.add(name_of(p))

    def _forget(self, p):
        nodes = self.nodes
        kids = self.kids
        nodes.pop(p, None)
        kids.pop(p, None)
        self.contents.pop(p, None)
        pre = p + "/"
        for k in [k for k in nodes if k.startswith(pre)]:
            del nodes[k]
        for k in [k for k in kids if k.startswith(pre)]:
            del kids[k]
        for k in [k for k in self.contents if k.startswith(pre)]:
            del self.contents[k]

    def _apply(self, op):
        if not self.ready:
            self.pre.append(op)
            return
        kind = op["op"]
        parts = split_path(op.get("path"))
        if parts is None:
            return
        p = "/".join(parts)
        nodes = self.nodes
        kids = self.kids
        dirty = self.dirty
        par = parent_of(p)
        name = name_of(p)
        if kind != "create":
            # Своя правка делает дочитанное содержимое пути недействительным.
            self.contents.pop(p, None)
        if kind == "create":
            nodes[p] = ("f", 0)
            self.contents.pop(p, None)
            dirty.discard(p)
            s = kids.get(par)
            if s is not None:
                s.add(name)
        elif kind == "write":
            old = nodes.get(p)
            n = int(op["offset"]) + len(op.get("data") or b"")
            if old is not None and old[1] > n:
                n = old[1]
            if old is not None and p not in dirty:
                nodes[p] = ("f", n)
        elif kind == "truncate":
            if p in nodes and p not in dirty:
                nodes[p] = ("f", int(op["size"]))
        elif kind == "mkdir":
            nodes[p] = ("d", 0)
            kids[p] = set()
            dirty.discard(p)
            self.stale.discard(p)
            s = kids.get(par)
            if s is not None:
                s.add(name)
        elif kind == "unlink":
            self._forget(p)
            dirty.discard(p)
            s = kids.get(par)
            if s is not None:
                s.discard(name)
        elif kind == "rename":
            dparts = split_path(op.get("dst"))
            if dparts is None:
                return
            dst = "/".join(dparts)
            dpar = parent_of(dst)
            node = nodes.get(p)
            if node is not None and node[0] != "d" and p not in dirty:
                del nodes[p]
                nodes[dst] = node
                s = kids.get(par)
                if s is not None:
                    s.discard(name)
                s = kids.get(dpar)
                if s is not None:
                    s.add(name_of(dst))
            else:
                self._drop(p)
                self._drop(dst)
