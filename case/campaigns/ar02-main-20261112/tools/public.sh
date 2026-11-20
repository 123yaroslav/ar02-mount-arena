#!/usr/bin/env bash
# Публичная проверка одного зарегистрированного кандидата.
#
#   tools/public.sh <solution_id> [метка]
#
# Каталог кандидата всегда берется из журнала через `restore`: рабочие каталоги
# правятся между версиями, а оценивать надо точный зарегистрированный снимок.
# Порядок: begin непосредственно перед отправкой, pack, submit, wait, finish.
set -euo pipefail

SID="${1:?solution_id}"
TAG="${2:-$SID}"
JOURNAL=/search/search.sqlite3
BOARD=/workspace/cases/ar02/campaigns/ar02-main-20261112/board
URL=http://public-evaluator:8080
TOKEN=/run/arena/public-token
MID="public-${TAG}-all"
SNAP=$(mktemp -d "/tmp/snap-${SID}-XXXXXX")

cd /workspace

uv run python -m evaluator.search --journal "$JOURNAL" restore \
  --candidate "$SID" --directory "$SNAP/$SID" >/dev/null

uv run python -m evaluator.search --journal "$JOURNAL" begin \
  --id "$MID" --candidate "$SID" --split public \
  --dataset ar02-v2-public --subset all \
  --conditions ar02-v2-arena-runner-9slots --job "$URL" >/dev/null

rm -f "${BOARD}/${MID}-bundle.json" "${BOARD}/${MID}-status.json"
uv run python -m evaluator.client pack \
  --candidate "${SID}=${SNAP}/${SID}" --output "${BOARD}/${MID}-bundle.json" >/dev/null

# Публичный сервис отвечает 503, когда общий пул слотов занят. Это не отказ оценки:
# begin уже сделан, поэтому повторяем отправку с паузой, а не бросаем измерение.
EVID=""
for attempt in 1 2 3 4 5 6 7 8; do
  if OUT=$(uv run python -m evaluator.client submit \
      --bundle "${BOARD}/${MID}-bundle.json" --url "$URL" --token-file "$TOKEN" 2>&1); then
    EVID=$(printf '%s' "$OUT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["evaluation_id"])')
    break
  fi
  case "$OUT" in
    *"503"*) sleep $((attempt * 30)) ;;
    *) echo "submit failed: $OUT" >&2; break ;;
  esac
done
if [ -z "$EVID" ]; then
  rm -rf "$SNAP"
  uv run python -m evaluator.search --journal "$JOURNAL" finish \
    --id "$MID" --error evaluation_failed >/dev/null
  echo "{\"candidate\": \"$SID\", \"status\": \"submit_failed\"}"
  exit 3
fi

uv run python -m evaluator.client wait --url "$URL" --token-file "$TOKEN" \
  --evaluation-id "$EVID" --output "${BOARD}/${MID}-status.json" \
  --poll-seconds 20 --timeout 7200 >/dev/null || true

SCORE=$(python3 - "$BOARD/${MID}-status.json" "$SID" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
if d.get("status") != "complete":
    print("ERROR")
    raise SystemExit(0)
print(next(s["score"] for s in d["scores"] if s["candidate_id"] == sys.argv[2]))
PY
)

rm -rf "$SNAP"

if [ "$SCORE" = "ERROR" ]; then
  uv run python -m evaluator.search --journal "$JOURNAL" finish \
    --id "$MID" --error evaluation_failed >/dev/null
  echo "{\"candidate\": \"$SID\", \"status\": \"failed\"}"
  exit 3
fi

uv run python -m evaluator.search --journal "$JOURNAL" finish --id "$MID" --score "$SCORE" >/dev/null
echo "{\"candidate\": \"$SID\", \"status\": \"complete\", \"public_score\": $SCORE}"
