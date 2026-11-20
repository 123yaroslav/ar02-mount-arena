#!/usr/bin/env bash
# Полный обрыв связи на настоящем Linux. Сервер и клиент в двух контейнерах, FUSE и tc netem.
#
# Канал 100 мс и 15 Мбит/с. Пробник на стороне агента раз в 0,5 с читает fresh.txt через
# монтирование. Через CUT секунд обе стороны теряют 100% пакетов на DOWN секунд. Во время
# обрыва агент пишет свой файл, а пользователь правит fresh.txt. Потом связь возвращается.
# Итог по каждому протоколу это одна строка JSONL, ее считает outage_summary.py.
#
# scripts/linux_check/outage.sh <out.jsonl> [протоколы] [секунд обрыва, не меньше 10]
set -euo pipefail

OUT="$1"
PROTOS="${2:-s24 s24wb}"
DOWN="${3:-30}"
CUT=8
PROBE=$((CUT + DOWN + 40))
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE=ar02-mount:local
NET=ar02o-net
SRV=ar02o-server
CLI=ar02o-client
docker build -q -t "$IMAGE" -f "$ROOT/scripts/linux_check/Dockerfile" "$ROOT" >/dev/null
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null

SPEC=$(cd "$ROOT" && python3 - <<'PY'
import json
for line in open("case/dataset/train.jsonl"):
    r = json.loads(line)
    if r["id"].startswith("train-t03-grep-rtt80"):
        print(json.dumps(json.loads(r["input"])["tree"]))
        break
PY
)

qdisc() { # сторона, add или change, потери в процентах
  docker exec "$1" tc qdisc "$2" dev eth0 root netem delay 50ms loss "$3"% rate 15mbit
}
now() { docker exec "$CLI" python -c "import time; print(time.time())"; }

for proto in $PROTOS; do
  docker rm -f "$SRV" "$CLI" >/dev/null 2>&1 || true
  docker run -d --name "$SRV" --network "$NET" --cap-add NET_ADMIN "$IMAGE" sh -c \
    "python /w/materialize.py '$SPEC' /data >/tmp/tree.json && echo v0 > /data/fresh.txt && \
     exec python /skill/scripts/mount.py -v serve --root /data --listen 0.0.0.0:7070 --protocol $proto --watcher watchdog" >/dev/null
  until docker exec "$SRV" test -s /tmp/tree.json 2>/dev/null; do sleep 0.5; done
  qdisc "$SRV" add 0
  docker run -d --name "$CLI" --network "$NET" --cap-add NET_ADMIN --cap-add SYS_ADMIN \
    --device /dev/fuse --security-opt apparmor=unconfined "$IMAGE" sh -c \
    "tc qdisc add dev eth0 root netem delay 50ms rate 15mbit && \
     exec python /skill/scripts/mount.py -v mount --server $SRV:7070 --mountpoint /work --protocol $proto --op-timeout 90" >/dev/null
  until docker exec "$CLI" mountpoint -q /work 2>/dev/null; do sleep 0.2; done

  docker exec -d "$CLI" sh -c "python /w/outage_probe.py /work $PROBE > /tmp/probe.jsonl"
  sleep "$CUT"
  qdisc "$SRV" change 100
  qdisc "$CLI" change 100
  cut_at=$(now)
  sleep 3
  # запись агента во время обрыва, итог и длительность в /tmp/write.json
  docker exec -d "$CLI" python -c "
import json, time
t = time.time()
try:
    with open('/work/outage-write.txt', 'w') as f:
        f.write('written during outage\n')
    r = {'ok': True}
except OSError as e:
    r = {'ok': False, 'errno': e.errno}
r.update(t=t, dt=time.time() - t)
open('/tmp/write.json', 'w').write(json.dumps(r))"
  sleep 3
  edit_at=$(docker exec "$SRV" python -c "
import os, time
t = time.time()
open('/data/.fresh.tmp', 'w').write('edited during outage')
os.replace('/data/.fresh.tmp', '/data/fresh.txt')
print(t)")
  sleep $((DOWN - 6))
  qdisc "$SRV" change 0
  qdisc "$CLI" change 0
  restore_at=$(now)
  sleep $((PROBE - CUT - DOWN + 5))

  probe=$(docker exec "$CLI" cat /tmp/probe.jsonl)
  write=$(docker exec "$CLI" sh -c 'cat /tmp/write.json 2>/dev/null || echo "{\"pending\": true}"')
  on_server=$(docker exec "$SRV" sh -c 'cat /data/outage-write.txt 2>/dev/null || true')
  alive=$(docker exec "$CLI" mountpoint -q /work && echo true || echo false)
  log=$(docker logs "$CLI" 2>&1 | grep -E "связь|переподключ|не дошла" | tail -5 || true)
  python3 - "$proto" "$DOWN" "$cut_at" "$edit_at" "$restore_at" "$alive" "$on_server" "$write" "$probe" "$log" >> "$OUT" <<'PY'
import json, sys
proto, down, cut, edit, restore, alive, on_server, write, probe, log = sys.argv[1:]
print(json.dumps({
    "protocol": proto, "down_seconds": int(down), "cut_at": float(cut), "edit_at": float(edit),
    "restore_at": float(restore), "mount_alive": alive == "true", "write": json.loads(write),
    "write_on_server": on_server, "probe": [json.loads(l) for l in probe.splitlines() if l.strip()],
    "log": log.splitlines(),
}, ensure_ascii=False))
PY
  docker rm -f "$SRV" "$CLI" >/dev/null
done
