"""Предел памяти на прочитанные файлы, ключ mount --cache-mb.

Сначала сам буфер, потом мост по настоящему TCP с маленьким пределом. Ответы
должны совпадать с диском, а буфер не должен расти выше предела плюс текущий файл.

uv run --with pytest pytest skill/tests -q
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ar02mount.cache import BoundedPrefixes  # noqa: E402
from ar02mount.realfs import wait_until  # noqa: E402
from ar02mount.session import Bridge, ServeSession  # noqa: E402
from test_loopback import PROTO, make_tree, read_all, walk  # noqa: E402


def test_accounting_follows_in_place_growth():
    buf = BoundedPrefixes(100)
    buf["a"] = bytearray(b"x" * 10)
    buf.get("a").extend(b"y" * 30)
    buf["b"] = b"z" * 20
    assert buf.stats()["cache_bytes"] == 60
    buf["c"] = b"w" * 50
    # a дольше всех не читали, он и уходит
    assert "a" not in buf and "b" in buf and "c" in buf
    assert buf.stats()["cache_bytes"] == 70


def test_current_file_is_kept_even_if_bigger_than_limit():
    buf = BoundedPrefixes(10)
    buf["small"] = b"s" * 5
    buf["huge"] = b"h" * 50
    assert "huge" in buf and "small" not in buf
    assert buf.get("huge") == b"h" * 50


def test_random_ops_keep_exact_total():
    rng = random.Random(7)
    buf = BoundedPrefixes(500)
    for _ in range(5000):
        key = f"f{rng.randrange(20)}"
        r = rng.random()
        if r < 0.4:
            buf[key] = bytearray(rng.randbytes(rng.randrange(0, 120)))
        elif r < 0.8:
            v = buf.get(key)
            if v is not None and isinstance(v, bytearray):
                v.extend(rng.randbytes(rng.randrange(0, 60)))
        else:
            buf.pop(key, None)
        buf._sync()
        assert buf.total == sum(len(v) for v in buf.data.values())
        # сверх предела может быть только текущий файл, его дописали на месте
        current = len(buf.data[buf.last]) if buf.last in buf.data else 0
        assert buf.total <= 500 + current


@pytest.mark.skipif(PROTO not in ("s24", "s24wb"), reason="буфер префиксов есть только у S24")
def test_bridge_with_small_cache_matches_disk(tmp_path):
    root = tmp_path / "user"
    root.mkdir()
    make_tree(root)
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, read_only=False, watcher="poll", token=b"secret")
    server.start_background()
    limit = 64 * 1024
    bridge = Bridge(server.address, PROTO, token=b"secret", cache_bytes=limit)
    try:
        assert bridge.wait_ready(10)
        files = sorted(walk(bridge))
        biggest = max((root / f).stat().st_size for f in files)
        for _ in range(2):
            for f in files:
                assert read_all(bridge, f) == (root / f).read_bytes(), f
                assert bridge.stats()["cache_bytes"] <= limit + biggest
        st = bridge.stats()
        assert st["evictions"] > 0
        # последним читали малый файл, большой лог уже вытеснен
        assert st["cache_bytes"] <= limit
        # правка пользователя после вытеснения видна как обычно
        (root / files[0]).write_text("changed\n")
        assert wait_until(lambda: read_all(bridge, files[0]) == b"changed\n", 3)
    finally:
        bridge.close()
        server.stop()
