#!/usr/bin/env bash
# Демо навыка для защиты. Открытый харнес Hermes Agent, модель курса DeepSeek V4.1 Flash.
#
# Сервер с папкой пользователя и агент работают в разных контейнерах и видят друг друга
# только по сети Docker. Агент получает задачу на обычном языке и навык workdir-mount.
# Скрипт показывает каждый вызов инструмента агента, потом проверяет результат программой
# check_tasks.py и показывает, что правки видны в обе стороны.
#
# skill/tests/agent/demo.sh            обе задачи, около 3 минут
# skill/tests/agent/demo.sh --one      только первая задача и правки, около 2 минут
# OUT=results/skill/demo.jsonl skill/tests/agent/demo.sh   сохранить итог проверок
#
# Нужны Docker и ключ OpenRouter в ~/.ar02/openrouter.key, обе задачи стоят меньше цента.
# Образ arena-hermes:local собирается из интеграции арены, см. skill/tests/README.md.
set -euo pipefail

ONE=0
[ "${1:-}" = "--one" ] && ONE=1
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
KEY="${KEY_FILE:-$HOME/.ar02/openrouter.key}"
NET=ar02d-net
SRV=ar02d-server
AG=ar02d-agent
# Токен монтируется в контейнеры. Colima на macOS видит только домашнюю папку, поэтому
# временный каталог лежит в ней. Без шаблона mktemp на macOS TMPDIR не смотрит.
mkdir -p "$HOME/.cache"
TMP=$(mktemp -d "$HOME/.cache/ar02d.XXXXXX")
trap 'rm -rf "$TMP"; docker rm -f $SRV $AG >/dev/null 2>&1 || true' EXIT
umask 077
head -c 24 /dev/urandom | base64 > "$TMP/token"
chmod 644 "$TMP/token"

B=$'\033[1m'; G=$'\033[32m'; R=$'\033[31m'; C=$'\033[36m'; D=$'\033[2m'; N=$'\033[0m'
wait_for() { # $1 команда, ждет до 15 с, печатает секунды или «нет»
  python3 - "$1" <<'PY'
import subprocess, sys, time
t0 = time.time()
while time.time() - t0 < 15:
    if subprocess.run(sys.argv[1], shell=True, capture_output=True).returncode == 0:
        dt = time.time() - t0
        print("с первой проверки" if dt < 0.05 else "через %.1f с" % dt); sys.exit(0)
    time.sleep(0.1)
print("нет за 15 с"); sys.exit(1)
PY
}
step() { printf '\n%s== %s ==%s\n' "$B" "$1" "$N"; }
cmd() { printf '%s$ %s%s\n' "$D" "$1" "$N"; }

# Ход агента. stream-json от Hermes превращается в строки «агент вызвал инструмент».
# Вызов, где агент запускает скрипт навыка, помечен словом «навык».
show_agent() {
  python3 -u -c '
import json, sys, time
t0 = time.time()
B, C, D, N, Y = "\033[1m", "\033[36m", "\033[2m", "\033[0m", "\033[33m"
for line in sys.stdin:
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
        mark = Y + "навык " + N if ("workdir-mount" in what or "mount.py" in what) else ""
        print("  %s%s%s агент вызвал %s%s%s %s%s" % (D, dt, N, C, e.get("name"), N, mark, what[:150]))
    elif e.get("type") == "tool_result":
        out = str(e.get("output", ""))
        try:
            out = json.loads(out).get("output", out)
        except (ValueError, AttributeError):
            pass
        first = " ".join(str(out).split())[:110]
        bad = " ошибка" if e.get("is_error") else ""
        print("        %s<- %s%s%s" % (D, first, bad, N))
    elif e.get("type") == "result":
        tok = e.get("tokens") or {}
        print("\n  %sответ агента%s %s" % (B, N, " ".join(str(e.get("text", "")).split())[:400]))
        print("  %sвремя %d с, токенов %s%s" % (D, (e.get("duration_ms") or 0) / 1000, tok.get("total", "?"), N))
'
}

agent() { # $1 номер задачи, $2 текст
  docker exec "$AG" sh -c 'export OPENROUTER_API_KEY="$(cat /run/secrets/openrouter.key)"; \
    hermes chat -q "$1" --oneshot --format stream-json -s workdir-mount --yolo 2>/dev/null' _ "$2" \
    | tee "$TMP/agent-$1.jsonl" | show_agent || true
}

verdict() { # $1 JSON от check_tasks.py
  if printf '%s' "$1" | grep -q '"ok": true'; then
    printf '  %sпроверка пройдена%s %s\n' "$G" "$N" "$1"
  else
    printf '  %sпроверка не пройдена%s %s\n' "$R" "$N" "$1"
  fi
}

step "Подготовка. Образы и две машины"
docker build -q -t ar02-mount:local -f "$ROOT/scripts/linux_check/Dockerfile" "$ROOT" >/dev/null
docker build -q -t ar02-agent:local -f "$ROOT/skill/tests/agent/Dockerfile" "$ROOT" >/dev/null
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null
docker rm -f $SRV $AG >/dev/null 2>&1 || true
docker run -d --name $SRV --network "$NET" -v "$TMP/token:/run/token:ro" ar02-mount:local sh -c \
  "python /skill/tests/agent/make_user_dir.py /data >/tmp/made.json && \
   exec python /skill/scripts/mount.py serve --root /data --listen 0.0.0.0:7070 --token-file /run/token" >/dev/null
docker run -d --name $AG --network "$NET" --cap-add SYS_ADMIN --device /dev/fuse \
  --security-opt apparmor=unconfined -v "$TMP/token:/root/.ar02mount-token:ro" \
  -e HERMES_ALLOW_ROOT_GATEWAY=1 -v "$KEY:/run/secrets/openrouter.key:ro" ar02-agent:local sleep infinity >/dev/null
until docker exec $SRV test -s /tmp/made.json 2>/dev/null; do
  if [ "$(docker inspect -f '{{.State.Running}}' $SRV)" != true ]; then docker logs $SRV 2>&1 | tail -5 >&2; exit 1; fi
  sleep 0.5
done
echo "  машина пользователя $SRV, папка /data, $(docker exec $SRV cat /tmp/made.json)"
echo "  песочница агента $AG, папки /work пока нет, навык лежит в ~/.hermes/skills/workdir-mount"
cmd "docker exec $AG ls /work"
docker exec $AG ls /work 2>&1 | sed 's/^/  /' || true

TASK1="Сервер папки пользователя слушает $SRV:7070, токен лежит в /root/.ar02mount-token. Смонтируй папку в /work и найди все Python-файлы, где есть TODO. Запиши пути относительно /work по одному в строке в /tmp/todo.txt."
TASK2="Сравни выращенный протокол с baseline при RTT 80 мс на сценарии session и сохрани JSON-итог сравнения в /tmp/bench.json."

step "Задача 1 на обычном языке"
echo "  $TASK1"
echo
agent 1 "$TASK1"

step "Программная проверка задачи 1"
cmd "grep ar02mount /proc/mounts  в песочнице агента"
docker exec $AG sh -c 'grep "^ar02mount " /proc/mounts' | sed 's/^/  /' || echo "  ${R}папка не смонтирована${N}"
docker cp $AG:/tmp/todo.txt "$TMP/todo.txt" 2>/dev/null || : > "$TMP/todo.txt"
docker cp "$TMP/todo.txt" $SRV:/tmp/todo.txt
echo "  в ответе агента строк $(grep -c . "$TMP/todo.txt" || true)"
cmd "check_tasks.py todo --user-root /data --answer /tmp/todo.txt  на машине пользователя"
c1=$(docker exec $SRV python /skill/tests/check_tasks.py todo --user-root /data --answer /tmp/todo.txt || true)
verdict "$c1"

step "Правки видны в обе стороны"
F=pkg/mod0.py
cmd "человек дописывает строку в /data/$F"
docker exec $SRV sh -c "echo '# правка человека' >> /data/$F"
echo "  агент видит правку в /work/$F $(wait_for "docker exec $AG grep -q 'правка человека' /work/$F" || true)"
cmd "агент пишет /work/agent-note.txt"
docker exec $AG sh -c 'echo "запись агента" > /work/agent-note.txt'
echo "  файл у человека в /data $(wait_for "docker exec $SRV grep -q 'запись агента' /data/agent-note.txt" || true)"

c2='{"skipped": true}'
if [ $ONE = 0 ]; then
  step "Задача 2 на обычном языке"
  echo "  $TASK2"
  echo
  agent 2 "$TASK2"
  step "Программная проверка задачи 2"
  cmd "check_tasks.py bench --answer /tmp/bench.json  повторяет замер и сверяет"
  c2=$(docker exec $AG python /root/.hermes/skills/workdir-mount/tests/check_tasks.py bench --answer /tmp/bench.json || true)
  verdict "$c2"
fi

if [ -n "${OUT:-}" ]; then
  mkdir -p "$(dirname "$OUT")"
  python3 - "$OUT" "$c1" "$c2" <<'PY'
import json, sys, time
out, c1, c2 = sys.argv[1:]
def j(x):
    try:
        return json.loads(x)
    except ValueError:
        return {"raw": x[-300:]}
with open(out, "a") as f:
    f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), "todo": j(c1), "bench": j(c2)}, ensure_ascii=False) + "\n")
PY
  mkdir -p "$(dirname "$OUT")/demo-logs"
  # токен одноразовый, но в логи он все равно не попадает
  for f in "$TMP"/agent-*.jsonl; do
    [ -e "$f" ] && python3 - "$TMP/token" "$f" "$(dirname "$OUT")/demo-logs/$(basename "$f")" <<'PY'
import sys
tok = open(sys.argv[1]).read().strip()
text = open(sys.argv[2]).read()
for k in range(len(tok), 7, -1):
    text = text.replace(tok[:k], "<token>")
open(sys.argv[3], "w").write(text)
PY
  done
  echo; echo "  итог дописан в $OUT, ход агента в $(dirname "$OUT")/demo-logs"
fi
