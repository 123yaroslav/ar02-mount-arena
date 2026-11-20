#!/usr/bin/env bash
# Операторский замер классического протокола в условиях кампании, вне поиска.
#
# Классический протокол (кэш с уведомлениями, READDIRPLUS, файл целиком) служит ориентиром для
# разбора и исследователям не виден. Он регистрируется в операторском журнале калибровки, а не
# в журнале кампании, и меряется train-оценщиком на нужной части. Private для него оператор
# меряет только после private-серии кампании.
#
# reference_protocol.sh train public
set -euo pipefail

ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
OP="$ROOT/operator"
C="$OP/calibration-c"
PROJECT="${AR02_PROJECT:-$HOME/Desktop/agentic llm практика}"
CDIR="$RELEASE/cases/ar02/campaigns/ar02-main-20261112"
NET=ar02-net
VOLUME=ar02-calibration
IMAGE=arena-evaluator:local
RELEASE_ID=ar02-calibration-20261112
CONDITIONS=ar02-v2-arena-runner-9slots

cli() {
  docker run --rm --network "$NET" --user 10001:10001 \
    --mount "type=volume,source=$VOLUME,target=/search" \
    -v "$C:$C" -v "$OP/data:$OP/data:ro" -v "$OP/secrets/train-token:/run/arena/token:ro" \
    "$IMAGE" python -m "$@"
}

serve() {
  local split="$1" name="cal-$1"
  mkdir -p "$C/state-$split-arena-refs"; chmod 700 "$C/state-$split-arena-refs"
  docker rm -f "ar02c-$name" >/dev/null 2>&1 || true
  docker run -d --name "ar02c-$name" --network "$NET" --network-alias "$name" \
    --init --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 256 --memory 2g --cpus 2 --tmpfs /tmp:rw,noexec,nosuid,size=128m,mode=1777 --group-add 0 \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --mount "type=volume,source=$VOLUME,target=/search,readonly" \
    -v "$C/search-control:/search-control:ro" \
    -v "$OP/data/$split.jsonl:/private/dataset.jsonl:ro" -v "$CDIR/metric:/private/metric:ro" \
    -v "$C/state-$split-arena-refs:$C/state-$split-arena-refs" -v "$OP/slots:$OP/slots" -v "$ROOT/assets:$ROOT/assets:ro" \
    -v "$OP/secrets/train-token:/run/secrets/submit-token:ro" \
    -e ARENA_DATASET_PATH=/private/dataset.jsonl -e ARENA_METRIC_PATH=/private/metric \
    -e ARENA_STATE_DIR="$C/state-$split-arena-refs" -e ARENA_TOKEN_FILE=/run/secrets/submit-token \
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

if [ ! -d "$C/ways/classic" ]; then
  rsync -a --delete --exclude __pycache__ "$PROJECT/case/ways/classic/" "$C/ways/classic/"
  cli evaluator.search --journal /search/calibration.sqlite3 propose --directory "$C/ways/classic" --parent S01 \
    --hypothesis 'Ориентир для разбора, классический протокол в условиях кампании' \
    --change 'кэш с уведомлениями сервера, READDIRPLUS, файл до 1 МБ целиком' >/dev/null
fi
CAND=$(cli evaluator.search --journal /search/calibration.sqlite3 export | python3 -c "
import json,sys; d=json.load(sys.stdin); print([c['candidate_id'] for c in d['candidates'] if c['change'].startswith('кэш с уведомлениями')][0])")

for split in "$@"; do
  serve "$split"
  sleep 4
  m="classic-$split"
  e=$(cli evaluator.train submit --url "http://cal-$split:8080" --token-file /run/arena/token --journal /search/calibration.sqlite3 \
      --candidate "$CAND" --measurement "$m" --dataset "ar02-v2-$split-reference" --conditions "$CONDITIONS" \
      --train-data "$OP/data/$split.jsonl" | python3 -c "import json,sys; print(json.load(sys.stdin)['evaluation_id'])")
  until [ "$(cli evaluator.train status --url "http://cal-$split:8080" --token-file /run/arena/token --evaluation-id "$e" \
      | python3 -c "import json,sys; print(json.load(sys.stdin)['status'])")" != RUNNING ]; do sleep 15; done
  cli evaluator.train result --url "http://cal-$split:8080" --token-file /run/arena/token --evaluation-id "$e" --measurement "$m" \
    --journal /search/calibration.sqlite3 --output "$C/results/$m.json" >/dev/null
  python3 -c "import json; d=json.load(open('$C/results/$m.json')); print('$m', d['status'], d['metrics'].get('score'))"
  docker rm -f "ar02c-cal-$split" >/dev/null
done
