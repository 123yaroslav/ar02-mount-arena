#!/usr/bin/env bash
# Собирает чистый /workspace исследователя из операторской копии арены.
# Внутрь попадают правила арены, evaluator, кейс ar02 с train и каталог кампании.
# Не попадают архив, другие кейсы, .venv, тесты арены, Git, операторские данные и секреты.
set -euo pipefail

ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
WS="$ROOT/workspace"

if [ -e "$WS" ] && [ -n "$(ls -A "$WS" 2>/dev/null)" ]; then
  echo "$WS уже не пуст, существующий workspace не перезаписываю"; exit 1
fi
mkdir -p "$WS"
rsync -a \
  --exclude '.venv' --exclude '.git' --exclude '__pycache__' --exclude '.pytest_cache' \
  --exclude '/archive' --exclude '/tests' --exclude '/cases/sc35' --exclude '/cases/sc71' \
  --exclude '/cases/template/results' --exclude '/cases/ar02/campaigns/*/deploy' \
  "$RELEASE/" "$WS/"
chmod -R u+rwX,go-w "$WS"
echo "workspace $WS"
find "$WS" -maxdepth 3 -type d | sed "s|$WS|/workspace|" | sort | head -60
