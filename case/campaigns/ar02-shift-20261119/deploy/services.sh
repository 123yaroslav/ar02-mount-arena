#!/usr/bin/env bash
# Оценщики train, public, private и gateway модели исследователей AR-02 в контейнерах Docker Desktop.
#
# Решатель и метрика без модели. Каждый пример исполняет одноразовый контейнер arena-runner:local
# без сети, его запускает оценщик через сокет Docker. Канонический журнал лежит на именованном
# томе ar02-search внутри Linux VM Docker Desktop, потому что блокировки SQLite не проходят
# между macOS и контейнером. Оценщики читают журнал только для чтения, исследователь пишет.
# Состояние, данные и материалы смонтированы по тем же абсолютным путям, что на хосте,
# чтобы демон Docker нашел их при запуске контейнеров runner.
#
# Третья кампания ar02-shift-20261119. Свой журнал ar02-search-r3, свое состояние оценщиков
# state-r3-*, свой release id. Train новый, train-b.jsonl с сидом 20261119, public и private прежние.
# Gateway модели общий с первыми кампаниями, его не трогаем.
#
# services.sh start|stop|status
set -euo pipefail

ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
OP="$ROOT/operator"
CAMPAIGN_ID="ar02-shift-20261119"
CDIR="$RELEASE/cases/ar02/campaigns/$CAMPAIGN_ID"
NET=ar02-net
VOLUME=ar02-search-r3
IMAGE=arena-evaluator:local
MODEL="deepseek/deepseek-v4.1-flash-1017"
MODEL_PARAMETERS='{"provider":{"order":["deepinfra/fp8","novita/fp8","gmicloud/fp8"],"allow_fallbacks":false},"reasoning_effort":"max"}'
SLOTS=9
MAXSOL=30

hardening=(--init --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges:true
  --pids-limit 256 --memory 2g --cpus 2 --tmpfs /tmp:rw,noexec,nosuid,size=128m,mode=1777)

evaluator() {
  local name="$1" split="$2"; shift 2
  local data="$OP/data/$split.jsonl"
  [ "$split" = train ] && data="$OP/data/train-b.jsonl"
  local state="$OP/state-r3-$split"
  mkdir -p "$state"; chmod 700 "$state"
  docker run -d --name "ar02-$name" --hostname "$name" --network "$NET" --network-alias "$name" \
    "${hardening[@]}" --group-add 0 \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --mount "type=volume,source=$VOLUME,target=/search,readonly" \
    -v "$ROOT/search-control-r3:/search-control:ro" \
    -v "$data:/private/dataset.jsonl:ro" \
    -v "$CDIR/metric:/private/metric:ro" \
    -v "$state:$state" -v "$OP/slots:$OP/slots" -v "$ROOT/assets:$ROOT/assets:ro" \
    -v "$OP/secrets/$split-token:/run/secrets/submit-token:ro" \
    -e ARENA_DATASET_PATH=/private/dataset.jsonl -e ARENA_METRIC_PATH=/private/metric \
    -e ARENA_STATE_DIR="$state" -e ARENA_TOKEN_FILE=/run/secrets/submit-token \
    -e ARENA_RUNNER_IMAGE=arena-runner:local -e ARENA_RELEASE_ID="$CAMPAIGN_ID" \
    -e ARENA_USES_MODEL=false -e ARENA_RUNNER_NETWORK=none -e ARENA_MODEL= -e ARENA_MODEL_BASE_URL= \
    -e ARENA_ASSETS_DIR="$ROOT/assets" -e ARENA_SLOT_DIR="$OP/slots" -e ARENA_EXECUTION_SLOTS="$SLOTS" \
    -e ARENA_SEARCH_MODE=campaign -e ARENA_SEARCH_JOURNAL=/search/search.sqlite3 \
    -e ARENA_SEARCH_MAX_SOLUTIONS="$MAXSOL" -e ARENA_SEARCH_STOP_PATH=/search-control/stop.json \
    -e ARENA_FINALISTS=4 -e ARENA_OUTPUT_COUNT=2 -e ARENA_TRAIN_TRACKING=false \
    "$@"
}

start() {
  docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null
  mkdir -p "$ROOT/search-control-r3"
  docker volume inspect "$VOLUME" >/dev/null 2>&1 || { echo "нет тома $VOLUME, сначала init журнала"; exit 1; }
  evaluator train-evaluator train \
    -e ARENA_CAMPAIGN_ID="$CAMPAIGN_ID" -e ARENA_CASE_ID=ar02 \
    -e ARENA_DATASET_ID=ar02-v2-train-b -e ARENA_CONDITIONS_ID=ar02-v2-arena-runner-9slots \
    "$IMAGE" python -m evaluator.train serve --host 0.0.0.0 --port 8080 >/dev/null
  evaluator public-evaluator public -e ARENA_SPLIT=public "$IMAGE" python -m evaluator >/dev/null
  evaluator private-evaluator private -e ARENA_SPLIT=private "$IMAGE" python -m evaluator >/dev/null
  mkdir -p "$OP/research-usage" "$OP/research-traces"; chmod 700 "$OP/research-usage" "$OP/research-traces"
  docker inspect ar02-researcher-gateway >/dev/null 2>&1 || docker run -d --name ar02-researcher-gateway --hostname researcher-gateway --network "$NET" \
    --network-alias researcher-gateway "${hardening[@]}" \
    -v "$HOME/.ar02/openrouter.key:/run/secrets/model-api-key:ro" \
    -v "$OP/research-usage:/usage" -v "$OP/research-traces:/traces" \
    -e MODEL_BASE_URL=https://openrouter.ai/api/v1 -e MODEL_NAME="$MODEL" \
    -e MODEL_API_KEY_FILE=/run/secrets/model-api-key -e MODEL_PARAMETERS_JSON="$MODEL_PARAMETERS" \
    -e MODEL_USAGE_DIR=/usage -e MODEL_TRACE_DIR=/traces \
    "$IMAGE" python -m evaluator.gateway >/dev/null
  status
}

stop() {
  for c in ar02-train-evaluator ar02-public-evaluator ar02-private-evaluator; do
    docker rm -f "$c" >/dev/null 2>&1 && echo "остановлен $c" || true
  done
}

status() {
  sleep 3
  docker ps -a --filter name=ar02- --format '{{.Names}} {{.Status}}'
  docker run --rm --network "$NET" "$IMAGE" python -c "
import urllib.request
for host, port in (('train-evaluator',8080),('public-evaluator',8080),('private-evaluator',8080),('researcher-gateway',8081)):
    try: print(host, urllib.request.urlopen(f'http://{host}:{port}/healthz', timeout=5).read().decode())
    except Exception as e: print(host, 'нет ответа', e)
"
}

case "${1:-status}" in start) start ;; stop) stop ;; status) status ;; *) echo "start|stop|status"; exit 2 ;; esac
