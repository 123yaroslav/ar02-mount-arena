"""Журнал отложенных записей на диске и сверка версии при досылке.

Проверяется следующее. Запись, которую s24wb уже подтвердил агенту, переживает падение
процесса mount и доходит до пользователя из файла журнала. Оборванная последняя строка
журнала отбрасывается, целые строки досылаются. Если за время обрыва человек поменял
файл, досылка его версию не трогает, а версия агента ложится рядом в файл конфликта.
Пути, которые человек не трогал, досылаются как обычно. У S24 запись синхронная, журнал
ей не нужен, агент получает EIO, а файл человека остается как был.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from test_reconnect import PROTO, Proxy, read  # noqa: E402

from ar02mount.journal import encode  # noqa: E402
from ar02mount.realfs import FSError, wait_until  # noqa: E402
from ar02mount.session import Bridge, ServeSession  # noqa: E402

TOKEN = b"secret"


@pytest.fixture()
def world(tmp_path):
    root = tmp_path / "user"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("v1\n")
    (root / "pkg" / "b.py").write_text("old\n")
    server = ServeSession(str(root), ("127.0.0.1", 0), PROTO, watcher="poll", token=TOKEN)
    server.start_background()
    proxy = Proxy(server.address)
    bridges: list[Bridge] = []

    def bridge(**kw) -> Bridge:
        b = Bridge(proxy.address, PROTO, token=TOKEN, timeout=kw.pop("timeout", 5), **kw)
        bridges.append(b)
        assert b.wait_ready(15)
        return b

    yield root, server, proxy, bridge, tmp_path / "sandbox" / "journal.jsonl"
    for b in bridges:
        if not b.closed.is_set():
            b.close()
    proxy.close()
    server.stop()


def crash(bridge: Bridge) -> None:
    """Процесс mount умер. Ничего не досылается, файл журнала остается как был."""
    bridge.closed.set()
    bridge.loop.stop()
    bridge.thread.join(5)
    if bridge.conn is not None:
        try:
            bridge.conn.sock.close()
        except OSError:
            pass
    if bridge.jfile is not None:
        bridge.jfile.f.close()  # flock уходит вместе с процессом


def write_async(bridge: Bridge, path: str, data: bytes) -> dict:
    """Запись, которая до сервера не доходит. У S24 ответа нет, у s24wb ok сразу."""
    result: dict = {}
    t = threading.Thread(target=lambda: result.update(
        bridge.call({"op": "write", "path": path, "offset": 0, "data": data})), daemon=True)
    t.start()
    t.join(2 if PROTO == "s24wb" else 0.5)
    return result


def test_journal_survives_mount_crash(world):
    root, _server, proxy, bridge, jpath = world
    b1 = bridge(journal=str(jpath))
    assert read(b1, "pkg/b.py") == b"old\n"
    proxy.blackhole = True  # запись уходит в никуда
    result = write_async(b1, "pkg/b.py", b"new\n")
    if PROTO == "s24wb":
        assert result.get("ok"), result
        assert '"op":"write"' in jpath.read_text(), "запись должна лечь в журнал до ответа агенту"
    crash(b1)
    proxy.up()
    b2 = bridge(journal=str(jpath))
    if PROTO == "s24wb":
        assert wait_until(lambda: (root / "pkg" / "b.py").read_bytes() == b"new\n", timeout=10, step=0.05)
        assert wait_until(lambda: jpath.stat().st_size == 0, timeout=10, step=0.05), "доставленное из журнала уходит"
        assert b2.stats()["replayed"] >= 1
    else:
        # синхронная запись не была подтверждена агенту, ее нет ни на диске, ни в журнале
        assert (root / "pkg" / "b.py").read_bytes() == b"old\n"
        assert jpath.stat().st_size == 0
    assert read(b2, "pkg/b.py") == (root / "pkg" / "b.py").read_bytes()


def test_torn_last_line_is_dropped(world):
    root, server, _proxy, bridge, jpath = world
    jpath.parent.mkdir(parents=True)
    good = encode({"op": "write", "path": "pkg/b.py", "offset": 0, "data": b"fixed\n",
                   "_base": [server.inst, server.useq], "_jid": 1})
    torn = '{"op":"write","path":"pkg/a.py","offset":0,"data_b64":"YnJv'
    jpath.write_text(good + "\n" + torn)
    b = bridge(journal=str(jpath))
    assert b.jfile.torn == 1
    assert wait_until(lambda: (root / "pkg" / "b.py").read_bytes() == b"fixed\n", timeout=10, step=0.05)
    assert (root / "pkg" / "a.py").read_bytes() == b"v1\n", "оборванная строка не должна дойти"
    assert wait_until(lambda: jpath.stat().st_size == 0, timeout=10, step=0.05)


def test_replay_keeps_user_edit_and_saves_agent_copy(world):
    root, _server, proxy, bridge, jpath = world
    b = bridge(journal=str(jpath))
    assert read(b, "pkg/a.py") == b"v1\n"
    assert read(b, "pkg/b.py") == b"old\n"
    proxy.blackhole = True
    ra = write_async(b, "pkg/a.py", b"agent-a\n")
    rb = write_async(b, "pkg/b.py", b"agent-b\n")
    proxy.down_seen(b)  # обрыв, переподключиться нельзя
    (root / "pkg" / "b.py").write_text("user\n")  # человек правит тот же файл
    time.sleep(0.8)  # watcher опросом раз в 0,2 с
    proxy.up()
    if PROTO == "s24wb":
        assert ra.get("ok") and rb.get("ok"), (ra, rb)
        assert wait_until(lambda: b.stats()["conflicts"] >= 1, timeout=15, step=0.05)
        assert wait_until(lambda: (root / "pkg" / "a.py").read_bytes() == b"agent-a\n", timeout=10, step=0.05), \
            "путь, который человек не трогал, досылается"
        copies = sorted((root / "pkg").glob("b.py.agent-conflict-*"))
        assert len(copies) == 1, copies
        assert copies[0].read_bytes() == b"agent-b\n"
        assert b.conflict_files == [f"pkg/{copies[0].name}"]
    else:
        assert wait_until(lambda: b.connected.is_set(), timeout=15, step=0.05)
        assert not list((root / "pkg").glob("*.agent-conflict-*"))
        assert b.stats()["conflicts"] == 0
    assert (root / "pkg" / "b.py").read_bytes() == b"user\n", "правка человека не должна затираться"
    assert wait_until(lambda: read(b, "pkg/b.py") == b"user\n", timeout=10, step=0.1)


def test_stalled_write_does_not_overwrite_user_edit(world):
    """Связь замерла на секунду без обрыва, как на conflict.sh под Linux.

    Запись агента ждет в TCP, человек тем временем правит тот же файл, потом запись
    доходит по старому соединению. Мост не переподключался, досылки не было, поэтому
    сверку делает сервер по base. Файл человека цел, версия агента лежит рядом.
    """
    root, server, proxy, bridge, _jpath = world
    b = bridge()
    assert read(b, "pkg/b.py") == b"old\n"
    # аренда свежая, иначе запись ждала бы pong и ушла бы уже с новым base
    assert wait_until(lambda: b.lease_until - b.loop.now() > 0.4, timeout=5, step=0.01)
    proxy.stalled = True
    result: dict = {}
    t = threading.Thread(target=lambda: result.update(
        b.call({"op": "write", "path": "pkg/b.py", "offset": 0, "data": b"agent-b\n"})), daemon=True)
    t.start()
    time.sleep(0.2)
    (root / "pkg" / "b.py").write_text("user\n")
    time.sleep(0.8)  # watcher опросом раз в 0,2 с
    assert b.connected.is_set(), "заминка короче SILENCE, мост не переподключается"
    proxy.stalled = False
    t.join(10)
    assert result.get("ok"), result
    assert wait_until(lambda: len(list((root / "pkg").glob("b.py.agent-conflict-*"))) == 1, timeout=10, step=0.05)
    copy = next((root / "pkg").glob("b.py.agent-conflict-*"))
    assert copy.read_bytes() == b"agent-b\n"
    assert (root / "pkg" / "b.py").read_bytes() == b"user\n", "правка человека не должна затираться"
    assert wait_until(lambda: b.stats()["conflicts"] >= 1, timeout=5, step=0.05)
    assert b.conflict_files == [f"pkg/{copy.name}"]
    # запись агента в файл не попала, ближайший fsync говорит об этом, следующий уже нет
    assert b.call({"op": "flush", "path": "pkg/b.py"}) == {"ok": False, "error": "EIO"}
    assert b.call({"op": "flush", "path": "pkg/b.py"}).get("ok")
    assert wait_until(lambda: read(b, "pkg/b.py") == b"user\n", timeout=10, step=0.1)
    # мост уже видел правку человека, дописывание идет в сам файл, а не в копию
    assert b.call({"op": "write", "path": "pkg/b.py", "offset": 5, "data": b"agent\n"}).get("ok")
    assert wait_until(lambda: (root / "pkg" / "b.py").read_bytes() == b"user\nagent\n", timeout=10, step=0.05)
    assert copy.read_bytes() == b"agent-b\n"
    time.sleep(0.6)  # watcher увидел копию, но правкой человека она не считается
    assert f"pkg/{copy.name}" not in server.last_user


def test_agent_dir_rename_is_not_a_user_edit(world):
    """Пути внутри каталога, который переименовал агент, не считаются правкой человека.

    Иначе следующая запись агента в такой путь могла уйти со старым base и попасть в копию
    конфликта, хотя человек ничего не трогал.
    """
    root, server, _proxy, bridge, _jpath = world
    b = bridge()
    assert b.call({"op": "mkdir", "path": "logs"}).get("ok")
    assert b.call({"op": "create", "path": "logs/run.log"}).get("ok")
    assert b.call({"op": "write", "path": "logs/run.log", "offset": 0, "data": b"start\n"}).get("ok")
    assert b.call({"op": "flush", "path": "logs/run.log"}).get("ok")
    time.sleep(0.8)  # watcher увидел созданные файлы
    useq = server.useq
    assert b.call({"op": "rename", "path": "logs", "dst": "old-logs"}).get("ok")
    time.sleep(0.8)  # watcher опросом видит переименование раньше следующих записей
    assert server.useq == useq, "правкой человека засчитано переименование агента"
    assert "old-logs/run.log" not in server.last_user
    for i in range(20):
        assert b.call({"op": "write", "path": "old-logs/run.log", "offset": 6 + 2 * i, "data": b"x\n"}).get("ok")
    assert b.call({"op": "flush", "path": "old-logs/run.log"}).get("ok")
    assert (root / "old-logs" / "run.log").read_bytes() == b"start\n" + b"x\n" * 20
    assert not list(root.rglob("*.agent-conflict-*"))


def test_no_lease_bridge_knows_earlier_edits(world):
    """Без аренды pong не приходят, номер правок мост берет из hello."""
    root, _server, _proxy, bridge, _jpath = world
    (root / "pkg" / "b.py").write_text("user\n")
    time.sleep(0.8)  # правка человека до подключения
    b = bridge(lease=False)
    assert read(b, "pkg/b.py") == b"user\n"
    assert b.call({"op": "truncate", "path": "pkg/b.py", "size": 0}).get("ok")
    assert b.call({"op": "write", "path": "pkg/b.py", "offset": 0, "data": b"agent\n"}).get("ok")
    assert b.call({"op": "flush", "path": "pkg/b.py"}).get("ok")
    assert wait_until(lambda: (root / "pkg" / "b.py").read_bytes() == b"agent\n", timeout=10, step=0.05)
    assert not list((root / "pkg").glob("*.agent-conflict-*"))


def test_journal_empty_after_normal_delivery(world):
    root, _server, _proxy, bridge, jpath = world
    b = bridge(journal=str(jpath))
    assert read(b, "pkg/b.py") == b"old\n"
    assert b.call({"op": "write", "path": "pkg/b.py", "offset": 0, "data": b"new\n"}).get("ok")
    assert wait_until(lambda: (root / "pkg" / "b.py").read_bytes() == b"new\n", timeout=5, step=0.02)
    assert wait_until(lambda: jpath.exists() and jpath.stat().st_size == 0, timeout=5, step=0.02)
    assert b.stats()["conflicts"] == 0


def test_journal_lines_are_json(world):
    """Формат файла журнала, его читают глазами при разборе сбоя."""
    _root, server, _proxy, _bridge, _jpath = world
    row = json.loads(encode({"op": "write", "path": "x", "offset": 3, "data": b"\x00\xff",
                             "_base": [server.inst, 0], "_jid": 7}))
    assert row["data_b64"] == "AP8=" and row["_jid"] == 7 and "data" not in row


@pytest.mark.skipif(PROTO != "s24wb", reason="отложенная запись есть только у s24wb")
def test_rejected_deferred_write_fails_fsync(world, monkeypatch):
    """Сервер отказал в отложенной записи. Агент уже получил ok, но flush, то есть fsync,
    получает EIO, мост считает отказ, а следующий flush снова проходит."""
    root, server, _proxy, bridge, _journal = world
    real_write = server.fs.write

    def full_disk(path, offset, data):
        if path == "pkg/full.py":
            raise FSError("ENOSPC")
        return real_write(path, offset, data)

    monkeypatch.setattr(server.fs, "write", full_disk)
    b = bridge()
    assert b.call({"op": "create", "path": "pkg/full.py"})["ok"]
    assert b.call({"op": "write", "path": "pkg/full.py", "offset": 0, "data": b"lost\n"})["ok"]
    assert b.call({"op": "flush"}) == {"ok": False, "error": "EIO"}
    assert b.stats()["failed_deliveries"] == 1
    assert b.call({"op": "flush"})["ok"]
    assert b.call({"op": "write", "path": "pkg/a.py", "offset": 0, "data": b"v2\n"})["ok"]
    assert b.call({"op": "flush"})["ok"]
    assert (root / "pkg" / "a.py").read_text() == "v2\n"


def test_poll_watcher_shortens_lease(world):
    """serve без watchdog замечает правку только на следующем опросе. Он сообщает эту
    задержку в hello, и мост укорачивает аренду, чтобы правка уложилась в 1 с."""
    _root, server, _proxy, bridge, _journal = world
    b = bridge()
    delay = server.watcher.max_delay
    assert delay >= 0.2
    assert b.lease_window < b.LEASE
    assert abs(b.lease_window - (0.95 - delay)) < 0.02
    assert b.lease_window >= b.MIN_LEASE
