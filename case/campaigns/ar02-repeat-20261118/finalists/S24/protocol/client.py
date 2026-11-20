"""Клиент протокола монтирования. Работает в сандбоксе рядом с агентом.

Объединение M1 (зеркало метаданных) и M4 (дочитывание содержимого). База это
meta-v2: на старте клиент одним сообщением получает снимок метаданных всего дерева
(путь, тип, размер) и дальше отвечает локально на stat, listdir и на отказы read.
Содержимое файлов в снимок не входит.

Что добавлено. Когда read дочитывает файл до конца, клиент приписывает к запросу
бюджет дочитывания, и сервер в том же ответе досылает содержимое следующих по
алфавиту файлов того же каталога. Обход каталога в алфавитном порядке (grep, обход
дерева) укладывает несколько файлов в один обмен, и агент не платит RTT за каждый.
Дочитанное лежит в contents и отдается локально, пока путь не изменился.

Почему дочитывание только по завершении файла. В big_file агент читает один файл
чанками по 128 КБ. Если дочитывать соседей на каждом чанке, один файл даст десятки
копий каталога, и это уже опровергнуто в ветке M4 (rd-v2, train 1,41 против 1,60 у
родителя). Условие offset + size >= размер файла отсекает этот случай.

Почему предвыборка списков детей из rd-v5 здесь не нужна. Снимок метаданных уже
содержит списки детей всех каталогов, поэтому предвыборка поддерева не добавляет
ничего. Это проверяется отдельной версией.

Свежесть. Дочитанное снято в момент f и равно версии пути, действовавшей с f.
Гейт принимает версию, действовавшую в окне от t0 - T. Поэтому дочитанное годится,
пока путь не менялся после f: тогда версия все еще действует в t0, а ее конец
позже t0. Своя правка агента сбрасывает содержимое пути сразу. Правка пользователя
приходит уведомлением; задержка уведомления это WATCH_DELAY 0,05 с плюс половина
RTT, что заметно меньше T = 1 с. Дочитывание едет в том же сообщении, что и ответ
на read, поэтому отдельного сообщения в канале нет и уведомление не стоит в
очереди за предвыборкой.

Интерфейс (его вызывает раннер, менять сигнатуры нельзя).
Client(env, config)              env.now(), env.send(bytes), env.set_timer(delay, key), env.reply(op_id, result)
on_start()                       сессия началась, агент еще думает над первым шагом
on_op(op_id, op)                 операция агента, ответить env.reply(op_id, result) сейчас или позже
on_message(data)                 пришло сообщение от сервера
on_timer(key)                    сработал таймер
"""

import bisect
import json
import struct
import zlib

MUTATIONS = ("create", "write", "truncate", "mkdir", "unlink", "rename")
TYPES = {"d": "dir", "f": "file", "l": "link"}
PF_MAX_FILE = 65536  # файл крупнее не дочитывается
PF_BUDGET = 40960  # бюджет дочитывания, байт: 0,46 с на худшем профиле 88 КБ/с
PF_MIN_BUDGET = 8192  # ниже этого дочитывание не окупает накладных расходов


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
        # путь -> полное содержимое, снятое дочитыванием
        self.contents = {}
        # сколько дочитанных байт реально прочитал агент и сколько было послано
        self.pf_sent = 0
        self.pf_used = 0
        self.budget = PF_BUDGET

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
        """Отказ по типу локально, содержимое из дочитанного, иначе None (идем на сервер)."""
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
        if len(data) != node[1]:
            # размер разошелся с зеркалом: дочитанное не соответствует текущей версии
            self.contents.pop(path, None)
            return None
        off = int(op.get("offset", 0))
        size = int(op.get("size", 0))
        self.pf_used += min(len(data), size)
        return {"ok": True, "has_data": True, "data": data[off : off + size]}

    def _read_hint(self, op):
        """Бюджет дочитывания, если этот read закрывает файл и есть следующие соседи."""
        if self.budget < PF_MIN_BUDGET:
            return None
        parts = split_path(op.get("path"))
        if not parts:
            return None
        p = "/".join(parts)
        node = self.nodes.get(p)
        if node is None or node[0] != "f":
            return None
        size = node[1]
        if size <= 0 or size > PF_MAX_FILE:
            return None
        if int(op.get("offset", 0)) + int(op.get("size", 0)) < size:
            return None
        s = self.kids.get(parent_of(p))
        if not s:
            return None
        names = sorted(s)
        if bisect.bisect_right(names, name_of(p)) >= len(names):
            return None
        return [PF_MAX_FILE, self.budget]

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
        elif kind in MUTATIONS and self.read_only:
            bad = split_path(op.get("path")) is None
            if kind == "rename":
                bad = bad or split_path(op.get("dst")) is None
            self.env.reply(op_id, {"ok": False, "error": "EACCES" if bad else "EROFS"})
            return
        req = self.next_req
        self.next_req += 1
        self.waiting[req] = (op_id, op)
        header = {k: v for k, v in op.items() if k != "data"}
        if kind == "read":
            hint = self._read_hint(op)
            if hint is not None:
                header["pf"] = hint
        header["req"] = req
        self.env.send(pack(header, op.get("data", b"")))

    def on_message(self, data):
        header, payload = unpack(data)
        if header.get("ntf"):
            self._drop(header["p"])
            return
        req = header.pop("req")
        if header.get("snap"):
            if req == self.want:
                self._load(payload)
            return
        op_id, op = self.waiting.pop(req)
        has_data = header.pop("has_data", False)
        kind = op["op"]
        if has_data:
            dlen = header.pop("dlen", None)
            if kind == "read" and isinstance(dlen, int) and 0 <= dlen <= len(payload):
                main = self._unpacked(payload, 0, dlen)
                if main is None:
                    header["data"] = payload
                else:
                    body, at = main
                    header["data"] = body
                    self._absorb_read(op.get("path"), payload, at)
            else:
                header["data"] = payload
        if header.get("ok"):
            if kind in MUTATIONS:
                self._apply(op)
            elif kind == "stat":
                self._learn_stat(op.get("path"), header)
            elif kind == "listdir":
                self._learn_dir(op.get("path"), header.get("entries") or ())
        self.env.reply(op_id, header)

    def on_timer(self, key):
        pass

    # дочитывание

    def _unpacked(self, payload, at, limit):
        """Блок: байт флага, четырехбайтовая длина, блок. Возвращает (блок, новый at)."""
        if at + 5 > limit or at + 5 > len(payload):
            return None
        flag = payload[at]
        n = struct.unpack(">I", payload[at + 1 : at + 5])[0]
        at += 5
        if at + n > len(payload):
            return None
        if flag == 1:
            try:
                return zlib.decompress(payload[at : at + n]), at + n
            except Exception:
                return None
        return payload[at : at + n], at + n

    def _absorb_read(self, path, payload, at):
        """Хвост payload после at это сжатые или исходные блоки следующих соседей."""
        parts = split_path(path)
        if not parts:
            return
        base = parent_of("/".join(parts))
        while at < len(payload):
            got = self._unpacked(payload, at, len(payload))
            if got is None:
                return
            blob, at = got
            if at + 2 > len(payload):
                return
            ln = struct.unpack(">H", payload[at : at + 2])[0]
            at += 2
            if at + ln > len(payload):
                return
            name = payload[at : at + ln].decode()
            at += ln
            child = name if not base else base + "/" + name
            self.contents[child] = blob
            self.nodes[child] = ("f", len(blob))
            self.dirty.discard(child)
            s = self.kids.get(base)
            if s is not None:
                s.add(name)
            self.pf_sent += len(blob)

    # поддержка зеркала

    def _drop(self, p):
        """Путь и его потомки становятся неизвестными, список детей родителя требует перечитывания."""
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
        if kind == "create":
            nodes[p] = ("f", 0)
            dirty.discard(p)
            self.contents.pop(p, None)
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
            self.contents.pop(p, None)
        elif kind == "truncate":
            if p in nodes and p not in dirty:
                nodes[p] = ("f", int(op["size"]))
            self.contents.pop(p, None)
        elif kind == "mkdir":
            nodes[p] = ("d", 0)
            kids[p] = set()
            dirty.discard(p)
            self.stale.discard(p)
            self.contents.pop(p, None)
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
                self.contents.pop(p, None)
                self.contents.pop(dst, None)
                s = kids.get(par)
                if s is not None:
                    s.discard(name)
                s = kids.get(dpar)
                if s is not None:
                    s.add(name_of(dst))
            else:
                self._drop(p)
                self._drop(dst)
