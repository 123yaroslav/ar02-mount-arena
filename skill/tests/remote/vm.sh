#!/usr/bin/env bash
# Внешний сервер для демо. Песочница агента работает на нем, папка остается на ноутбуке.
#
# skill/tests/remote/vm.sh up      создать сервер в Google Cloud и собрать на нем образы, около 6 минут
# skill/tests/remote/vm.sh sync    заново отправить код и пересобрать образы
# skill/tests/remote/vm.sh ssh     зайти на сервер
# skill/tests/remote/vm.sh shell   оболочка в смонтированной папке, пока идет demo.py --live
# skill/tests/remote/vm.sh stop    выключить, диск остается и стоит около 2 $ в месяц
# skill/tests/remote/vm.sh down    удалить сервер и диск
#
# Нужен gcloud с проектом и оплатой. Сервер e2-standard-2 в Финляндии стоит около 0,07 $ в час.
# Свой сервер тоже подходит. Нужны Linux, Docker и /dev/fuse. Опиши его в файле
# ~/.ar02/remote/ssh_config под именем ar02-remote и запусти vm.sh sync.
#
# Ключ SSH для сервера создается один раз и лежит в ~/.ar02/remote, в репозиторий он не попадает.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
STATE="$HOME/.ar02/remote"
CFG="$STATE/ssh_config"
NAME="${AR02_VM:-ar02-demo}"
ZONE="${AR02_ZONE:-europe-north1-a}"
TYPE="${AR02_TYPE:-e2-standard-2}"
ARENA="${ARENA_DIR:-$HOME/ar02-arena/release}"
vm() { ssh -F "$CFG" ar02-remote "$@"; }

write_cfg() { # $1 адрес сервера
  cat > "$CFG" <<EOF
Host ar02-remote
  HostName $1
  User ar02
  IdentityFile $STATE/id_ed25519
  IdentitiesOnly yes
  UserKnownHostsFile $STATE/known_hosts
  StrictHostKeyChecking accept-new
  ControlMaster auto
  ControlPath $STATE/cm-%C
  ControlPersist 10m
  ServerAliveInterval 15
  LogLevel ERROR
EOF
  chmod 600 "$CFG"
}

sync_and_build() {
  echo "отправляю код навыка и собираю образы на сервере"
  vm "mkdir -p ar02/repo ar02/arena"
  # только то, что нужно образам, без результатов и данных кейса
  COPYFILE_DISABLE=1 tar -C "$ROOT" --no-xattrs -czf - --exclude __pycache__ skill scripts/linux_check | vm "rm -rf ar02/repo/skill ar02/repo/scripts && tar -C ar02/repo -xzf -"
  if ! vm "docker image inspect arena-hermes:local >/dev/null 2>&1"; then
    [ -d "$ARENA/integrations/hermes" ] || { echo "нет репозитория арены в $ARENA, задай ARENA_DIR" >&2; exit 1; }
    COPYFILE_DISABLE=1 tar -C "$ARENA" --no-xattrs -czf - --exclude __pycache__ pyproject.toml uv.lock evaluator runner/main.py integrations/hermes \
      | vm "tar -C ar02/arena -xzf -"
    vm "cd ar02/arena && docker build -q -f integrations/hermes/Dockerfile -t arena-hermes:local . >/dev/null"
  fi
  vm "cd ar02/repo && docker build -q -t ar02-mount:local -f scripts/linux_check/Dockerfile . >/dev/null \
      && docker build -q -t ar02-agent:local -f skill/tests/agent/Dockerfile . >/dev/null \
      && docker images --format '{{.Repository}} {{.Size}}' | grep -E 'ar02|arena'"
}

case "${1:-}" in
up)
  mkdir -p "$STATE"; chmod 700 "$STATE"
  [ -f "$STATE/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -C ar02-demo -f "$STATE/id_ed25519"
  if ! gcloud compute instances describe "$NAME" --zone "$ZONE" >/dev/null 2>&1; then
    echo "создаю сервер $NAME, $TYPE, зона $ZONE"
    gcloud compute instances create "$NAME" --zone "$ZONE" --machine-type "$TYPE" \
      --image-family debian-12 --image-project debian-cloud --boot-disk-size 20GB --boot-disk-type pd-balanced \
      --labels purpose=ar02-demo \
      --metadata "enable-oslogin=FALSE,ssh-keys=ar02:$(cat "$STATE/id_ed25519.pub")" >/dev/null
  else
    gcloud compute instances start "$NAME" --zone "$ZONE" >/dev/null 2>&1 || true
  fi
  IP=$(gcloud compute instances describe "$NAME" --zone "$ZONE" --format='value(networkInterfaces[0].accessConfigs[0].natIP)')
  write_cfg "$IP"
  case "$ZONE" in europe-north1-*) echo "Google Cloud, Финляндия" ;; *) echo "Google Cloud, зона $ZONE" ;; esac > "$STATE/where"
  rm -f "$STATE/known_hosts"
  echo "жду SSH"
  for _ in $(seq 1 40); do vm true 2>/dev/null && break; sleep 3; done
  vm "command -v docker >/dev/null || (sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io fuse >/dev/null)
      sudo usermod -aG docker ar02; test -e /dev/fuse && echo 'FUSE на сервере есть'"
  ssh -F "$CFG" -O exit ar02-remote 2>/dev/null || true   # новая сессия видит группу docker
  sync_and_build
  echo "сервер готов, дальше skill/tests/remote/demo.py"
  ;;
sync) sync_and_build ;;
ssh) shift; vm "$@" ;;
shell) ssh -F "$CFG" -t ar02-remote docker exec -it -w /work ar02r-arena bash ;;
stop) gcloud compute instances stop "$NAME" --zone "$ZONE" ;;
down)
  ssh -F "$CFG" -O exit ar02-remote 2>/dev/null || true
  gcloud compute instances delete "$NAME" --zone "$ZONE" --quiet
  rm -f "$CFG" "$STATE/known_hosts"
  ;;
*) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//' ;;
esac
