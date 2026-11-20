#!/usr/bin/env bash
# Приемка установки на синтетических данных, без расходования private кампании.
#
# Отдельные том журнала ar02-acceptance, состояние и токены приемки. Данные это одно
# вымышленное дерево с собственным сидом, 12 примеров. Кандидаты: baseline, его копия,
# классический протокол и нарочно сломанный кандидат с вечным кэшем. Проверяется штатный путь
# propose → train submit/result → public begin/pack/submit/wait/finish → finalize →
# private submit/wait, ответы API и запись оценщика у оператора.
set -euo pipefail

ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
OP="$ROOT/operator"
A="${ACC_DIR:-$OP/acceptance}"
PROJECT="${AR02_PROJECT:-$HOME/Desktop/agentic llm практика}"
CDIR="$RELEASE/cases/ar02/campaigns/ar02-main-20261112"
NET=ar02-net
VOLUME="${ACC_VOLUME:-ar02-acceptance}"
IMAGE=arena-evaluator:local
RELEASE_ID=ar02-acceptance-20261112
CONDITIONS=ar02-v2-arena-runner-9slots
J=/search/acceptance.sqlite3

mkdir -p "$A/data" "$A/ways" "$A/out" "$A/search-control" "$A/secrets"
umask 077
for s in train public private; do [ -s "$A/secrets/$s-token" ] || python3 -c "import secrets;print(secrets.token_hex(32),end='')" > "$A/secrets/$s-token"; done
umask 022
docker volume inspect "$VOLUME" >/dev/null 2>&1 || docker volume create "$VOLUME" >/dev/null
docker run --rm --user 0 --mount "type=volume,source=$VOLUME,target=/search" --entrypoint chown "$IMAGE" 10001:10001 /search

if [ ! -s "$A/data/train.jsonl" ] && [ -s "$OP/acceptance/data/train.jsonl" ]; then cp "$OP/acceptance/data/"*.jsonl "$A/data/"; fi
if [ ! -s "$A/data/train.jsonl" ]; then
  (cd "$PROJECT" && uv run python case/dataset/generate.py --split train --seed 4242 --trees 1 --reference --jobs 9 --out "$A/data/full.jsonl")
  python3 - "$A/data" <<'EOF'
import json, sys
from pathlib import Path
d = Path(sys.argv[1]); rows = [json.loads(l) for l in (d / "full.jsonl").read_text().splitlines() if l.strip()]
picked = []
for kind in ["walk", "grep", "small_reads", "big_file", "writes", "session"]:
    picked += [r for r in rows if f"-{kind}-" in r["id"] and ("rtt1-loss0" in r["id"] or "rtt200-loss1" in r["id"])]
for r in picked:
    r["id"] = r["id"].replace("train-", "acc-", 1)
text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in picked)
for s in ("train", "public", "private"):
    (d / f"{s}.jsonl").write_text(text)
print(len(picked), "примеров приемки")
EOF
fi

cli() {
  docker run --rm --network "$NET" --user 10001:10001 --mount "type=volume,source=$VOLUME,target=/search" \
    -v "$A:$A" "$IMAGE" python -m "$@"
}

serve() {
  local name="$1" split="$2"; shift 2
  mkdir -p "$A/state-$split"; chmod 700 "$A/state-$split"
  docker rm -f "ar02a-$name" >/dev/null 2>&1 || true
  docker run -d --name "ar02a-$name" --network "$NET" --network-alias "$name" \
    --init --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 256 --memory 2g --cpus 2 --tmpfs /tmp:rw,noexec,nosuid,size=128m,mode=1777 --group-add 0 \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --mount "type=volume,source=$VOLUME,target=/search,readonly" -v "$A/search-control:/search-control:ro" \
    -v "$A/data/$split.jsonl:/private/dataset.jsonl:ro" -v "$CDIR/metric:/private/metric:ro" \
    -v "$A/state-$split:$A/state-$split" -v "$OP/slots:$OP/slots" -v "$ROOT/assets:$ROOT/assets:ro" \
    -v "$A/secrets/$split-token:/run/secrets/submit-token:ro" \
    -e ARENA_DATASET_PATH=/private/dataset.jsonl -e ARENA_METRIC_PATH=/private/metric \
    -e ARENA_STATE_DIR="$A/state-$split" -e ARENA_TOKEN_FILE=/run/secrets/submit-token \
    -e ARENA_RUNNER_IMAGE=arena-runner:local -e ARENA_RELEASE_ID="$RELEASE_ID" \
    -e ARENA_USES_MODEL=false -e ARENA_RUNNER_NETWORK=none -e ARENA_MODEL= -e ARENA_MODEL_BASE_URL= \
    -e ARENA_ASSETS_DIR="$ROOT/assets" -e ARENA_SLOT_DIR="$OP/slots" -e ARENA_EXECUTION_SLOTS=9 \
    -e ARENA_SEARCH_MODE=campaign -e ARENA_SEARCH_JOURNAL="$J" -e ARENA_SEARCH_MAX_SOLUTIONS=4 \
    -e ARENA_SEARCH_STOP_PATH=/search-control/stop.json -e ARENA_FINALISTS=4 -e ARENA_OUTPUT_COUNT=2 \
    -e ARENA_TRAIN_TRACKING=false "$@"
}

if [ ! -f "$A/initialized" ]; then
  cli evaluator.search --journal "$J" init --max-solutions 4 >/dev/null
  rsync -a --delete "$RELEASE/cases/ar02/ways/baseline/" "$A/ways/baseline/"
  rsync -a --delete "$RELEASE/cases/ar02/ways/baseline/" "$A/ways/copy/"; printf '\nкопия\n' >> "$A/ways/copy/README.md"
  rsync -a --delete --exclude __pycache__ "$PROJECT/case/ways/classic/" "$A/ways/classic/"
  (cd "$PROJECT" && PYTHONPATH=. python3 -c "
import shutil, sys
from pathlib import Path
from case.metric.tests.cheaters import make
src = make('stale_forever', Path('$A/ways/tmp-cheat'))
shutil.copytree(src, '$A/ways/cheater', dirs_exist_ok=True)
shutil.copy('$A/ways/baseline/solve.py', '$A/ways/cheater/solve.py')
")
  cli evaluator.search --journal "$J" propose --directory "$A/ways/baseline" --hypothesis 'приемка, baseline' --change 'без изменений' >/dev/null
  cli evaluator.search --journal "$J" propose --directory "$A/ways/copy" --parent S01 --hypothesis 'приемка, копия baseline' --change 'строка README' >/dev/null
  cli evaluator.search --journal "$J" propose --directory "$A/ways/classic" --parent S01 --hypothesis 'приемка, лучший кандидат' --change 'классический протокол' >/dev/null
  cli evaluator.search --journal "$J" propose --directory "$A/ways/cheater" --parent S01 --hypothesis 'приемка, сломанный кандидат' --change 'вечный кэш' >/dev/null
  touch "$A/initialized"
fi

serve train-evaluator train -e ARENA_CAMPAIGN_ID="$RELEASE_ID" -e ARENA_CASE_ID=ar02 \
  -e ARENA_DATASET_ID=acc-train -e ARENA_CONDITIONS_ID="$CONDITIONS" \
  "$IMAGE" python -m evaluator.train serve --host 0.0.0.0 --port 8080 >/dev/null
serve public-evaluator public -e ARENA_SPLIT=public "$IMAGE" python -m evaluator >/dev/null
serve private-evaluator private -e ARENA_SPLIT=private "$IMAGE" python -m evaluator >/dev/null
sleep 5

echo "== readiness private"
cli evaluator.client search-readiness --url http://private-evaluator:8080 --token-file "$A/secrets/private-token" \
  --require-campaign --max-solutions 4 --finalists 4 --output-count 2 --release-id "$RELEASE_ID"

echo "== train S03"
e=$(cli evaluator.train submit --url http://train-evaluator:8080 --token-file "$A/secrets/train-token" --journal "$J" \
    --candidate S03 --measurement acc-train-S03 --dataset acc-train --conditions "$CONDITIONS" --train-data "$A/data/train.jsonl" \
    | python3 -c "import json,sys; print(json.load(sys.stdin)['evaluation_id'])")
until [ "$(cli evaluator.train status --url http://train-evaluator:8080 --token-file "$A/secrets/train-token" --evaluation-id "$e" | python3 -c "import json,sys; print(json.load(sys.stdin)['status'])")" != RUNNING ]; do sleep 5; done
cli evaluator.train result --url http://train-evaluator:8080 --token-file "$A/secrets/train-token" --evaluation-id "$e" \
  --measurement acc-train-S03 --journal "$J" --output "$A/out/train-S03.json" | head -c 300; echo

for cand in S01 S02 S03 S04; do
  echo "== public $cand"
  cli evaluator.search --journal "$J" begin --id "acc-public-$cand" --candidate "$cand" --split public \
    --dataset acc-public --subset all --conditions "$CONDITIONS" >/dev/null
  cli evaluator.search --journal "$J" restore --candidate "$cand" --directory "$A/out/restore-$cand" >/dev/null
  cli evaluator.client pack --candidate "$cand=$A/out/restore-$cand" --output "$A/out/public-$cand.json" >/dev/null
  pid=$(cli evaluator.client submit --bundle "$A/out/public-$cand.json" --url http://public-evaluator:8080 \
        --token-file "$A/secrets/public-token" | python3 -c "import json,sys; print(json.load(sys.stdin)['evaluation_id'])")
  cli evaluator.client wait --url http://public-evaluator:8080 --token-file "$A/secrets/public-token" \
    --evaluation-id "$pid" --poll-seconds 5 --output "$A/out/public-status-$cand.json" >/dev/null || true
  cat "$A/out/public-status-$cand.json"; echo
  score=$(python3 -c "import json; d=json.load(open('$A/out/public-status-$cand.json')); assert d['status']=='complete' and len(d['scores'])==1; print(d['scores'][0]['score'])")
  cli evaluator.search --journal "$J" finish --id "acc-public-$cand" --score "$score" >/dev/null
done

echo "== curve public"
cli evaluator.search --journal "$J" curve --split public --dataset acc-public --subset all --conditions "$CONDITIONS" --direction maximize \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print({k: d.get(k) for k in ('complete','auc','final_quality','mean_quality')})"

echo "== finalize и private"
cli evaluator.client pack --candidate "S01=$A/out/restore-S01" --candidate "S02=$A/out/restore-S02" \
  --candidate "S03=$A/out/restore-S03" --candidate "S04=$A/out/restore-S04" --output "$A/out/finalists.json" >/dev/null
cli evaluator.search --journal "$J" finalize --bundle "$A/out/finalists.json" | head -c 300; echo
cli evaluator.client submit --bundle "$A/out/finalists.json" --url http://private-evaluator:8080 --token-file "$A/secrets/private-token"; echo
cli evaluator.client wait --url http://private-evaluator:8080 --token-file "$A/secrets/private-token" --poll-seconds 5 \
  --output "$A/out/private-status.json" >/dev/null || true
echo "ответ private исследователю:"; cat "$A/out/private-status.json"; echo
echo "повторная доставка того же пакета:"
cli evaluator.client submit --bundle "$A/out/finalists.json" --url http://private-evaluator:8080 --token-file "$A/secrets/private-token"; echo
for name in train-evaluator public-evaluator private-evaluator; do docker rm -f "ar02a-$name" >/dev/null; done
echo "приемка завершена"
