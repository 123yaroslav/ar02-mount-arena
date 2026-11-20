#!/usr/bin/env bash
# Запуск поиска AR-02 по start.md кампании: контроллер evaluator.research и Hermes в контейнере.
#
# Исследователь видит чистый /workspace, журнал /search на томе ar02-search, симулятор /assets
# только для чтения, адреса оценщиков и submit-токены. Ключа модели, закрытых данных, сидов
# и сокета Docker у него нет. Модельные вызовы идут через gateway с отдельным учетным scope.
# Повторный запуск продолжает тот же журнал, контроллер сам восстанавливает состояние.
set -euo pipefail

ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
OP="$ROOT/operator"
WS="$ROOT/workspace-r2"
CAMPAIGN_ID="ar02-repeat-20261118"
DEPLOY="$RELEASE/cases/ar02/campaigns/$CAMPAIGN_ID/deploy"
MODEL="deepseek/deepseek-v4.1-flash-1017"
NAME="${1:-ar02-researcher-r2}"

[ -d "$WS/cases/ar02" ] || { echo "нет $WS, сначала deploy/workspace.sh"; exit 1; }
docker inspect ar02-private-evaluator >/dev/null 2>&1 || { echo "оценщики не запущены, сначала services.sh start"; exit 1; }

RUN=$(python3 -c "import uuid; print(uuid.uuid4())")
CAP=$(cd "$RELEASE" && .venv/bin/python -c "from pathlib import Path; from evaluator.usage import create_usage; print(create_usage(Path('$OP/research-usage'), '$RUN'))")
mkdir -p "$OP/researcher-r2"
umask 077
python3 - "$OP/researcher-r2/model-access.json" "$RUN" "$CAP" "$MODEL" <<'EOF'
import json, sys
path, run, cap, model = sys.argv[1:]
json.dump({"model_base_url": f"http://researcher-gateway:8081/runs/{run}/{cap}/v1", "api_key": "arena",
           "model": model, "parameters": {"reasoning_effort": "max"}}, open(path, "w"))
EOF
echo "$(date '+%Y-%m-%d %H:%M:%S') $NAME run_id $RUN" >> "$OP/researcher-r2/runs.txt"

docker run -d --name "$NAME" --network ar02-net --user 10001:10001 \
  --memory 6g --cpus 4 --pids-limit 1024 --cap-drop ALL --security-opt no-new-privileges:true \
  -w /workspace -v "$WS:/workspace" \
  --mount "type=volume,source=ar02-search-r2,target=/search" \
  -v "$ROOT/assets:/assets:ro" \
  -v "$OP/researcher-r2/model-access.json:/run/arena/model-access.json:ro" \
  -v "$OP/secrets/train-token:/run/arena/train-token:ro" \
  -v "$OP/secrets/public-token:/run/arena/public-token:ro" \
  -v "$OP/secrets/private-token:/run/arena/private-token:ro" \
  -v "$DEPLOY/hermes.yaml:/opt/profile/hermes.yaml:ro" \
  arena-hermes:local \
  --model "$MODEL" --config-file /opt/profile/hermes.yaml \
  --credentials-file /run/arena/model-access.json \
  --prompt-file "/workspace/cases/ar02/campaigns/$CAMPAIGN_ID/start.md" \
  --cwd /workspace --journal /search/search.sqlite3 \
  --private-url http://private-evaluator:8080 --private-token-file /run/arena/private-token \
  --private-finalists 4 --private-output-count 2 --private-release-id "$CAMPAIGN_ID"
echo "запущен $NAME, run_id $RUN"
