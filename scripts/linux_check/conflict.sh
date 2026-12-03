#!/usr/bin/env bash
# Журнал отложенных записей и сверка версии на настоящем Linux. Два контейнера, FUSE, tc netem.
#
# Канал 100 мс и 15 Мбит/с, протокол s24wb. В обоих сценариях связь рвется, и в тот же
# миг агент переписывает note.txt. Аренда свежести еще жива, поэтому s24wb сразу отвечает
# агенту ok, а доставка уходит в никуда. Запись лежит в журнале на диске песочницы.
#
# conflict. Пока связи нет, пользователь сам правит note.txt. Связь возвращается. Ждем, что
#   у пользователя осталась его версия, а версия агента лежит рядом в note.txt.agent-conflict-*.
# crash. Пока связи нет, процесс mount убивается через kill -9, а его сокеты сбрасываются
#   через ss -K, как при перезапуске песочницы. Связь возвращается, mount запускается заново
#   с тем же журналом. Ждем, что запись агента дошла. Для сравнения тот же сценарий с
#   --journal none, там запись теряется.
#
# Итог по каждому сценарию это строка JSONL.
# scripts/linux_check/conflict.sh <out.jsonl>
set -euo pipefail

OUT="$1"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE=ar02-mount:local
NET=ar02c-net
SRV=ar02c-server
CLI=ar02c-client
docker build -q -t "$IMAGE" -f "$ROOT/scripts/linux_check/Dockerfile" "$ROOT" >/dev/null
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null

qdisc() { # сторона, потери в процентах
  docker exec "$1" tc qdisc change dev eth0 root netem delay 50ms loss "$2"% rate 15mbit
}

wait_mount() { # без таймаута скрипт висел бы вечно, если mount не поднялся
  for _ in $(seq 300); do
    docker exec "$CLI" mountpoint -q /work 2>/dev/null && return 0
    sleep 0.2
  done
  echo "mount не поднялся за 60 с" >&2
  docker exec "$CLI" sh -c 'cat /tmp/mount*.log' >&2 || true
  exit 1
}

start() { # журнал: путь или none
  docker rm -f "$SRV" "$CLI" >/dev/null 2>&1 || true
  docker run -d --name "$SRV" --network "$NET" --cap-add NET_ADMIN "$IMAGE" sh -c \
    "tc qdisc add dev eth0 root netem delay 50ms rate 15mbit && mkdir -p /data/pkg && \
     printf 'original\n' > /data/pkg/note.txt && \
     exec python /skill/scripts/mount.py -v serve --root /data --listen 0.0.0.0:7070 --protocol s24wb --watcher watchdog" >/dev/null
  docker run -d --name "$CLI" --network "$NET" --cap-add NET_ADMIN --cap-add SYS_ADMIN \
    --device /dev/fuse --security-opt apparmor=unconfined "$IMAGE" sh -c \
    "tc qdisc add dev eth0 root netem delay 50ms rate 15mbit && sleep infinity" >/dev/null
  mount_cmd="python /skill/scripts/mount.py -v mount --server $SRV:7070 --mountpoint /work --protocol s24wb --op-timeout 90 --journal $1"
  docker exec -d "$CLI" sh -c "$mount_cmd > /tmp/mount.log 2>&1"
  wait_mount
  docker exec "$CLI" cat /work/pkg/note.txt >/dev/null  # агент прочитал файл, буфер теплый
  sleep 1
}

# Связь рвется со стороны песочницы, и сразу запись агента, пока аренда жива.
cut_and_write() {
  docker exec "$CLI" sh -c "tc qdisc change dev eth0 root netem delay 50ms loss 100% rate 15mbit && \
    python -c \"
import json, time
t = time.time()
try:
    with open('/work/pkg/note.txt', 'w') as f:
        f.write('agent version\n')
    r = {'ok': True}
except OSError as e:
    r = {'ok': False, 'errno': e.errno}
r['dt'] = time.time() - t
open('/tmp/write.json', 'w').write(json.dumps(r))\""
  qdisc "$SRV" 100
}

report() { # сценарий, журнал
  local write user copies copy_body log
  write=$(docker exec "$CLI" cat /tmp/write.json)
  user=$(docker exec "$SRV" cat /data/pkg/note.txt)
  copies=$(docker exec "$SRV" sh -c 'ls /data/pkg | grep agent-conflict || true')
  copy_body=$(docker exec "$SRV" sh -c 'cat /data/pkg/note.txt.agent-conflict-* 2>/dev/null || true')
  log=$(docker exec "$CLI" sh -c 'grep -h -E "конфликт|человек менял|журнал|не дошла" /tmp/mount*.log 2>/dev/null | tail -5' || true)
  python3 - "$1" "$2" "$write" "$user" "$copies" "$copy_body" "$log" >> "$OUT" <<'PY'
import json, sys
scenario, journal, write, user, copies, copy_body, log = sys.argv[1:]
print(json.dumps({"scenario": scenario, "protocol": "s24wb", "journal": journal, "write": json.loads(write),
                  "user_file": user, "conflict_files": copies.split(), "conflict_body": copy_body,
                  "log": log.splitlines()}, ensure_ascii=False))
PY
  tail -1 "$OUT"
}

# --- конфликт ---------------------------------------------------------------
start /tmp/journal.jsonl
cut_and_write
sleep 2
docker exec "$SRV" sh -c "printf 'user version\n' > /data/pkg/.n && mv /data/pkg/.n /data/pkg/note.txt"
sleep 2
qdisc "$SRV" 0
qdisc "$CLI" 0
sleep 15
report conflict /tmp/journal.jsonl
docker rm -f "$SRV" "$CLI" >/dev/null

# --- падение mount, с журналом и без ------------------------------------------
for journal in /tmp/journal.jsonl none; do
  start "$journal"
  cut_and_write
  sleep 1
  docker exec "$CLI" sh -c 'pkill -9 -f "[m]ount.py -v mount" ; sleep 0.5 ; fusermount -u -z /work || true'
  if docker exec "$CLI" pgrep -f "[m]ount.py -v mount" >/dev/null; then
    echo "процесс mount пережил kill -9" >&2
    exit 1
  fi
  # Ядро держит неотправленные байты убитого процесса и досылает их само, когда связь
  # вернется. Сбрасываем и эти сокеты, как при перезапуске песочницы, иначе запись
  # доходила бы и без журнала.
  srv_ip=$(docker exec "$CLI" getent hosts "$SRV" | awk '{print $1}')
  docker exec "$CLI" ss -K dst "$srv_ip" >/dev/null
  qdisc "$SRV" 0
  qdisc "$CLI" 0
  docker exec -d "$CLI" sh -c "python /skill/scripts/mount.py -v mount --server $SRV:7070 --mountpoint /work --protocol s24wb --op-timeout 90 --journal $journal > /tmp/mount2.log 2>&1"
  wait_mount
  sleep 5
  report crash "$journal"
  docker rm -f "$SRV" "$CLI" >/dev/null
done
