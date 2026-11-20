"""Предел памяти для буфера прочитанных файлов клиента S24.

Клиент S24 хранит префиксы файлов в словаре `pre` и ничего не вытесняет. grep по
монорепозиторию оставит в памяти песочницы гигабайты. Мост подменяет этот словарь
на BoundedPrefixes, код протокола из кампании не меняется.

Клиент обращается к буферу только через get, pop и запись по ключу. Префикс,
полученный через get, клиент может дописать на месте через bytearray.extend, поэтому
размер последней выданной записи перемеряется при следующем обращении. Вытесняется
файл, который дольше всех не читали. Текущий файл не вытесняется, даже если он один
больше предела. Промах после вытеснения просто уходит на сервер, поэтому ответы не
меняются, растет только трафик.
"""

from __future__ import annotations

from collections import OrderedDict


class BoundedPrefixes:
    def __init__(self, limit: int) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        self.limit = limit
        self.data: OrderedDict = OrderedDict()
        self.sizes: dict[str, int] = {}
        self.total = 0
        self.evictions = 0
        self.evicted_bytes = 0
        self.last: str | None = None

    def _sync(self) -> None:
        key = self.last
        if key is not None and key in self.data:
            n = len(self.data[key])
            self.total += n - self.sizes[key]
            self.sizes[key] = n

    def _shrink(self, keep: str) -> None:
        while self.total > self.limit and len(self.data) > 1:
            key = next(iter(self.data))
            if key == keep:
                self.data.move_to_end(key)
                continue
            n = self.sizes.pop(key)
            del self.data[key]
            self.total -= n
            self.evictions += 1
            self.evicted_bytes += n

    def get(self, key, default=None):
        self._sync()
        if key not in self.data:
            return default
        self.data.move_to_end(key)
        self.last = key
        self._shrink(key)
        return self.data[key]

    def __setitem__(self, key, value) -> None:
        self._sync()
        if key in self.data:
            self.total -= self.sizes[key]
        self.data[key] = value
        self.data.move_to_end(key)
        self.sizes[key] = len(value)
        self.total += len(value)
        self.last = key
        self._shrink(key)

    def pop(self, key, default=None):
        self._sync()
        if key not in self.data:
            return default
        self.total -= self.sizes.pop(key)
        if self.last == key:
            self.last = None
        return self.data.pop(key)

    def __contains__(self, key) -> bool:
        return key in self.data

    def __len__(self) -> int:
        return len(self.data)

    def stats(self) -> dict:
        self._sync()
        return {"cache_bytes": self.total, "cache_files": len(self.data), "cache_limit": self.limit,
                "evictions": self.evictions, "evicted_bytes": self.evicted_bytes}
