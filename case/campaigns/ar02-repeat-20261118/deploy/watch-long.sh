#!/usr/bin/env bash
# Сторож второй кампании. Пишет состояние в operator/logs/progress.log и завершается при событии,
# на которое оператору надо посмотреть: исследователь остановился, мало денег, три новых
# решения в журнале или прошло 40 минут.
set -uo pipefail
OP="$HOME/ar02-arena/operator"
LOG="$OP/logs/progress-r2.log"
RUN=$(tail -1 "$OP/researcher-r2/runs.txt" | awk '{print $5}')

journal() {
  docker run --rm --user 10001:10001 --mount type=volume,source=ar02-search-r2,target=/search,readonly \
    arena-evaluator:local python -m evaluator.search --journal /search/search.sqlite3 status 2>/dev/null \
    | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['proposed'], d['completed_measurements'], len(d['running']), d['stopped'], bool(d['finalization']))" 2>/dev/null || echo "? ? ? ? ?"
}
credits() {
  curl -s -m 20 -H "Authorization: Bearer $(cat "$HOME/.ar02/openrouter.key")" https://openrouter.ai/api/v1/credits \
    | python3 -c "import json,sys; d=json.load(sys.stdin)['data']; print(round(d['total_credits']-d['total_usage'],3))" 2>/dev/null || echo "?"
}
keyspend() {
  curl -s -m 20 -H "Authorization: Bearer $(cat "$HOME/.ar02/openrouter.key")" https://openrouter.ai/api/v1/key \
    | python3 -c "import json,sys; print(round(json.load(sys.stdin)['data']['usage'],3))" 2>/dev/null || echo "?"
}
usage() {
  python3 -c "import json; d=json.load(open('$OP/research-usage/$RUN.json')); print(d['attempts'], d['prompt_tokens'], d['completion_tokens'], d['unreported_attempts'])" 2>/dev/null || echo "? ? ? ?"
}

read -r start_prop _ <<<"$(journal)"
start=$(date +%s)
while true; do
  read -r prop done running stopped final <<<"$(journal)"
  money=$(credits)
  state=$(docker inspect -f '{{.State.Status}}' ar02-researcher-r2 2>/dev/null || echo missing)
  line="$(date '+%m-%d %H:%M') researcher=$state proposed=$prop measured=$done running=$running stopped=$stopped finalized=$final usage(attempts,in,out,unrep)=$(usage | tr ' ' ',') credits=$money key_spend=$(keyspend)"
  echo "$line" >> "$LOG"
  if [ "$state" != running ]; then echo "СОБЫТИЕ исследователь $state | $line"; exit 0; fi
  if [ "$final" = "True" ]; then echo "СОБЫТИЕ финализация | $line"; exit 0; fi
  if [ "$money" != "?" ] && python3 -c "import sys; sys.exit(0 if float('$money') < 14.0 else 1)"; then echo "СОБЫТИЕ мало денег | $line"; exit 0; fi
  if [ "$prop" != "?" ] && [ "$start_prop" != "?" ] && [ $((prop - start_prop)) -ge 6 ]; then echo "СОБЫТИЕ новые решения | $line"; exit 0; fi
  if [ $(( $(date +%s) - start )) -ge 7200 ]; then echo "СОБЫТИЕ прошло два часа | $line"; exit 0; fi
  sleep 240
done
