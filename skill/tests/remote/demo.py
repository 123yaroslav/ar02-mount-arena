#!/usr/bin/env python3
"""Демо на настоящем сервере. Папка лежит на ноутбуке, агент работает на сервере в облаке.

Между ними настоящий интернет. Скрипт идет по шагам.

1. Агент Hermes на сервере получает задачу обычным текстом, сам монтирует папку
   ноутбука навыком workdir-mount и решает ее. Ответ проверяет программа.
2. Ту же работу делают два протокола по той же сети, протокол модели и протокол без
   памяти. Скрипт показывает время каждого.
3. Правка на ноутбуке. Скрипт меряет, через сколько ее видит сервер.
4. Запись на сервере. Скрипт меряет, через сколько она лежит на ноутбуке.
5. С ключом --live дальше можно править файлы самому и видеть задержку каждой правки.

skill/tests/remote/vm.sh up                  один раз, сервер в Google Cloud
skill/tests/remote/demo.py                   все шаги, около 3 минут
skill/tests/remote/demo.py --live            потом править самому, Ctrl+C завершает
skill/tests/remote/demo.py --no-agent --dir ~/my/project   своя папка, без агента
skill/tests/remote/demo.py --out results/skill/remote/demo.jsonl   сохранить замеры

Нужны сервер из vm.sh и ключ OpenRouter в ~/.ar02/openrouter.key для агента, задача стоит
меньше цента. Сервер ходит к ноутбуку через обратный туннель SSH, порт наружу не открыт.
Часы ноутбука и сервера сверяются перед замерами, погрешность скрипт печатает.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import secrets
import shlex
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATE = Path.home() / ".ar02" / "remote"
CFG = STATE / "ssh_config"
HOST = "ar02-remote"
SSH = ["ssh", "-F", str(CFG)]
AGENT, ARENA, BASE = "ar02r-agent", "ar02r-arena", "ar02r-base"
FUSE = "--network host --cap-add SYS_ADMIN --device /dev/fuse --security-opt apparmor=unconfined"
NAMES = {"arena": "протокол модели", "base": "протокол без памяти"}

B, G, R, C, D, Y, N = "\033[1m", "\033[32m", "\033[31m", "\033[36m", "\033[2m", "\033[33m", "\033[0m"


def step(title: str) -> None:
    print(f"\n{B}== {title} =={N}", flush=True)


def say(text: str = "") -> None:
    print(text, flush=True)


def shown(cmd: str) -> None:
    say(f"{D}$ {cmd}{N}")


def sec(x: float) -> str:
    """Секунды по-русски. 0,21 с, 31,4 с, 104 с."""
    if x < 0.0995:
        return f"{x:.3f}".replace(".", ",") + " с"
    return (f"{x:.2f}" if x < 9.995 else f"{x:.1f}" if x < 99.95 else f"{x:.0f}").replace(".", ",") + " с"


def times(x: float) -> str:
    """Во сколько раз, со словом. 9,9 раза, 23 раза, 430 раз."""
    if x < 20:
        return f"{x:.1f}".replace(".", ",") + " раза"
    n = int(round(x))
    return f"{n} раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} раз"


def raz(n: int) -> str:
    """5 раз, 3 раза."""
    return f"{n} раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} раз"


def py() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    return os.environ.get("AR02_PYTHON") or (str(venv) if venv.exists() else sys.executable)


def vm(remote: str, data: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(SSH + [HOST, remote], input=data, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"команда на сервере не прошла: {remote[:120]}\n{r.stderr.strip()[-400:]}")
    return r


class Probe:
    """Пробник probe.py в контейнере на сервере. Команды и ответы идут строками JSON по SSH."""

    def __init__(self, container: str) -> None:
        self.p = subprocess.Popen(SSH + [HOST, f"docker exec -i {container} python -u /skill/tests/remote/probe.py"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.rtt = self.offset = 0.0

    def send(self, **c) -> None:
        self.p.stdin.write(json.dumps(c, ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def recv(self) -> dict:
        line = self.p.stdout.readline()
        if not line:
            raise SystemExit("пробник на сервере закрылся")
        return json.loads(line)

    def ask(self, **c) -> dict:
        self.send(**c)
        return self.recv()

    def sync_clock(self, n: int = 15) -> None:
        """Часы сервера минус часы ноутбука. Берется обмен с самым коротким путем туда и обратно."""
        best = None
        for _ in range(n):
            t0 = time.time()
            t = self.ask(cmd="ping")["t"]
            t1 = time.time()
            if best is None or t1 - t0 < best[0]:
                best = (t1 - t0, t - (t0 + t1) / 2)
        self.rtt, self.offset = best

    def here(self, t_server: float) -> float:
        return t_server - self.offset

    def close(self) -> None:
        try:
            self.send(cmd="quit")
            self.p.stdin.close()
        except OSError:
            pass
        self.p.terminate()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, timeout: float = 15) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def list_files(folder: Path) -> dict[str, tuple]:
    out = {}
    for base, _dirs, names in os.walk(folder):
        for n in names:
            p = os.path.join(base, n)
            try:
                s = os.lstat(p)
            except OSError:
                continue
            out[os.path.relpath(p, folder)] = (s.st_size, s.st_mtime_ns)
    return out


def pick_sub(folder: Path, rtt: float) -> str:
    """Часть папки для сравнения. Протоколу без памяти на файл нужно около 7 кругов по сети.

    На 2000 файлов при задержке 150 мс это полчаса, поэтому берется подпапка, на которую
    у него уйдет около 40 с.
    """
    target = max(15, min(300, int(40 / (7 * max(rtt, 0.005)))))
    if len(list_files(folder)) <= target * 1.5:
        return ""
    best, best_n = "", 0
    level1 = [p for p in folder.iterdir() if p.is_dir() and not p.name.startswith(".")]
    level2 = [q for p in level1 for q in p.iterdir() if q.is_dir() and not q.name.startswith(".")]
    for d in sorted(level1 + level2):
        n = len(list_files(d))
        if n >= 10 and (not best or abs(n - target) < abs(best_n - target)):
            best, best_n = str(d.relative_to(folder)), n
    return best


def mask(text: str, token: str) -> str:
    """Токен одноразовый, но на экран и в лог он все равно не попадает, даже обрезанный."""
    for k in range(len(token), 7, -1):
        text = text.replace(token[:k], "<token>")
    return text


def show_agent(lines, log, token: str) -> None:
    """Поток stream-json от Hermes превращается в строки «агент вызвал инструмент»."""
    t0 = time.time()
    for line in lines:
        line = mask(line, token)
        log.write(line)
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        dt = "%3d с" % (time.time() - t0)
        if e.get("type") == "tool_use":
            inp = e.get("input") or {}
            what = inp.get("command") or inp.get("name") or json.dumps(inp, ensure_ascii=False)
            what = " ".join(str(what).split())
            mark = f"{Y}навык {N}" if ("workdir-mount" in what or "mount.py" in what) else ""
            say(f"  {D}{dt}{N} агент вызвал {C}{e.get('name')}{N} {mark}{what[:104]}")
        elif e.get("type") == "tool_result":
            out = str(e.get("output", ""))
            try:
                out = json.loads(out).get("output", out)
            except (ValueError, AttributeError):
                pass
            bad = " ошибка" if e.get("is_error") else ""
            say(f"        {D}<- {' '.join(str(out).split())[:100]}{bad}{N}")
        elif e.get("type") == "result":
            tok = e.get("tokens") or {}
            say(f"\n  {B}ответ агента{N} {' '.join(str(e.get('text', '')).split())[:380]}")
            say(f"  {D}время {int((e.get('duration_ms') or 0) / 1000)} с, токенов {tok.get('total', '?')}{N}")


def run_agent(task: str, key: str, log_path: Path, token: str) -> None:
    script = ('IFS= read -r OPENROUTER_API_KEY; export OPENROUTER_API_KEY; '
              'exec hermes chat -q "$1" --oneshot --format stream-json -s workdir-mount --yolo 2>/dev/null')
    remote = f"docker exec -i {AGENT} sh -c {shlex.quote(script)} _ {shlex.quote(task)}"
    p = subprocess.Popen(SSH + [HOST, remote], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    p.stdin.write(key + "\n")  # ключ идет по SSH в окружение агента и не ложится на диск сервера
    p.stdin.close()
    with open(log_path, "w") as log:
        show_agent(p.stdout, log, token)
    p.wait()


def verdict(raw: str) -> dict:
    try:
        r = json.loads(raw.strip().splitlines()[-1])
    except (ValueError, IndexError):
        r = {"ok": False, "raw": raw[-300:]}
    color, word = (G, "проверка пройдена") if r.get("ok") else (R, "проверка не пройдена")
    say(f"  {color}{word}{N} {json.dumps(r, ensure_ascii=False)}")
    return r


def both(probes: dict[str, Probe], label: str, **c) -> dict[str, dict]:
    """Одна команда на обоих монтированиях сразу. Пока идет, печатает, кто уже закончил."""
    res: dict[str, dict] = {}
    t0 = time.time()

    def one(name: str) -> None:
        res[name] = probes[name].ask(**c)

    threads = [threading.Thread(target=one, args=(n,), daemon=True) for n in probes]
    for t in threads:
        t.start()
    done: set[str] = set()
    tty, shown_sec = sys.stdout.isatty(), -1
    while len(done) < len(probes):
        time.sleep(0.2)
        for n in probes:
            if n in res and n not in done:
                done.add(n)
                r = res[n]
                late = "  не дождались" if r.get("timed_out") else ""
                if tty:
                    sys.stdout.write("\r\033[K")
                say(f"    {NAMES[n]:<22}{sec(r['seconds']):>9}{late}")
        left = [NAMES[n] for n in probes if n not in done]
        if left and tty and int(time.time() - t0) != shown_sec:
            shown_sec = int(time.time() - t0)
            sys.stdout.write(f"\r\033[K    {D}{left[0]} еще работает, {shown_sec} с{N}")
            sys.stdout.flush()
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description="Демо навыка на настоящем сервере")
    ap.add_argument("--dir", help="своя папка на ноутбуке, по умолчанию учебная в ~/ar02-demo/project")
    ap.add_argument("--no-agent", action="store_true", help="без агента, только сравнение и правки")
    ap.add_argument("--no-compare", action="store_true", help="без сравнения протоколов")
    ap.add_argument("--live", action="store_true", help="в конце править файлы самому")
    ap.add_argument("--sub", help="подпапка для сравнения, по умолчанию около 200 файлов")
    ap.add_argument("--edits", type=int, default=5, help="сколько правок в каждом замере")
    ap.add_argument("--out", help="дописать замеры строкой JSON в этот файл")
    a = ap.parse_args()

    if not CFG.exists():
        raise SystemExit("нет сервера. Сначала skill/tests/remote/vm.sh up")
    key = ""
    if not a.no_agent:
        key_file = Path(os.environ.get("KEY_FILE", Path.home() / ".ar02" / "openrouter.key"))
        if not key_file.exists():
            raise SystemExit(f"нет ключа {key_file}. Запусти с --no-agent или положи ключ OpenRouter")
        key = key_file.read_text().strip()

    if a.dir:
        folder = Path(a.dir).expanduser().resolve()
        if not folder.is_dir():
            raise SystemExit(f"нет папки {folder}")
    else:
        home = Path.home() / "ar02-demo"
        folder = home / "project"
        if home.exists() and not (home / ".generated").exists():
            raise SystemExit(f"{home} уже есть и создана не этим скриптом. Укажи папку через --dir")
        shutil.rmtree(home, ignore_errors=True)
        folder.mkdir(parents=True)
        (home / ".generated").write_text("папку создает skill/tests/remote/demo.py, ее можно удалить\n")
        subprocess.run([py(), str(ROOT / "skill/tests/agent/make_user_dir.py"), str(folder)], check=True, capture_output=True)
    shown_dir = "~/" + str(folder.relative_to(Path.home())) if str(folder).startswith(str(Path.home())) else str(folder)
    files = list_files(folder)

    tmp = Path(tempfile.mkdtemp(prefix="ar02r."))
    token = secrets.token_urlsafe(24)
    (tmp / "token").write_text(token)
    os.chmod(tmp / "token", 0o600)
    procs: list[subprocess.Popen] = []
    probes: dict[str, Probe] = {}
    made: list[Path] = []
    result: dict = {"at": time.strftime("%Y-%m-%d %H:%M"), "files": len(files)}

    run_dir = f"ar02/run-{secrets.token_hex(4)}"  # у каждого запуска свой каталог с токеном на сервере

    def stop(*_):
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)  # фоновый запуск тоже убирает за собой

    def cleanup() -> None:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        for p in probes.values():
            p.close()
        vm(f"docker rm -f {AGENT} {ARENA} {BASE} >/dev/null 2>&1; rm -rf {run_dir}", check=False)
        for p in procs:
            p.terminate()
        for p in made:
            try:
                p.unlink()
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    try:
        step("Что где")
        where = (STATE / "where").read_text().strip() if (STATE / "where").exists() else "внешний сервер"
        ports = {"arena": free_port(), "base": free_port()}
        remote_ports = {"arena": random.randint(20000, 39000), "base": random.randint(39001, 58000)}
        for name, proto in (("arena", "s24wb"), ("base", "baseline")):
            log = open(tmp / f"serve-{name}.log", "w")
            procs.append(subprocess.Popen([py(), str(ROOT / "skill/scripts/mount.py"), "serve", "--root", str(folder),
                                           "--listen", f"127.0.0.1:{ports[name]}", "--protocol", proto,
                                           "--token-file", str(tmp / "token")], stdout=log, stderr=subprocess.STDOUT))
        if not all(wait_port(p) for p in ports.values()):
            raise SystemExit("serve на ноутбуке не поднялся\n" + (tmp / "serve-arena.log").read_text()[-400:])
        tunnel = SSH + ["-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes", "-N"]
        for name in ports:
            tunnel += ["-R", f"127.0.0.1:{remote_ports[name]}:127.0.0.1:{ports[name]}"]
        procs.append(subprocess.Popen(tunnel + [HOST]))
        probe_tunnel = ("import socket,sys,time\n"
                        "for _ in range(60):\n"
                        "    try:\n"
                        "        [socket.create_connection(('127.0.0.1', int(p)), 2).close() for p in sys.argv[1:]]\n"
                        "        sys.exit(0)\n"
                        "    except OSError:\n"
                        "        time.sleep(0.25)\n"
                        "sys.exit(1)\n")
        if vm(f"python3 -c {shlex.quote(probe_tunnel)} {remote_ports['arena']} {remote_ports['base']}", check=False).returncode != 0:
            raise SystemExit("туннель до ноутбука не поднялся")
        vm(f"docker rm -f {AGENT} {ARENA} {BASE} >/dev/null 2>&1; mkdir -p {run_dir} && cat > {run_dir}/token && chmod 644 {run_dir}/token",
           data=token)
        tok = f"$HOME/{run_dir}/token"
        for name, cont, proto in (("arena", ARENA, "s24wb"), ("base", BASE, "baseline")):
            dbg = ("-v ", " --trace /tmp/trace.jsonl") if os.environ.get("AR02_DEBUG") else ("", "")
            vm(f"docker run -d --name {cont} {FUSE} -v {tok}:/run/token:ro ar02-mount:local python /skill/scripts/mount.py {dbg[0]}"
               f"mount --server 127.0.0.1:{remote_ports[name]} --mountpoint /work --protocol {proto} --token-file /run/token{dbg[1]}")
        if not a.no_agent:
            vm(f"docker run -d --name {AGENT} {FUSE} -v {tok}:/root/.ar02mount-token:ro -e HERMES_ALLOW_ROOT_GATEWAY=1 "
               f"ar02-agent:local sleep infinity")
        ok = vm("for i in $(seq 1 100); do docker exec %s mountpoint -q /work && docker exec %s mountpoint -q /work && exit 0; "
                "sleep 0.3; done; docker logs %s 2>&1 | tail -5; exit 1" % (ARENA, BASE, ARENA), check=False)
        if ok.returncode != 0:
            raise SystemExit("папка на сервере не смонтировалась\n" + ok.stdout[-600:])
        probes = {"arena": Probe(ARENA), "base": Probe(BASE)}
        for p in probes.values():
            p.sync_clock()
        rtt = min(p.rtt for p in probes.values())
        err = rtt / 2
        result.update(where=where, rtt_ms=round(rtt * 1000, 1))
        mb = sum(s for s, _ in files.values()) / 1e6
        say(f"  ноутбук   папка {shown_dir}, {len(files)} файлов, {mb:.0f} МБ. Здесь работает serve")
        say(f"  сервер    {where}. Здесь работает агент, своей копии папки у него нет")
        say(f"  сеть      настоящий интернет, до сервера и обратно {rtt * 1000:.0f} мс")

        if not a.no_agent:
            task = (f"Сервер папки пользователя слушает 127.0.0.1:{remote_ports['arena']}, токен лежит в /root/.ar02mount-token. "
                    "Смонтируй папку в /work и найди все Python-файлы, где есть TODO. "
                    "Запиши пути относительно /work по одному в строке в /tmp/todo.txt.")
            step("Задача агенту на обычном языке")
            say(f"  {task}\n")
            run_agent(task, key, tmp / "agent-1.jsonl", token)

            step("Программная проверка")
            shown("grep ar02mount /proc/mounts  на сервере, в песочнице агента")
            m = vm(f"docker exec {AGENT} sh -c 'grep \"^ar02mount \" /proc/mounts'", check=False).stdout.strip()
            say("  " + (m or f"{R}папка не смонтирована{N}"))
            (tmp / "todo.txt").write_text(vm(f"docker exec {AGENT} cat /tmp/todo.txt", check=False).stdout)
            shown("check_tasks.py todo  на ноутбуке, сверяет ответ агента с папкой")
            c = subprocess.run([py(), str(ROOT / "skill/tests/check_tasks.py"), "todo", "--user-root", str(folder),
                                "--answer", str(tmp / "todo.txt")], capture_output=True, text=True)
            result["todo"] = verdict(c.stdout)
            result["todo"]["mounted"] = bool(m)

        if not a.no_compare:
            sub = a.sub if a.sub is not None else pick_sub(folder, rtt)
            part = folder / sub
            names = list_files(part)
            with_todo = sum(1 for n in names if b"TODO" in (part / n).read_bytes())
            step("Та же работа двумя протоколами по той же сети")
            say(f"  папка {sub or 'целиком'}, {len(names)} файлов. Оба протокола подключены к одной папке ноутбука")
            result["compare"] = {"sub": sub, "files": len(names)}
            for label, sh, want in (("обход папки", "find . -type f | wc -l", len(names)),
                                    ("поиск по тексту", "grep -rl TODO . | wc -l", with_todo)):
                say(f"  {B}{label}{N}  {D}{sh}{N}")
                res = both(probes, label, cmd="run", sh=sh, cwd=f"/work/{sub}".rstrip("/"), timeout=180)
                fast, slow = res["arena"]["seconds"], res["base"]["seconds"]
                late = bool(res["base"].get("timed_out"))
                same = res["arena"]["out"] == str(want) and (late or res["base"]["out"] == str(want))
                more = "больше чем " if late else ""
                say(f"    протокол модели быстрее {more}в {B}{times(slow / max(fast, 1e-3))}{N}, "
                    + (f"ответ {want} совпал с ноутбуком" if same else f"{R}ответы разошлись{N} {res['arena']['out']} {res['base']['out']} {want}"))
                result["compare"][label] = {"arena_s": fast, "base_s": slow, "same": same,
                                            "base_timed_out": bool(res["base"].get("timed_out"))}

        # правка на ноутбуке, когда сервер видит новую версию
        note = folder / ("pkg/mod0.py" if (folder / "pkg/mod0.py").exists() else "ar02-demo-note.txt")
        if not note.exists():
            note.write_text("файл для замера правок, demo.py удалит его\n")
            made.append(note)
        rel = str(note.relative_to(folder))
        for p in probes.values():
            p.ask(cmd="run", sh=f"cat {shlex.quote(rel)} > /dev/null", cwd="/work")  # файл уже прочитан, как у агента
        step("Правка на ноутбуке. Когда ее видит сервер")
        say(f"  {raz(a.edits)} дописываю строку в {shown_dir}/{rel} и жду, когда чтение на сервере вернет новую версию")
        lat: dict[str, list[float]] = {"arena": [], "base": []}
        for i in range(a.edits):
            mark = f"правка человека {secrets.token_hex(4)}"
            for p in probes.values():
                p.send(cmd="wait", path=f"/work/{rel}", marker=mark, arm=True, timeout=15)
            for p in probes.values():
                p.recv()  # оба пробника уже читают файл
            with open(note, "a") as f:
                f.write(f"# {mark}\n")
            t0 = time.time()
            for name, p in probes.items():
                r = p.recv()
                if r.get("seen"):
                    lat[name].append(p.here(r["seen"]) - t0)
            time.sleep(0.4)
        for name in probes:
            v = lat[name]
            if v:
                say(f"    {NAMES[name]:<22}{sec(statistics.median(v)):>9}   {D}от {sec(min(v))} до {sec(max(v))}{N}")
            else:
                say(f"    {NAMES[name]:<22}{R}не увидел за 15 с{N}")
        result["edit_seen_s"] = {n: [round(x, 3) for x in v] for n, v in lat.items()}

        step("Запись на сервере. Когда она лежит на ноутбуке")
        say(f"  {raz(a.edits)} пишу файл через смонтированную папку на сервере и жду его на диске ноутбука")
        wr: dict[str, list[tuple[float, float]]] = {"arena": [], "base": []}
        for name, p in probes.items():
            target = folder / f"agent-note-{name}.txt"
            made.append(target)
            for i in range(a.edits):
                mark = f"запись агента {secrets.token_hex(4)}"
                p.send(cmd="write", path=f"/work/{target.name}", data=mark + "\n")
                end, t_arr = time.time() + 15, None
                while time.time() < end:
                    try:
                        if mark in target.read_text():
                            t_arr = time.time()
                            break
                    except OSError:
                        pass
                    time.sleep(0.001)
                r = p.recv()
                if t_arr:
                    wr[name].append((r["t1"] - r["t0"], t_arr - p.here(r["t0"])))
                time.sleep(0.4)
        for name in probes:
            v = wr[name]
            if v:
                say(f"    {NAMES[name]:<22}агент ждал {sec(statistics.median(x[0] for x in v))}, "
                    f"файл на ноутбуке через {sec(statistics.median(x[1] for x in v))}")
            else:
                say(f"    {NAMES[name]:<22}{R}запись не дошла за 15 с{N}")
        result["write_s"] = {n: [[round(x, 3), round(y, 3)] for x, y in v] for n, v in wr.items()}
        result["clock_error_s"] = round(err, 3)
        say(f"  {D}часы ноутбука и сервера сверены, погрешность не больше {sec(err)}{N}")

        step("Итог")
        if result.get("todo"):
            t = result["todo"]
            say(f"  агент на сервере нашел {t.get('found')} из {t.get('expected')} файлов с TODO, "
                + (f"{G}проверка пройдена{N}" if t.get("ok") else f"{R}проверка не пройдена{N}"))
        if result.get("compare"):
            c = result["compare"]
            walk, grep = c["обход папки"], c["поиск по тексту"]
            say(f"  обход папки быстрее в {times(walk['base_s'] / max(walk['arena_s'], 1e-3))}, "
                f"поиск по тексту в {times(grep['base_s'] / max(grep['arena_s'], 1e-3))}")
        if lat["arena"] and lat["base"]:
            say(f"  правку с ноутбука сервер видит через {sec(statistics.median(lat['arena']))}, "
                f"с протоколом без памяти через {sec(statistics.median(lat['base']))}")
        if wr["arena"]:
            say(f"  запись агента лежит на ноутбуке через {sec(statistics.median(x[1] for x in wr['arena']))}, "
                f"сам агент ждет {sec(statistics.median(x[0] for x in wr['arena']))}")

        if a.out:
            out = Path(a.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            with open(out, "a") as f:
                f.write(json.dumps(result, ensure_ascii=False) + "\n")
            logs = out.parent / "demo-logs"
            logs.mkdir(exist_ok=True)
            for src in tmp.glob("agent-*.jsonl"):
                shutil.copy(src, logs / src.name)
            say(f"\n  замеры дописаны в {a.out}")

        if a.live:
            step("Теперь правь сам")
            say(f"  Открой {shown_dir} в редакторе и сохрани любой файл. Ctrl+C завершает")
            say(f"  {D}во втором окне skill/tests/remote/vm.sh shell открывает эту папку на сервере{N}")
            prev = list_files(folder)
            while True:
                time.sleep(0.1)
                cur = list_files(folder)
                changed = [p for p in cur if prev.get(p) != cur[p]]
                prev = cur
                for rel in changed[:3]:
                    try:
                        data = (folder / rel).read_bytes()
                    except OSError:
                        continue
                    t0 = cur[rel][1] / 1e9  # время сохранения файла по часам ноутбука
                    for p in probes.values():
                        p.send(cmd="wait", path=f"/work/{rel}", sha1=hashlib.sha1(data).hexdigest(), timeout=10)
                    line = f"  {time.strftime('%H:%M:%S')} {rel}, {len(data)} Б. На сервере новая версия"
                    for name, p in probes.items():
                        r = p.recv()
                        d = p.here(r["seen"]) - t0 if r.get("seen") else None
                        line += f", {NAMES[name]} " + ("не увидел" if d is None else "сразу" if d < 0.01 else f"не позже чем через {sec(d)}")
                    say(line)
    except KeyboardInterrupt:
        say("\n  остановлено")
    finally:
        cleanup()


if __name__ == "__main__":
    main()
