#!/usr/bin/env bash
# Операторская проверка шума процессорного времени после кампании, вне поиска.
#
# На private S24 обогнал S26 на 5.6%, и три четверти разрыва пришлись на walk, где время
# это только процессор. На train и public разрыв по walk был 2-4%. Скрипт регистрирует
# оба снимка в операторском журнале калибровки и дважды гоняет их одновременно на 64
# примерах walk из train, каждый круг со своим каталогом состояния, как private гонял
# финалистов параллельно.
#
# noise_walk.sh <каталог со снимками S24 и S26>
set -euo pipefail

SNAP="$1"
ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
OP="$ROOT/operator"
C="$OP/calibration-c"
CDIR="$RELEASE/cases/ar02/campaigns/ar02-main-20261112"
NET=ar02-net
VOLUME=ar02-calibration
IMAGE=arena-evaluator:local
RELEASE_ID=ar02-calibration-20261112
CONDITIONS=ar02-v2-arena-runner-9slots
N="$C/noise"
mkdir -p "$N" "$C/results"

cli() {
  docker run --rm --network "$NET" --user 10001:10001 \
    --mount "type=volume,source=$VOLUME,target=/search" \
    -v "$C:$C" -v "$OP/data:$OP/data:ro" -v "$OP/secrets/train-token:/run/arena/token:ro" \
    "$IMAGE" python -m "$@"
}

serve() {
  local state="$1"
  mkdir -p "$state"; chmod 700 "$state"
  docker rm -f ar02c-noise >/dev/null 2>&1 || true
  docker run -d --name ar02c-noise --network "$NET" --network-alias noise \
    --init --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 256 --memory 2g --cpus 2 --tmpfs /tmp:rw,noexec,nosuid,size=128m,mode=1777 --group-add 0 \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --mount "type=volume,source=$VOLUME,target=/search,readonly" \
    -v "$C/search-control:/search-control:ro" \
    -v "$OP/data/train.jsonl:/private/dataset.jsonl:ro" -v "$CDIR/metric:/private/metric:ro" \
    -v "$state:$state" -v "$OP/slots:$OP/slots" -v "$ROOT/assets:$ROOT/assets:ro" \
    -v "$OP/secrets/train-token:/run/secrets/submit-token:ro" \
    -e ARENA_DATASET_PATH=/private/dataset.jsonl -e ARENA_METRIC_PATH=/private/metric \
    -e ARENA_STATE_DIR="$state" -e ARENA_TOKEN_FILE=/run/secrets/submit-token \
    -e ARENA_RUNNER_IMAGE=arena-runner:local -e ARENA_RELEASE_ID="$RELEASE_ID" \
    -e ARENA_USES_MODEL=false -e ARENA_RUNNER_NETWORK=none -e ARENA_MODEL= -e ARENA_MODEL_BASE_URL= \
    -e ARENA_ASSETS_DIR="$ROOT/assets" -e ARENA_SLOT_DIR="$OP/slots" -e ARENA_EXECUTION_SLOTS=9 \
    -e ARENA_SEARCH_MODE=campaign -e ARENA_SEARCH_JOURNAL=/search/calibration.sqlite3 \
    -e ARENA_SEARCH_MAX_SOLUTIONS=10 -e ARENA_SEARCH_STOP_PATH=/search-control/stop.json \
    -e ARENA_FINALISTS=4 -e ARENA_OUTPUT_COUNT=2 -e ARENA_TRAIN_TRACKING=false \
    -e ARENA_CAMPAIGN_ID="$RELEASE_ID" -e ARENA_CASE_ID=ar02 \
    -e ARENA_DATASET_ID=ar02-v2-train-reference -e ARENA_CONDITIONS_ID="$CONDITIONS" \
    "$IMAGE" python -m evaluator.train serve --host 0.0.0.0 --port 8080 >/dev/null
}

python3 - "$OP/data/train.jsonl" > "$N/train-walk.jsonl" <<'PY'
import json, sys
for line in open(sys.argv[1]):
    if line.strip() and json.loads(json.loads(line)["input"])["scenario"]["kind"] == "walk":
        print(line.rstrip("\n"))
PY

cand_of() {
  cli evaluator.search --journal /search/calibration.sqlite3 export | python3 -c "
import json,sys; d=json.load(sys.stdin); print([c['candidate_id'] for c in d['candidates'] if c['change']=='снимок $1 из журнала кампании без изменений'][0])"
}

for s in S24 S26; do
  if [ ! -d "$C/ways/final-$s" ]; then
    rsync -a --exclude __pycache__ "$SNAP/$s/" "$C/ways/final-$s/"
    cli evaluator.search --journal /search/calibration.sqlite3 propose --directory "$C/ways/final-$s" --parent S01 \
      --hypothesis "Проверка шума процессора на walk, снимок финалиста $s" --change "снимок $s из журнала кампании без изменений" >/dev/null
  fi
  cand_of "$s" > "$N/cand-$s"
done

# Сервер приводит порядок примеров к своему и кэширует оценку по снимку и составу, а журнал
# не дает мерить кандидата дважды на одном составе. Поэтому в круге r из 64 примеров walk
# выброшен пример номер r, состав каждый раз новый, а заявки обоих кандидатов идут сразу.
ROUNDS="${ROUNDS:-5 6 7}"
serve "$N/${STATE:-state-noise2}"
sleep 4
for round in $ROUNDS; do
  python3 - "$N/train-walk.jsonl" "$round" > "$N/train-walk-d$round.jsonl" <<'PY'
import sys
lines = open(sys.argv[1]).read().splitlines()
k = int(sys.argv[2])
print("\n".join(lines[:k] + lines[k + 1:]))
PY
  for s in S24 S26; do
    : > "$N/ev-$s"
    for attempt in 1 2 3 4 5; do
      cli evaluator.train submit --url http://noise:8080 --token-file /run/arena/token --journal /search/calibration.sqlite3 \
        --candidate "$(cat "$N/cand-$s")" --measurement "noise-$s-d$round" --dataset ar02-v2-train-reference \
        --conditions "$CONDITIONS" --train-data "$N/train-walk-d$round.jsonl" 2>/dev/null \
        | python3 -c "import json,sys; print(json.load(sys.stdin)['evaluation_id'])" > "$N/ev-$s" 2>/dev/null || true
      [ -s "$N/ev-$s" ] && break
      sleep 3
    done
    [ -s "$N/ev-$s" ] || { echo "заявка $s круг $round не принята"; exit 1; }
  done
  for s in S24 S26; do
    until [ "$(cli evaluator.train status --url http://noise:8080 --token-file /run/arena/token --evaluation-id "$(cat "$N/ev-$s")" \
        | python3 -c "import json,sys; print(json.load(sys.stdin)['status'])")" != RUNNING ]; do sleep 10; done
    cli evaluator.train result --url http://noise:8080 --token-file /run/arena/token --evaluation-id "$(cat "$N/ev-$s")" \
      --measurement "noise-$s-d$round" --journal /search/calibration.sqlite3 --output "$C/results/noise-$s-d$round.json" >/dev/null
    python3 -c "import json; d=json.load(open('$C/results/noise-$s-d$round.json')); print('$s', 'круг $round', d['status'], round(d['metrics']['score'], 2))"
  done
done
docker rm -f ar02c-noise >/dev/null
