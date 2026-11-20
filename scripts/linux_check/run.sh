#!/usr/bin/env bash
# Проверка навыка на Linux. Сервер и клиент в двух контейнерах, между ними tc netem.
#
# Сервер раскладывает на диск дерево train симулятора и отдает его командой serve.
# Клиент монтирует его через настоящий FUSE и гоняет нагрузку настоящими find, grep и
# чтением файлов. Задержка задана на выходе обеих сторон по половине RTT, полоса по умолчанию
# 50 Мбит/с. Переменные LOSS (проценты) и RATE (как в tc, например 5mbit) меняют потери и полосу.
# Корректность сверяется с той же командой на стороне сервера по его локальному диску.
#
# scripts/linux_check/run.sh <out.jsonl> [дерево] [протоколы] [RTT через пробел]
set -euo pipefail

OUT="$1"
TREE="${2:-t03}"
PROTOS="${3:-s24 baseline}"
RTTS="${4:-1 20 80 200}"
LOSS="${LOSS:-0}"
RATE="${RATE:-50mbit}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE=ar02-mount:local
NET=ar02m-net
docker build -q -t "$IMAGE" -f "$ROOT/scripts/linux_check/Dockerfile" "$ROOT" >/dev/null
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null

PLAN=$(cd "$ROOT" && python3 - "$TREE" <<'PY'
import json, sys
sys.path.insert(0, ".")
from mountsim.tree import build_tree
tree = sys.argv[1]
for line in open("case/dataset/train.jsonl"):
    r = json.loads(line)
    if r["id"].startswith(f"train-{tree}-grep-rtt80"):
        spec = json.loads(r["input"])["tree"]
        break
info = build_tree(spec)
small = sorted(p for p in info.text_files if info.size_of(p) < 64 * 1024)[::max(1, len(info.text_files) // 30)][:30]
print(json.dumps({"spec": spec, "big": info.big_file, "small": small, "fresh_edits": 8, "fresh_seconds": 40}))
PY
)
SPEC=$(python3 -c "import json,sys; print(json.dumps(json.loads(sys.argv[1])['spec']))" "$PLAN")

netem() { # половина RTT на выходе стороны, потери и полоса
  local half="$1"
  local loss=""
  [ "$LOSS" != "0" ] && loss="loss ${LOSS}%"
  echo "tc qdisc add dev eth0 root netem delay ${half}ms $loss rate $RATE"
}

start_client() { # свежая сессия монтирования, время до готовности в MOUNT_S
  docker rm -f ar02m-client >/dev/null 2>&1 || true
  docker run -d --name ar02m-client --network "$NET" --cap-add NET_ADMIN --cap-add SYS_ADMIN \
    --device /dev/fuse --security-opt apparmor=unconfined "$IMAGE" sh -c \
    "$(netem "$2") && exec python /skill/scripts/mount.py -v mount --server ar02m-server:7070 --mountpoint /work --protocol $1" >/dev/null
  local t0
  t0=$(python3 -c "import time; print(time.time())")
  until docker exec ar02m-client mountpoint -q /work 2>/dev/null; do sleep 0.2; done
  MOUNT_S=$(python3 -c "import time; print(round(time.time()-$t0, 2))")
}

for proto in $PROTOS; do
  for rtt in $RTTS; do
    half=$(python3 -c "print($rtt/2)")
    docker rm -f ar02m-server ar02m-client >/dev/null 2>&1 || true
    docker run -d --name ar02m-server --network "$NET" --cap-add NET_ADMIN "$IMAGE" sh -c \
      "$(netem "$half") && python /w/materialize.py '$SPEC' /data >/tmp/tree.json && \
       exec python /skill/scripts/mount.py -v serve --root /data --listen 0.0.0.0:7070 --protocol $proto --watcher watchdog" >/dev/null
    for _ in $(seq 1 120); do
      docker exec ar02m-server test -s /tmp/tree.json 2>/dev/null && break
      [ "$(docker inspect -f '{{.State.Running}}' ar02m-server)" = true ] || { docker logs ar02m-server | tail -5; exit 1; }
      sleep 0.5
    done
    start_client "$proto" "$half"
    mount_s=$MOUNT_S
    # RTT по отказу в соединении на закрытый порт, сессию монтирования это не трогает
    ping_ms=$(docker exec ar02m-client python -c "
import socket,time
best=1e9
for _ in range(5):
    t=time.monotonic()
    try: socket.create_connection(('ar02m-server',7071),timeout=5).close()
    except OSError: pass
    best=min(best,time.monotonic()-t)
print(round(best*1000,1))")
    first=1
    for phase in ${PHASES-walk grep small_reads big_file writes}; do
      # Каждая фаза в своей сессии, как сценарий в симуляторе. Буфер прошлой фазы не помогает.
      [ "$first" = 1 ] || start_client "$proto" "$half"
      first=0
      line=$(docker exec ar02m-client python /w/workload.py "$phase" /work "$PLAN")
      ref=""
      if [ "$phase" != "writes" ]; then
        ref=$(docker exec ar02m-server python /w/workload.py "$phase" /data "$PLAN")
      fi
      python3 - "$line" "$ref" "$proto" "$rtt" "$TREE" "$mount_s" "$ping_ms" "$LOSS" "$RATE" >> "$OUT" <<'PY'
import json, sys
line, ref, proto, rtt, tree, mount_s, ping, loss, rate = sys.argv[1:]
r = json.loads(line)
r.update({"protocol": proto, "rtt_ms": float(rtt), "loss": float(loss), "rate": rate, "tree": tree,
          "mount_seconds": float(mount_s), "connect_ms": float(ping)})
if ref:
    q = json.loads(ref)
    r["local_seconds"] = q["seconds"]
    r["same_as_local"] = r.get("digest") == q.get("digest")
print(json.dumps(r))
PY
      tail -1 "$OUT"
    done
    docker exec ar02m-server sh -c 'test -f /data/agent_out/run.log && ls /data/agent_out | wc -l' | sed 's/^/записи на стороне пользователя, файлов /' || true
    start_client "$proto" "$half"
    docker exec -d ar02m-server python /w/editor.py /data 8 1.5
    line=$(docker exec ar02m-client python /w/workload.py fresh /work "$PLAN")
    python3 -c "import json,sys; r=json.loads(sys.argv[1]); r.update(protocol='$proto', rtt_ms=float($rtt), loss=float($LOSS), rate='$RATE', tree='$TREE'); print(json.dumps(r))" "$line" >> "$OUT"
    tail -1 "$OUT"
    docker logs ar02m-client 2>&1 | grep -i -E "error|traceback" | head -5 || true
    docker rm -f ar02m-server ar02m-client >/dev/null
  done
done
