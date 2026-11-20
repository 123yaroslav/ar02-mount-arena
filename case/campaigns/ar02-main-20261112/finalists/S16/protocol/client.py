"""Клиент протокола монтирования. Кэш метаданных, слитая предвыборка, конвейер.

Слияние S10 (конвейер с измеряемой ценой байта) и S13 (слитая предвыборка по
признаку обхода). Основа это S10: кэш метаданных с корнем, буфер префиксов,
`_retry()` (инвалидация не теряет ожидающие операции), измеряемая цена сообщения и
байта, дочитывание файла, отрицательные ответы локально.

Что взято из S13 и почему.

1. Предвыборка едет в том же сообщении, что и основной запрос. В S10 она уходила
   отдельным `batch` сразу после запроса, который ее вызвал. Это лишнее сообщение на
   каждую группу: на `grep` выходило 354-417 сообщений вниз против 100 у S13, и
   каждое платило `rtt/2 + jitter`, а разбор заголовка стоил процессора. Здесь
   дополнительные диапазоны складываются в тот же `batch`, основное чтение идет
   первым элементом, и агент получает свой кусок из общего ответа. Сервер не менялся:
   это тот же `batch` с большим числом элементов.
2. Потолок числа диапазонов 128 вместо 64. У S13 это подтверждено: упор в число
   диапазонов, а не в байты, потому что файлы мелкие.
3. Снят порог MIN_F. В S10 пакет не собирался, пока измеренная плата за сообщение
   меньше 0.015 с. При RTT 1 мс она около 0.0015 с, поэтому на быстрой сети
   пакетирование выключалось целиком, и `grep` шел по одному сообщению на файл:
   1382 сообщения, 2.1 с чистых round-trip и 0.73 с процессора против 0.34 у S13.
   Порог заменен на честную проверку доходности: пакет выгоден, если ожидаемая
   экономия перекрывает ожидаемую цену лишних байт с запасом SAFETY.

Почему это корректно. Буфер это копия префикса файла, прочитанная сервером в момент
t_p <= t0. Если путь между t_p и t0 не менялся, эта версия последняя, ее интервал
тянется до бесконечности и пересекает окно [t0 - T, t1]. Если путь менялся, то либо
это своя запись агента (буфер сбрасывается и поколение пути растет при отправке
мутации), либо правка пользователя, о которой сервер сообщает за
WATCH_DELAY + rtt/2 + jitter <= 0.15 с. Правка в момент t_e < t0 < t_e + 0.15
оставляет в буфере версию с интервалом [.., t_e], а окно начинается с
t0 - T <= t_e + 0.15 - 1 < t_e, поэтому версия в окно попадает. Данные, запрошенные
в старом поколении пути, в буфер не попадают, поэтому байты двух версий не
смешиваются.

Инвалидация не теряет ожидающие операции. Это главное свойство, которого не было у
S03-S05 (они прошли 384 примера train и получили 0.0 на public). Операция, чьи байты
уже запрошены, лежит в `self.pending`, а не в структуре буфера. После каждого ответа
и каждой инвалидации `_retry()` проходит по `pending` и либо отвечает из буфера, либо
переотправляет запрос. Буфер можно выбросить в любой момент: операция от этого не
теряется, она просто едет заново.

Размер файла сервер сообщает в каждом элементе пакета, и это принципиально. Без него
префикс, прочитанный уже после правки, выглядел бы полным файлом старого размера и
дал бы срез, не совпадающий ни с одной версией.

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

READS = {"stat", "listdir", "read"}
MUTATIONS = {"create", "write", "truncate", "mkdir", "unlink", "rename"}
UNKNOWN = object()

CHUNK = 128 * 1024
FLAG_Z = 1 << 31  # старший бит длины заголовка: полезная нагрузка сжата
LEVEL = 6  # 94 МБ/с на тексте и 5.2x против 3.6x у level 1
MIN_SIZE = 512  # мельче заголовок сжатия дороже выигрыша
SAMPLE = 2048  # проба сжимаемости
MIN_SAVE = 12  # процентов экономии, иначе payload идет сырым
BINARY_EXT = frozenset(
    (
        ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".woff2", ".ttf", ".jar",
        ".zip", ".gz", ".pdf", ".bin", ".so", ".class", ".pyc", ".wasm",
    )
)
MAX_PREFETCH_FILE = 1024 * 1024  # крупные файлы идут дочитыванием, не пакетом
MAX_BATCH_ITEMS = 128  # потолок диапазонов в одном сообщении (из S13)
MAX_BATCH_BYTES = 8 * 1024 * 1024
MAX_WAIT = 30.0  # предел предсказанного ожидания одной операции, с (OP_TIMEOUT = 120)
SEQUENTIAL_P = 0.97  # продолжение последовательного чтения почти наверняка будет
SAFETY = 0.25
PRIOR_HIT = 0.75
FIRST_READ_PREFETCH = 1
CONFIRM = 2  # сколько переходов подряд подтверждает обход дерева (из S13)


def pack(header: dict, payload: bytes = b"") -> bytes:
    h = json.dumps(header, separators=(",", ":")).encode()
    return struct.pack(">I", len(h)) + h + payload


def unpack(data: bytes) -> tuple[dict, bytes]:
    """Разбор рамки. Старший бит длины заголовка означает сжатый payload."""
    n = struct.unpack(">I", data[:4])[0]
    compressed = n & FLAG_Z
    n &= 0x7FFFFFFF
    header = json.loads(data[4 : 4 + n])
    payload = data[4 + n :]
    if compressed:
        payload = zlib.decompress(payload)
    return header, payload


def shrink(data: bytes, hint: dict, key):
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
    packed = zlib.compress(data, LEVEL)
    if len(packed) * 100 > len(data) * (100 - MIN_SAVE):
        hint[key] = False
        return None
    hint[key] = True
    return packed


def norm(path):
    """Нормализация пути как в fs.split_path. None означает выход за корень."""
    if not isinstance(path, str) or path.startswith("/") or "\x00" in path:
        return None
    parts = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def base_of(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def join(directory: str, name: str) -> str:
    return f"{directory}/{name}" if directory else name


class Client:
    def __init__(self, env, config):
        self.env = env
        self.config = config
        self.read_only = bool(config.get("read_only"))
        self.next_req = 1
        self.open = set()  # отправленные и еще не отвеченные запросы
        self.waiting = {}  # req -> op_id
        self.ops = {}  # op_id -> op
        # meta: путь -> ("d",) | ("f", size) | ("l",)
        self.meta = {}
        # kids: каталог -> {имя: (kind, size)}. Каталог, которого тут нет, неизвестен.
        self.kids = {}
        # pre: путь -> непрерывный префикс файла с нулевого смещения
        self.pre = {}
        # gen: путь -> поколение. Растет при инвалидации и при своей мутации.
        self.gen = {}
        self.wanted = set()  # (путь, смещение), запрошенные и еще не пришедшие
        self.inflight = {}  # req -> [(path, off, size, gen)]
        self.marks = {}  # req -> (t_send, open_at_send)
        self.pending = []  # [(op_id, path, off, size)] ждут уже запрошенных байт
        self.dir_reads = {}  # каталог -> сколько малых чтений файлов в нем было
        self.seq = {}  # путь -> (смещение последнего чтения, сколько подряд)
        # Модель цены: f плата за сообщение, slope цена байта. Нижняя огибающая.
        self.f_est = None
        self.f_small = None
        self.f_all = None
        self.slope_est = None
        self.big = []  # (bytes, elapsed) крупных ответов
        self.model = None
        # Статистика попаданий предвыборки: общая и по каталогам.
        self.hit_bytes = 0
        self.miss_bytes = 0
        self.dh = {}  # каталог -> [предвыбрано байт, прочитано байт]
        self.cur_dir = None  # каталог, в котором агент читает сейчас
        self.pf = {}  # путь -> [сколько предвыбрано, прочитан ли]
        # prev: файл, который агент читал с начала последним.
        # run: сколько переходов подряд было «следующий файл в порядке обхода».
        self.prev = None
        self.run = 0
        self.hello_req = None
        self.ready = False

    # --- транспорт -------------------------------------------------------
    def _emit(self, header: dict, payload: bytes = b"") -> int:
        req = self.next_req
        self.next_req += 1
        header = dict(header)
        header["req"] = req
        self.marks[req] = (self.env.now(), len(self.open))
        self.env.send(pack(header, payload))
        self.open.add(req)
        return req

    def _send_batch(self, items) -> int:
        req = self._emit({"op": "batch", "items": [[p, o, s] for p, o, s in items]})
        self.inflight[req] = [(p, o, s, self.gen.get(p, 0)) for p, o, s in items]
        for p, o, _s in items:
            self.wanted.add((p, o))
        return req

    def on_start(self):
        self.hello_req = self._emit({"op": "hello"})

    # --- состояние метаданных -------------------------------------------
    def _load_snapshot(self, entries) -> None:
        self.meta = {}
        self.kids = {"": {}}
        self.ready = True
        for path, kind, size in entries:
            if kind == "d":
                self.meta[path] = ("d",)
                self.kids.setdefault(path, {})
            elif kind == "l":
                self.meta[path] = ("l",)
            else:
                self.meta[path] = ("f", size)
            bucket = self.kids.get(parent_of(path))
            if bucket is not None:
                bucket[base_of(path)] = (kind, size)
        # Корень монтирования существует всегда и является каталогом. В снимке его
        # нет, потому что снимок перечисляет содержимое.
        self.meta[""] = ("d",)

    def _listing(self, directory: str):
        return self.kids.get(directory, UNKNOWN)

    def _forget_meta(self, path: str) -> None:
        self.meta.pop(path, None)
        self.kids.pop(path, None)

    def _settle_dir(self, directory: str) -> None:
        """Агент ушел из каталога: непрочитанное считаем промахом.

        Без этого p завышена: предвыбранные, но не прочитанные файлы никогда не
        попадают в статистику, и клиент продолжает предвыбирать все больше.
        """
        for path in [p for p in self.pf if parent_of(p) == directory]:
            self._settle(path)

    def _settle(self, path: str) -> None:
        rec = self.pf.pop(path, None)
        if rec is None:
            return
        n, used = rec
        bucket = self.dh.setdefault(parent_of(path), [0, 0])
        if used:
            self.hit_bytes += n
            bucket[1] += n
        else:
            self.miss_bytes += n
        bucket[0] += n

    def _invalidate(self, path: str) -> None:
        """Путь мог измениться: забыть метаданные, буфер и списки его и родителя."""
        self._forget_meta(path)
        self.pre.pop(path, None)
        self.seq.pop(path, None)
        self._settle(path)
        self.gen[path] = self.gen.get(path, 0) + 1
        bucket = self.kids.get(parent_of(path))
        if bucket is not None:
            bucket.pop(base_of(path), None)
        if path:
            self.kids.pop(parent_of(path), None)
        # порядок обхода мог измениться: прежнее чтение больше не опора
        self.prev = None
        self.run = 0

    def _certainly_absent(self, path: str) -> bool:
        if not path or not self.ready:
            return False
        bucket = self._listing(parent_of(path))
        return bucket is not UNKNOWN and base_of(path) not in bucket

    # --- модель цены ------------------------------------------------------
    def _observe(self, req: int, arrived: float, nbytes: int) -> None:
        """Нижняя огибающая вместо регрессии.

        Очередь направления одна, поэтому любое ожидание канала только добавляет
        время. Значит истинная цена это минимум по наблюдениям, а не среднее:
        среднее завышено пакетами, которые еще передавались. Плату за сообщение
        берем по мелким ответам (stat, listdir), цену байта по крупным.
        """
        mark = self.marks.pop(req, None)
        if mark is None or nbytes <= 0:
            return
        t_send, _open_at_send = mark
        elapsed = arrived - t_send
        if elapsed <= 0:
            return
        if nbytes <= 8192:
            if self.f_small is None or elapsed < self.f_small:
                self.f_small = elapsed
        else:
            self.big.append((nbytes, elapsed))
            if len(self.big) > 24:
                del self.big[0]
        if self.f_all is None or elapsed < self.f_all:
            self.f_all = elapsed
        # Плата за сообщение: минимум по мелким ответам. Если мелких не было
        # (big_file начинает сразу с чтения), берем минимум по всем: он занижен,
        # а занижение только уменьшает пакетирование, то есть безопасно.
        self.f_est = self.f_small if self.f_small is not None else self.f_all
        if self.f_est is not None and self.big:
            cands = [(e - self.f_est) / n for n, e in self.big if e > self.f_est]
            if cands:
                self.slope_est = min(cands)
            self.model = (self.f_est, self.slope_est) if self.slope_est else None

    def _hit_rate(self) -> float:
        p = (self.hit_bytes + PRIOR_HIT) / (self.hit_bytes + self.miss_bytes + 1.0)
        return min(0.97, max(0.2, p))

    def _dir_hit_rate(self, directory: str) -> float:
        """Оценка доли файлов каталога, которые агент прочтет.

        Берется измеренная доля по этому каталогу, а до первых замеров общая.
        Доля считается по байтам и закрывается, когда агент уходит из каталога,
        поэтому предвыбранное и не прочитанное попадает в промахи и p падает.
        """
        rec = self.dh.get(directory)
        if rec is None or rec[0] == 0:
            return self._hit_rate()
        return min(0.97, max(0.05, (rec[1] + 0.3) / (rec[0] + 1.0)))

    def _add_ok(self, nbytes: int, p: float) -> bool:
        """Стоит ли добавить в пакет еще один диапазон на nbytes байт.

        Добавление экономит одно сообщение f с вероятностью p (агент прочитает
        этот диапазон) и тратит nbytes/B канала с вероятностью 1-p. Ожидаемый
        выигрыш p*f должен перекрыть ожидаемую цену (1-p)*nbytes/B с запасом SAFETY.

        Порога MIN_F здесь нет намеренно. При RTT 1 мс f около 0.0015 с, и старый
        порог 0.015 выключал пакетирование целиком: 1382 сообщения на grep, 2.1 с
        чистых round-trip и лишний процессор на разбор заголовков. Экономия
        (count-1)*f при этом реальна, поэтому решает только сравнение с ценой байт.
        """
        if self.model is None:
            return False
        f, slope = self.model
        if slope <= 0 or f <= 0:
            return False
        p = min(0.99, max(0.01, p))
        return p * f > SAFETY * (1.0 - p) * nbytes * slope

    def _max_bytes(self, p: float, count: int) -> int:
        """Сколько байт можно набрать в пакет из count чтений при доле попаданий p."""
        if self.model is None or count < 2:
            return 0
        f, slope = self.model
        if slope <= 0 or f <= 0:
            return 0
        room = MAX_WAIT - f
        if room <= 0:
            return 0
        by_gain = (count - 1) * f / (SAFETY * count * max(1e-9, 1.0 - p) * slope)
        return int(min(MAX_BATCH_BYTES, room / slope, by_gain))

    # --- буфер префиксов -------------------------------------------------
    def _cover(self, path: str, off: int, size: int):
        """Ответ на read из буфера или None, если нужных байт нет."""
        entry = self.meta.get(path)
        if entry is None or entry[0] != "f":
            return None
        if entry[1] == 0:
            # Пустой файл: любой срез пуст, и размер подтвержден текущей версией.
            return b""
        pre = self.pre.get(path)
        if pre is None:
            return None
        if len(pre) >= entry[1]:
            # В буфере весь файл: срез совпадает с ответом сервера, в том числе за EOF.
            return pre[: entry[1]][off : off + size]
        if off >= 0 and off + size <= len(pre):
            return pre[off : off + size]
        return None

    def _set_size(self, path: str, size: int) -> None:
        """Размер из ответа сервера: это версия, которую он реально видел."""
        entry = self.meta.get(path)
        if entry is None or entry[0] != "f" or entry[1] == size:
            return
        self.meta[path] = ("f", size)
        bucket = self.kids.get(parent_of(path))
        if bucket is not None:
            name = base_of(path)
            if name in bucket:
                bucket[name] = ("f", size)
        self.pre.pop(path, None)
        self._settle(path)

    def _store(self, path: str, off: int, data: bytes, size: int) -> None:
        """Кладем кусок в буфер. size это размер файла на момент чтения сервером."""
        entry = self.meta.get(path)
        if entry is None or entry[0] != "f":
            return
        if size >= 0 and size != entry[1]:
            self._set_size(path, size)
        entry = self.meta.get(path)
        if entry is None or entry[0] != "f":
            return
        pre = self.pre.get(path)
        if off == 0:
            if pre is None or len(data) >= len(pre):
                self.pre[path] = data
                if data:
                    rec = self.pf.get(path)
                    self.pf[path] = [len(data), bool(rec and rec[1])]
        elif pre is not None and off == len(pre) and size == entry[1]:
            self.pre[path] = pre + data
            rec = self.pf.get(path)
            if rec is not None:
                rec[0] = len(self.pre[path])

    def _inflight_covers(self, path: str, off: int, size: int) -> bool:
        entry = self.meta.get(path)
        fsize = entry[1] if entry is not None and entry[0] == "f" else -1
        for items in self.inflight.values():
            for p, o, s, _g in items:
                if p != path:
                    continue
                if o == 0 and (off + size <= s or (fsize >= 0 and s >= fsize)):
                    return True
                if o == off and size <= s:
                    return True
        return False

    # --- локальные ответы ------------------------------------------------
    def _through_link(self, path: str) -> bool:
        cur = ""
        for part in (path.split("/")[:-1] if path else []):
            cur = part if not cur else cur + "/" + part
            if self.meta.get(cur) == ("l",):
                return True
        return False

    def _local(self, op: dict):
        """Локальный ответ на чтение или None, если нужен сервер."""
        path = norm(op.get("path"))
        if path is None:
            return {"ok": False, "error": "EACCES"}
        if self._through_link(path):
            return {"ok": False, "error": "EACCES"}
        kind = op["op"]
        entry = self.meta.get(path)
        if kind == "stat":
            if entry is None:
                if self._certainly_absent(path):
                    return {"ok": False, "error": "ENOENT"}
                return None
            if entry[0] == "l":
                return {"ok": False, "error": "EACCES"}
            if entry[0] == "d":
                return {"ok": True, "type": "dir", "size": 0}
            return {"ok": True, "type": "file", "size": entry[1]}
        if kind == "listdir":
            if entry is None:
                if self._certainly_absent(path):
                    return {"ok": False, "error": "ENOENT"}
                return None
            if entry[0] == "l":
                return {"ok": False, "error": "EACCES"}
            if entry[0] == "f":
                return {"ok": False, "error": "ENOTDIR"}
            bucket = self._listing(path)
            if bucket is UNKNOWN:
                return None
            return {"ok": True, "entries": sorted(bucket)}
        return None

    def _local_mutation(self, op: dict):
        """Отрицательные ответы, не зависящие от текущего состояния папки."""
        if norm(op.get("path")) is None:
            return {"ok": False, "error": "EACCES"}
        if op["op"] == "rename" and norm(op.get("dst")) is None:
            return {"ok": False, "error": "EACCES"}
        if self.read_only:
            return {"ok": False, "error": "EROFS"}
        return None

    # --- план предвыборки -------------------------------------------------
    def _text_like(self, path: str) -> bool:
        base = base_of(path)
        dot = base.rfind(".")
        if dot <= 0:
            return True
        return base[dot:].lower() not in BINARY_EXT

    def _walk_after(self, path: str, limit: int = 256):
        """Файлы в порядке сортированного обхода в глубину сразу после path.

        Это признак обхода дерева из S13: `find` и `rg` идут по каталогам в
        сортированном порядке и внутри каталога тоже. Имена сравниваются вместе с
        каталогами, поэтому случайное совпадение почти невозможно.
        """
        out = []
        parts = path.split("/")
        stack = []
        for i in range(len(parts) - 1, -1, -1):
            parent = "/".join(parts[:i])
            base = parts[i]
            bucket = self.kids.get(parent)
            if bucket is None:
                continue
            names = sorted(bucket)
            if base not in names:
                continue
            for name in names[names.index(base) + 1 :]:
                stack.append(join(parent, name))
        seen = 0
        while stack and seen < 8192 and len(out) < limit:
            q = stack.pop(0)
            seen += 1
            if self.meta.get(q) == ("d",):
                for name in sorted(self.kids.get(q, {})):
                    stack.insert(0, join(q, name))
            elif self._size(q) is not None:
                out.append(q)
        return out

    def _size(self, path: str):
        entry = self.meta.get(path)
        return entry[1] if entry is not None and entry[0] == "f" else None

    def _in_order(self, path: str) -> bool:
        """Правда ли, что path это следующий читаемый файл обхода после предыдущего."""
        if self.prev is None or self.prev == path:
            return False
        for q in self._walk_after(self.prev):
            if self._readable(q):
                return q == path
        return False

    def _readable(self, path: str) -> bool:
        """Файл, который агент может прочитать целиком одним куском."""
        sz = self._size(path)
        return sz is not None and 0 < sz <= MAX_PREFETCH_FILE and self._text_like(path)

    def _note_read(self, path: str) -> None:
        """Обновить серию подтвержденных переходов обхода при чтении файла с начала."""
        if self._in_order(path):
            self.run += 1
        else:
            self.run = 0
        self.prev = path

    def _plan(self, path: str, off: int, size: int):
        """Дополнительные диапазоны к текущему чтению, в порядке приоритета.

        Пустой список означает «не предвыбирать». Все диапазоны едут в том же
        сообщении, что и основное чтение (механизм S13), поэтому лишнего RTT нет,
        а плата это байты, которые агент может не прочитать.
        """
        extra = []
        if self.model is None:
            return extra
        seen = {(path, off)}
        entry = self.meta.get(path)
        fsize = entry[1] if entry is not None and entry[0] == "f" else -1

        # 1. Остаток текущего файла. Только если агент запросил полный кусок:
        #    неполный кусок это head или tail, за которым не следует продолжение.
        if size == CHUNK and fsize > off + size:
            _last, run = self.seq.get(path, (-1, 0))
            p = SEQUENTIAL_P if run >= 1 else 0.9
            cap = self._max_bytes(p, MAX_BATCH_ITEMS)
            o = off + size
            while o < fsize and len(extra) < MAX_BATCH_ITEMS and cap > 0:
                n = min(CHUNK, fsize - o)
                if not self._add_ok(n, p):
                    break
                if (path, o) not in self.wanted:
                    extra.append((path, o, n))
                    seen.add((path, o))
                    cap -= n
                o += n

        # 2. Следующие файлы обхода дерева (признак S13). Включается, только если
        #    агент уже дважды подряд пошел ровно на следующий читаемый файл DFS.
        #    Это точный признак `find`/`rg`: в small_reads он не срабатывает.
        if self.run >= CONFIRM:
            p = 0.97
            for q in self._walk_after(path, limit=MAX_BATCH_ITEMS * 2):
                if len(extra) >= MAX_BATCH_ITEMS:
                    break
                if not self._readable(q) or (q, 0) in seen or (q, 0) in self.wanted:
                    continue
                if self._cover(q, 0, self._size(q)) is not None:
                    continue
                if not self._add_ok(self._size(q), p):
                    break
                extra.append((q, 0, self._size(q)))
                seen.add((q, 0))

        # 3. Соседние текстовые файлы каталога. Порядок сортированный: так же, как
        #    агент обходит каталог в grep, small_reads и run_tests. Остается как
        #    запасной признак: он не требует подтверждения обхода и работает в
        #    пределах одного каталога.
        directory = parent_of(path)
        bucket = self.kids.get(directory)
        if bucket is not None:
            seen_dir = self.dir_reads.get(directory, 0) + 1
            if seen_dir >= FIRST_READ_PREFETCH:
                p = self._dir_hit_rate(directory)
                for name in sorted(bucket):
                    if len(extra) >= MAX_BATCH_ITEMS:
                        break
                    kind, sz = bucket[name]
                    if kind != "f" or sz <= 0 or sz > MAX_PREFETCH_FILE:
                        continue
                    q = join(directory, name)
                    if q == path or not self._text_like(q):
                        continue
                    if (q, 0) in self.wanted or (q, 0) in seen:
                        continue
                    if self._cover(q, 0, sz) is not None:
                        continue
                    if not self._add_ok(sz, p):
                        break
                    extra.append((q, 0, sz))
                    seen.add((q, 0))
        return extra

    # --- операции --------------------------------------------------------
    def on_op(self, op_id, op):
        kind = op["op"]
        if kind in READS:
            result = self._local(op)
            if result is not None:
                self.env.reply(op_id, result)
                return
            if kind == "read":
                self._read_op(op_id, op)
                return
        elif kind in MUTATIONS:
            result = self._local_mutation(op)
            if result is not None:
                self.env.reply(op_id, result)
                return
            self._drop_own(op)
        elif kind == "flush":
            # Записи синхронные: к этому моменту сервер уже согласован.
            for path in list(self.pf):
                self._settle(path)
            self.env.reply(op_id, {"ok": True})
            return
        header = {k: v for k, v in op.items() if k != "data"}
        header["op"] = kind
        req = self._emit(header, op.get("data", b""))
        self.waiting[req] = op_id
        self.ops[op_id] = op

    def _drop_own(self, op: dict) -> None:
        """Своя мутация: старые байты пути больше нельзя отдавать."""
        path = norm(op.get("path"))
        if path is not None:
            self.gen[path] = self.gen.get(path, 0) + 1
            self.pre.pop(path, None)
            self.seq.pop(path, None)
            self._settle(path)
        if op["op"] == "rename":
            dst = norm(op.get("dst"))
            if dst is not None:
                self.gen[dst] = self.gen.get(dst, 0) + 1
                self.pre.pop(dst, None)
                self.seq.pop(dst, None)
                self._settle(dst)

    def _read_op(self, op_id, op) -> None:
        path = norm(op.get("path"))
        off = int(op.get("offset", 0))
        size = int(op.get("size", 0))
        if path is None:
            self.env.reply(op_id, {"ok": False, "error": "EACCES"})
            return
        data = self._cover(path, off, size)
        if data is not None:
            rec = self.pf.get(path)
            if rec is not None:
                rec[1] = True
            self.env.reply(op_id, {"ok": True, "data": data})
            if off == 0:
                self._note_read(path)
            self._after_read(path, off, size, len(data))
            return
        if self._inflight_covers(path, off, size):
            # Байты уже запрошены: ждем ответ, не тратя второй round-trip.
            self.pending.append((op_id, path, off, size))
            return
        # Текущее чтение это подтвержденный переход обхода: учитываем его до плана,
        # иначе серия отстает на одно чтение и предвыборка включается позже.
        if off == 0:
            self._note_read(path)
        # План считается до отправки: предвыборка едет в том же сообщении,
        # первым элементом основное чтение, дальше дополнительные диапазоны.
        extra = self._plan(path, off, size)
        directory = parent_of(path)
        if self.cur_dir is not None and self.cur_dir != directory:
            # агент перешел в другой каталог: предвыборка прошлого закрыта
            self._settle_dir(self.cur_dir)
        self.cur_dir = directory
        self.dir_reads[directory] = self.dir_reads.get(directory, 0) + 1
        req = self._send_batch([(path, off, size)] + extra)
        self.waiting[req] = op_id
        self.ops[op_id] = op

    def _after_read(self, path: str, off: int, size: int, got: int) -> None:
        """Обновить серию последовательных чтений файла.

        Сама догрузка не отправляется: она попадет в план следующего чтения и
        уедет тем же сообщением. Отдельное сообщение здесь стоило бы лишний
        round-trip и вставало бы в очередь перед следующей операцией агента.
        """
        if size != CHUNK or got != CHUNK:
            self.seq.pop(path, None)
            return
        last, run = self.seq.get(path, (-1, 0))
        run = run + 1 if off == last + CHUNK else 1
        self.seq[path] = (off, run)

    def _retry(self) -> None:
        """Довести операции, чьи байты потерялись при инвалидации.

        Это свойство, которого не было у S03-S05: буфер можно выбросить в любой
        момент, операция из pending не теряется, она либо отвечается из нового
        буфера, либо едет заново.
        """
        for entry in list(self.pending):
            op_id, path, off, size = entry
            data = self._cover(path, off, size)
            if data is not None:
                self.pending.remove(entry)
                rec = self.pf.get(path)
                if rec is not None:
                    rec[1] = True
                self.env.reply(op_id, {"ok": True, "data": data})
                self._after_read(path, off, size, len(data))
            elif not self._inflight_covers(path, off, size):
                self.pending.remove(entry)
                req = self._send_batch([(path, off, size)])
                self.waiting[req] = op_id
                self.ops[op_id] = {"op": "read"}

    # --- сообщения -------------------------------------------------------
    def on_message(self, data):
        header, payload = unpack(data)
        req = header.pop("req", None)
        self.open.discard(req)
        if req == self.hello_req:
            self.marks.pop(req, None)
            if header.get("ok"):
                entries = header.get("entries")
                if entries is None and payload:
                    # Снимок пришел сжатым в теле, а не в заголовке.
                    entries = json.loads(payload)
                self._load_snapshot(entries or [])
            self.hello_req = None
            return
        if header.pop("op", None) == "inval":
            self.marks.pop(req, None)
            path = norm(header.get("path"))
            if path is not None:
                self._invalidate(path)
                # Инвалидация могла забрать байты у ожидающей операции.
                self._retry()
            return
        self._observe(req, self.env.now(), len(payload))
        if req in self.inflight:
            self._take_batch(req, header, payload)
            self._retry()
            return
        op_id = self.waiting.pop(req, None)
        if op_id is None:
            return
        op = self.ops.pop(op_id, None)
        if header.get("has_data", False):
            header["data"] = payload
        if op is not None and op["op"] in MUTATIONS and header.get("ok"):
            path = norm(op["path"])
            if path is not None:
                self._invalidate(path)
            if op["op"] == "rename":
                dst = norm(op.get("dst"))
                if dst is not None:
                    self._invalidate(dst)
        self.env.reply(op_id, header)

    def _take_batch(self, req, header, payload) -> None:
        items = self.inflight.pop(req)
        specs = header.get("items") or []
        cur = 0
        first = None
        for i, spec in enumerate(specs):
            if i >= len(items):
                break
            path, off, _size, gen = items[i]
            self.wanted.discard((path, off))
            err = None
            n = 0
            fsize = -1
            if len(spec) >= 3:
                n, fsize = int(spec[0]), int(spec[2])
            elif len(spec) == 2:
                err = spec[1]
            elif spec:
                n = int(spec[0])
            chunk = payload[cur : cur + n]
            cur += n
            if i == 0:
                first = (err, chunk)
            if err is None and self.gen.get(path, 0) == gen:
                self._store(path, off, chunk, fsize)
        op_id = self.waiting.pop(req, None)
        if op_id is None or first is None:
            return
        self.ops.pop(op_id, None)
        err, chunk = first
        if err is not None:
            self.env.reply(op_id, {"ok": False, "error": err})
            return
        self.env.reply(op_id, {"ok": True, "data": chunk})
        # _note_read уже вызван при отправке: серия обхода не должна считаться дважды.
        self._after_read(items[0][0], items[0][1], items[0][2], len(chunk))

    def on_timer(self, key):
        pass
