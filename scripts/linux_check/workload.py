"""Нагрузка агента на смонтированную папку. Печатает одну строку JSON на фазу.

workload.py <фаза> <корень> '<план json>'
Фазы повторяют сценарии кейса настоящими инструментами: find, grep, чтение файлов,
голова, хвост и полное чтение большого файла, серия записей, свежесть правок.
"""
import hashlib
import json
import os
import subprocess
import sys
import time

phase, root, plan = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])


def timed(fn):
    t = time.monotonic()
    out = fn()
    return time.monotonic() - t, out


def sh(cmd):
    r = subprocess.run(cmd, shell=True, cwd=root, capture_output=True)
    return hashlib.sha256(r.stdout).hexdigest()[:16], r.stdout.count(b"\n")


res = {"phase": phase}
if phase == "walk":
    res["seconds"], (res["digest"], res["lines"]) = timed(lambda: sh("find . \\( -type f -printf 'f %s %p\\n' \\) -o \\( -type d -printf 'd %p\\n' \\) 2>/dev/null | sort"))
elif phase == "grep":
    res["seconds"], (res["digest"], res["lines"]) = timed(lambda: sh("grep -rIc return . | sort"))
elif phase == "small_reads":
    def go():
        h = hashlib.sha256()
        for p in plan["small"]:
            with open(os.path.join(root, p), "rb") as f:
                h.update(f.read())
        return h.hexdigest()[:16]
    res["seconds"], res["digest"] = timed(go)
elif phase == "big_file":
    big = os.path.join(root, plan["big"])
    def head():
        with open(big, "rb") as f:
            return len(f.read(65536))
    def tail():
        with open(big, "rb") as f:
            f.seek(max(0, os.path.getsize(big) - 65536))
            return len(f.read())
    def full():
        h = hashlib.sha256()
        with open(big, "rb") as f:
            while chunk := f.read(128 * 1024):
                h.update(chunk)
        return h.hexdigest()[:16]
    res["head"], _ = timed(head)
    res["tail"], _ = timed(tail)
    res["full"], res["digest"] = timed(full)
    res["seconds"] = res["head"] + res["tail"] + res["full"]
elif phase == "writes":
    def go():
        d = os.path.join(root, "agent_out")
        os.makedirs(d, exist_ok=True)
        for i in range(20):
            with open(os.path.join(d, f"gen{i:02d}.py"), "w") as f:
                f.write(f"# generated {i}\n" + "value = 42\n" * 700)
        for i in range(10):
            with open(os.path.join(d, "run.log"), "a") as f:
                f.write(f"step {i} ok\n" * 20)
        for i in range(5):
            os.replace(os.path.join(d, f"gen{i:02d}.py"), os.path.join(d, f"done{i:02d}.py"))
        for i in range(5, 10):
            os.unlink(os.path.join(d, f"gen{i:02d}.py"))
        return sorted(os.listdir(d))
    res["seconds"], names = timed(go)
    res["files"] = len(names)
elif phase == "fresh":
    # Каждое чтение запоминает начало t0, конец t1 и версию. Гейт кейса нарушен, если
    # чтение вернуло версию, которую следующая сменила на диске раньше t0 - 1 с.
    # stale это насколько версия была устаревшей в момент t0, lag это задержка от
    # замены на диске до конца первого чтения, вернувшего новую версию.
    path = os.path.join(root, "fresh.txt")
    reads, seen, end = [], set(), time.time() + plan["fresh_seconds"]
    while time.time() < end and len(seen) < plan["fresh_edits"]:
        t0 = time.time()
        try:
            with open(path) as f:
                text = f.read()
        except OSError:
            text = ""
        t1 = time.time()
        try:
            v = float(text)
        except ValueError:
            v = None
        reads.append((t0, t1, v))
        if v is not None:
            seen.add(v)
        time.sleep(0.005)
    time.sleep(1.5)
    applied = {}
    with open(os.path.join(root, "fresh-log.txt")) as f:
        for line in f:
            a, b = line.split()
            applied[float(a)] = float(b)
    order = sorted(applied)
    nxt = {a: applied[b] for a, b in zip(order, order[1:])}
    stale = [t0 - nxt[v] for t0, _t1, v in reads if v in nxt and nxt[v] < t0]
    lag = [min(t1 for _t0, t1, w in reads if w == v) - applied[v] for v in sorted(seen) if v in applied]
    res["versions"] = len(seen)
    res["reads"] = len(reads)
    res["editor_delay"] = round(max(applied[v] - v for v in order), 3) if order else None
    res["max_stale"] = round(max(stale), 3) if stale else 0.0
    res["lags"] = [round(x, 3) for x in lag]
    res["max_delay"] = round(max(lag), 3) if lag else None
    res["gate_ok"] = not stale or max(stale) < 1.0
print(json.dumps(res), flush=True)
