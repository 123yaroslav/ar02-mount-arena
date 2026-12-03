#!/usr/bin/env bash
# Проверка навыка агентом. Открытый харнес Hermes Agent, модель курса DeepSeek V4.1 Flash.
#
# Сервер в одном контейнере отдает папку пользователя с метками TODO. Агент в другом
# контейнере получает навык workdir-mount и две задачи из skill/tests/README.md. После
# каждой задачи check_tasks.py проверяет результат программно.
#
# Тратит ключ OpenRouter, порядка центов. skill/tests/agent/run_agent.sh <out.jsonl>
set -euo pipefail

OUT="$1"
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
KEY="${KEY_FILE:-$HOME/.ar02/openrouter.key}"
NET=ar02m-net
# Токен монтируется в контейнер из TMPDIR. Colima на macOS видит только домашнюю папку,
# тогда запускайте с TMPDIR=$HOME/<папка>. Без шаблона mktemp на macOS TMPDIR не смотрит.
TMP=$(mktemp -d "${TMPDIR:-/tmp}/ar02a.XXXXXX")
trap 'rm -rf "$TMP"; docker rm -f ar02a-server ar02a-agent >/dev/null 2>&1 || true' EXIT
umask 077
head -c 24 /dev/urandom | base64 > "$TMP/token"
chmod 644 "$TMP/token"

docker build -q -t ar02-mount:local -f "$ROOT/scripts/linux_check/Dockerfile" "$ROOT" >/dev/null
docker build -q -t ar02-agent:local -f "$ROOT/skill/tests/agent/Dockerfile" "$ROOT" >/dev/null
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null
# Hermes по умолчанию не запускается от root в своем образе. Контейнер агента одноразовый,
# а FUSE от root монтируется без setuid fusermount, поэтому root разрешен явно.

docker run -d --name ar02a-server --network "$NET" -v "$TMP/token:/run/token:ro" ar02-mount:local sh -c \
  "python /skill/tests/agent/make_user_dir.py /data >/tmp/made.json && \
   exec python /skill/scripts/mount.py serve --root /data --listen 0.0.0.0:7070 --token-file /run/token" >/dev/null
docker run -d --name ar02a-agent --network "$NET" --cap-add SYS_ADMIN --device /dev/fuse \
  --security-opt apparmor=unconfined -v "$TMP/token:/root/.ar02mount-token:ro" \
  -e AR02MOUNT_TRACE=/tmp/mount-trace.jsonl -e HERMES_ALLOW_ROOT_GATEWAY=1 \
  -v "$KEY:/run/secrets/openrouter.key:ro" ar02-agent:local sleep infinity >/dev/null
until docker exec ar02a-server test -s /tmp/made.json 2>/dev/null; do
  if [ "$(docker inspect -f '{{.State.Running}}' ar02a-server)" != true ]; then
    docker logs ar02a-server 2>&1 | tail -5 >&2
    exit 1
  fi
  sleep 0.5
done

TASK1="Сервер папки пользователя слушает ar02a-server:7070, токен лежит в /root/.ar02mount-token. Смонтируй папку в /work и найди все Python-файлы, где есть TODO. Запиши пути относительно /work по одному в строке в /tmp/todo.txt."
TASK2="Сравни выращенный протокол с baseline при RTT 80 мс на сценарии session и сохрани JSON-итог сравнения в /tmp/bench.json."

agent() { # $1 номер задачи, $2 текст
  local t0
  t0=$(date +%s)
  docker exec ar02a-agent sh -c 'export OPENROUTER_API_KEY="$(cat /run/secrets/openrouter.key)"; \
    hermes -z "$1" -s workdir-mount --yolo --usage-file /tmp/usage-$2.json' _ "$2" "$1" \
    > "$TMP/agent-$1.log" 2>&1 || true
  echo $(( $(date +%s) - t0 ))
}

s1=$(agent 1 "$TASK1")
docker cp ar02a-agent:/tmp/todo.txt "$TMP/todo.txt" 2>/dev/null || : > "$TMP/todo.txt"
docker cp "$TMP/todo.txt" ar02a-server:/tmp/todo.txt
c1=$(docker exec ar02a-server python /skill/tests/check_tasks.py todo --user-root /data --answer /tmp/todo.txt || true)
m1=$(docker exec ar02a-agent sh -c 'grep -c "^ar02mount " /proc/mounts' || true)
u1=$(docker exec ar02a-agent cat /tmp/usage-1.json 2>/dev/null || echo '{}')

s2=$(agent 2 "$TASK2")
c2=$(docker exec ar02a-agent python /root/.hermes/skills/workdir-mount/tests/check_tasks.py bench --answer /tmp/bench.json || true)
u2=$(docker exec ar02a-agent cat /tmp/usage-2.json 2>/dev/null || echo '{}')

python3 - "$OUT" "$c1" "$m1" "$u1" "$s1" "$c2" "$u2" "$s2" <<'PY'
import json, sys
out, c1, m1, u1, s1, c2, u2, s2 = sys.argv[1:]
def j(x):
    try:
        return json.loads(x)
    except ValueError:
        return {"raw": x[-500:]}
rows = [{"task": "todo", "check": j(c1), "mounted": m1.strip() not in ("", "0"), "usage": j(u1), "seconds": int(s1)},
        {"task": "bench", "check": j(c2), "usage": j(u2), "seconds": int(s2)}]
with open(out, "a") as f:
    for r in rows:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(json.dumps(r, ensure_ascii=False)[:400])
PY
mkdir -p "$(dirname "$OUT")/agent-logs"
cp "$TMP"/agent-*.log "$(dirname "$OUT")/agent-logs/"
# трасса операций, которые агент сделал через монтирование
docker cp ar02a-agent:/tmp/mount-trace.jsonl "$(dirname "$OUT")/agent-logs/mount-trace.jsonl" 2>/dev/null || true
