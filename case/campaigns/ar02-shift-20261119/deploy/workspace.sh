#!/usr/bin/env bash
# Собирает чистый /workspace исследователя из операторской копии арены.
# Внутрь попадают правила арены, evaluator, кейс ar02 с train и каталог кампании.
# Третья кампания. Каталоги прежних кампаний внутрь не попадают, исследователь начинает с нуля.
# Train заменяется на train-b с сидом 20261119, в описание данных дописывается его сид и хеш.
# Не попадают архив, другие кейсы, .venv, тесты арены, Git, операторские данные и секреты.
set -euo pipefail

ROOT="${AR02_ROOT:-$HOME/ar02-arena}"
RELEASE="$ROOT/release"
WS="$ROOT/workspace-r3"

if [ -e "$WS" ] && [ -n "$(ls -A "$WS" 2>/dev/null)" ]; then
  echo "$WS уже не пуст, существующий workspace не перезаписываю"; exit 1
fi
TRAIN="$ROOT/operator/data/train-b.jsonl"
[ -s "$TRAIN" ] || { echo "нет $TRAIN, сначала calibrate.sh и пересчет эталонов"; exit 1; }
[ -d "$RELEASE/cases/ar02/ways/classic" ] || { echo "нет ways/classic в release"; exit 1; }
mkdir -p "$WS"
rsync -a \
  --exclude '.venv' --exclude '.git' --exclude '__pycache__' --exclude '.pytest_cache' \
  --exclude '/archive' --exclude '/tests' --exclude '/cases/sc35' --exclude '/cases/sc71' \
  --exclude '/cases/template/results' --exclude '/cases/ar02/campaigns/*/deploy' \
  --exclude '/cases/ar02/campaigns/ar02-main-20261112' --exclude '/cases/ar02/campaigns/ar02-repeat-20261118' \
  "$RELEASE/" "$WS/"
cp "$TRAIN" "$WS/cases/ar02/dataset/train.jsonl"
python3 - "$WS/cases/ar02/dataset" "$ROOT/operator/data/train-b.host-refs-20261119.jsonl" <<'PY'
import hashlib, json, sys
from pathlib import Path
d, host = Path(sys.argv[1]), Path(sys.argv[2])
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
m = json.loads((d / "manifest.json").read_text())
m["splits"]["train"].update(seed=20261119, sha256=sha(d / "train.jsonl"), previous_sha256=sha(host), dataset_id="ar02-v2-train-b")
(d / "manifest.json").write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n")
r = (d / "README.md").read_text()
for old, new in [("([train.jsonl](train.jsonl)), его сид 1.", "([train.jsonl](train.jsonl)), его сид 20261119, ID набора `ar02-v2-train-b`."),
                 ("--split train --seed 1 --trees 8", "--split train --seed 20261119 --trees 8"),
                 ("12.11.2026, до первого решения кампании, эталоны всех частей пересчитаны в условиях кампании",
                  "До первого решения кампании эталоны всех частей пересчитаны в условиях кампании, public и private 12.11.2026, train 19.11.2026")]:
    assert old in r, old
    r = r.replace(old, new)
(d / "README.md").write_text(r)
PY
python3 "$RELEASE/cases/ar02/campaigns/ar02-shift-20261119/deploy/patch_case_readme.py" "$WS/cases/ar02/README.md"
chmod -R u+rwX,go-w "$WS"
echo "workspace $WS"
find "$WS" -maxdepth 3 -type d | sed "s|$WS|/workspace|" | sort | head -60
