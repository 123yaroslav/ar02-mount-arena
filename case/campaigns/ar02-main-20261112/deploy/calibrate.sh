#!/usr/bin/env bash
# Операторская калибровка эталонов AR-02 в условиях кампании, до первого решения.
#
# Два прогона baseline на train, public и private через train-оценщик арены в тех же
# контейнерах и с тем же пулом из 9 слотов, что в кампании. Отдельный журнал на томе
# ar02-calibration, отдельное состояние. Допуск private кампании не расходуется: это
# операторский контур, а не private-серия. Результаты по примерам нужны только для
# пересчета эталонов скриптом recompute_references.py.
set -euo pipefail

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

mkdir -p "$C/results" "$C/ways" "$C/search-control"
docker network inspect "$NET" >/dev/null 2>&1 || docker network create "$NET" >/dev/null
docker volume inspect "$VOLUME" >/dev/null 2>&1 || docker volume create "$VOLUME" >/dev/null

cli() {
  docker run --rm --network "$NET" --user 10001:10001 \
    --mount "type=volume,source=$VOLUME,target=/search" \
    -v "$C:$C" -v "$OP/data:$OP/data:ro" -v "$OP/secrets/train-token:/run/arena/token:ro" \
    "$IMAGE" python -m "$@"
}

serve() {
  local name="$1" split="$2"
  mkdir -p "$C/state-$split"; chmod 700 "$C/state-$split"
  docker run -d --name "ar02c-$name" --network "$NET" --network-alias "$name" \
    --init --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 256 --memory 2g --cpus 2 --tmpfs /tmp:rw,noexec,nosuid,size=128m,mode=1777 --group-add 0 \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --mount "type=volume,source=$VOLUME,target=/search,readonly" \
    -v "$C/search-control:/search-control:ro" \
    -v "$OP/data/$split.jsonl:/private/dataset.jsonl:ro" -v "$CDIR/metric:/private/metric:ro" \
    -v "$C/state-$split:$C/state-$split" -v "$OP/slots:$OP/slots" -v "$ROOT/assets:$ROOT/assets:ro" \
    -v "$OP/secrets/train-token:/run/secrets/submit-token:ro" \
    -e ARENA_DATASET_PATH=/private/dataset.jsonl -e ARENA_METRIC_PATH=/private/metric \
    -e ARENA_STATE_DIR="$C/state-$split" -e ARENA_TOKEN_FILE=/run/secrets/submit-token \
    -e ARENA_RUNNER_IMAGE=arena-runner:local -e ARENA_RELEASE_ID="$RELEASE_ID" \
    -e ARENA_USES_MODEL=false -e ARENA_RUNNER_NETWORK=none -e ARENA_MODEL= -e ARENA_MODEL_BASE_URL= \
    -e ARENA_ASSETS_DIR="$ROOT/assets" -e ARENA_SLOT_DIR="$OP/slots" -e ARENA_EXECUTION_SLOTS=9 \
    -e ARENA_SEARCH_MODE=campaign -e ARENA_SEARCH_JOURNAL=/search/calibration.sqlite3 \
    -e ARENA_SEARCH_MAX_SOLUTIONS=10 -e ARENA_SEARCH_STOP_PATH=/search-control/stop.json \
    -e ARENA_FINALISTS=4 -e ARENA_OUTPUT_COUNT=2 -e ARENA_TRAIN_TRACKING=false \
    -e ARENA_CAMPAIGN_ID="$RELEASE_ID" -e ARENA_CASE_ID=ar02 \
    -e ARENA_DATASET_ID="ar02-v2-$split-reference" -e ARENA_CONDITIONS_ID="$CONDITIONS" \
    "$IMAGE" python -m evaluator.train serve --host 0.0.0.0 --port 8080 >/dev/null
}

measure() {
  local split="$1" cand="$2" m="ref-$1-$2" url="http://cal-$1:8080" e status
  e=$(cli evaluator.train submit --url "$url" --token-file /run/arena/token --journal /search/calibration.sqlite3 \
      --candidate "$cand" --measurement "$m" --dataset "ar02-v2-$split-reference" --conditions "$CONDITIONS" \
      --train-data "$OP/data/$split.jsonl" | python3 -c "import json,sys; print(json.load(sys.stdin)['evaluation_id'])")
  while true; do
    status=$(cli evaluator.train status --url "$url" --token-file /run/arena/token --evaluation-id "$e" \
      | python3 -c "import json,sys; print(json.load(sys.stdin)['status'])")
    [ "$status" != RUNNING ] && break
    sleep 15
  done
  cli evaluator.train result --url "$url" --token-file /run/arena/token --evaluation-id "$e" --measurement "$m" \
    --journal /search/calibration.sqlite3 --output "$C/results/$m.json" >/dev/null
  echo "$(date '+%H:%M:%S') $m $status"
}

if [ ! -f "$C/initialized" ]; then
  cli evaluator.search --journal /search/calibration.sqlite3 init --max-solutions 10 >/dev/null
  rsync -a --delete "$RELEASE/cases/ar02/ways/baseline/" "$C/ways/baseline-a/"
  rsync -a --delete "$RELEASE/cases/ar02/ways/baseline/" "$C/ways/baseline-b/"
  printf '\nКопия для второго замера эталона, код тот же.\n' >> "$C/ways/baseline-b/README.md"
  cli evaluator.search --journal /search/calibration.sqlite3 propose --directory "$C/ways/baseline-a" \
    --hypothesis 'Эталон, первый прогон baseline в условиях кампании' --change 'baseline без изменений' >/dev/null
  cli evaluator.search --journal /search/calibration.sqlite3 propose --directory "$C/ways/baseline-b" --parent S01 \
    --hypothesis 'Эталон, второй прогон baseline в условиях кампании' --change 'строка в README, код тот же' >/dev/null
  touch "$C/initialized"
fi

for split in train public private; do serve "cal-$split" "$split"; done
sleep 5
for split in train public private; do
  for cand in S01 S02; do measure "$split" "$cand"; done
done
for split in train public private; do docker rm -f "ar02c-cal-$split" >/dev/null; done
echo "калибровка завершена"
