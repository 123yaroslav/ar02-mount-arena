#!/usr/bin/env bash
# Публичная проверка набора кандидатов с ограничением параллелизма.
#   tools/public-batch.sh <параллелизм> <SID=dir> [SID=dir ...]
set -uo pipefail
PAR="${1:?parallelism}"; shift
BOARD=/workspace/cases/ar02/campaigns/ar02-main-20261112/board
mkdir -p "$BOARD/public-logs"
export BOARD

run_one() {
  local spec="$1"
  local sid="${spec%%=*}"
  local dir="${spec#*=}"
  local tag
  tag=$(echo "$sid" | tr 'A-Z' 'a-z')
  /workspace/cases/ar02/campaigns/ar02-main-20261112/tools/public.sh \
    "$sid" "$dir" "$tag" > "$BOARD/public-logs/${sid}.json" 2> "$BOARD/public-logs/${sid}.err"
}
export -f run_one

printf '%s\n' "$@" | xargs -P "$PAR" -I{} bash -c 'run_one "$@"' _ {}

for spec in "$@"; do
  sid="${spec%%=*}"
  echo "--- $sid"
  cat "$BOARD/public-logs/${sid}.json" 2>/dev/null || echo "(нет файла)"
done
