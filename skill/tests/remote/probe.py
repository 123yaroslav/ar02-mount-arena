"""Пробник на сервере. Работает рядом со смонтированной папкой и отвечает на команды demo.py.

Команды приходят строками JSON в stdin, ответы уходят строками JSON в stdout. Время в
ответах это часы сервера. demo.py сверяет их со своими часами командой ping.

ping            вернуть время сервера
run             выполнить команду оболочки в папке и вернуть время работы и отпечаток вывода
wait            ждать, пока в файле появится метка, вернуть время, когда она появилась
write           записать файл и вернуть время до записи и после
"""
import hashlib
import json
import os
import subprocess
import sys
import time


def reply(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def tail(path, size=4096):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        f.seek(max(0, end - size))
        return f.read()


for line in sys.stdin:
    try:
        c = json.loads(line)
    except ValueError:
        continue
    cmd = c.get("cmd")
    if cmd == "ping":
        reply({"t": time.time()})
    elif cmd == "run":
        t0 = time.monotonic()
        try:
            p = subprocess.run(c["sh"], shell=True, cwd=c.get("cwd"), capture_output=True, timeout=c.get("timeout", 120))
            out, timed_out = p.stdout, False
        except subprocess.TimeoutExpired as e:
            out, timed_out = e.stdout or b"", True
        reply({"seconds": round(time.monotonic() - t0, 3), "timed_out": timed_out,
               "out": out.decode("utf-8", "replace").strip()[:200], "sha1": hashlib.sha1(out).hexdigest()[:12]})
    elif cmd == "wait":
        # метка это байты в конце файла или отпечаток всего файла
        marker = c.get("marker", "").encode()
        want_sha = c.get("sha1")
        end = time.monotonic() + c.get("timeout", 15)
        polls, armed, seen = 0, False, None
        while time.monotonic() < end:
            polls += 1
            try:
                if want_sha:
                    with open(c["path"], "rb") as f:
                        ok = hashlib.sha1(f.read()).hexdigest() == want_sha
                else:
                    ok = marker in tail(c["path"])
            except OSError:
                ok = False
            if ok:
                seen = time.time()
                break
            if not armed and c.get("arm"):
                armed = True
                reply({"armed": True})
            time.sleep(0.005)
        reply({"seen": seen, "polls": polls})
    elif cmd == "write":
        data = c["data"].encode()
        t0 = time.time()
        with open(c["path"], "ab" if c.get("append") else "wb") as f:
            f.write(data)
        reply({"t0": t0, "t1": time.time()})
    elif cmd == "quit":
        break
