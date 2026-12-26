#!/bin/bash
# Обновление Health Hub.
#   hh-update         обновить сейчас, не дожидаясь тестов на GitHub
#   hh-update status  какая версия работает и что с автообновлением
#   hh-update off|on  выключить или включить автообновление
# Таймер healthhub-update раз в 5 минут запускает этот же файл с --auto.
# Перед запуском новой версии база копируется. Если версия не заработала, прежние код и база возвращаются.
set -euo pipefail
cd "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/.."

STATE=${HH_STATE:-/var/lib/health-hub}
UNITS=${HH_UNITS:-/etc/systemd/system}
BIN=${HH_BIN:-/usr/local/bin}
START_TIMEOUT=${HH_START_TIMEOUT:-180}
CHECKS_URL=${HH_CHECKS_URL:-https://api.github.com/repos/vetumac/health-hub/commits}
IMAGE=health-hub-app
LABEL=org.opencontainers.image.revision

install_timer() {
  local first=
  [ -f "$UNITS/healthhub-update.timer" ] || first=1
  cat > "$UNITS/healthhub-update.service" <<UNIT
[Unit]
Description=Health Hub: автообновление
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Environment=HOME=/root
ExecStart=/bin/bash $PWD/deploy/update.sh --auto
TimeoutStartSec=1h
Nice=10
UNIT
  cat > "$UNITS/healthhub-update.timer" <<'UNIT'
[Unit]
Description=Health Hub: проверка новой версии

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min

[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload
  # Только в первый раз: выключенное владельцем не включаем обратно
  if [ -n "$first" ]; then
    systemctl enable --now healthhub-update.timer
    echo 'АВТООБНОВЛЕНИЕ ВКЛЮЧЕНО'
  fi
}

container() { docker compose ps -aq app; }

deployed() {
  local id
  id=$(container)
  [ -z "$id" ] || docker inspect -f "{{index .Config.Labels \"$LABEL\"}}" "$id"
}

# passed, failed или waiting
checks() {
  curl -fsS --max-time 30 "$CHECKS_URL/$1/check-runs?check_name=tests&app_id=15368" | python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
if not runs or any(r["status"] != "completed" for r in runs):
    print("waiting")
else:
    print("passed" if all(r["conclusion"] == "success" for r in runs) else "failed")'
}

in_data() { docker compose run --rm --no-deps -T --entrypoint sh app -euc "$1"; }

start() {
  docker compose up -d --no-build
  # Файл подключён к контейнеру напрямую, сам Caddy его замену не заметит
  if ! git diff --quiet "$1" "$2" -- deploy/Caddyfile; then
    docker compose up -d --no-build --no-deps --force-recreate caddy
  fi
}

healthy() {
  docker compose exec -T app python -c \
    "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=10)" 2>/dev/null &&
    [ -n "$(docker compose ps -q --status running caddy)" ]
}

wait_healthy() {
  local deadline=$((SECONDS + START_TIMEOUT))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if healthy; then
      # Вторая проверка отсеивает версию, которая падает сразу после запуска
      sleep "${HH_SETTLE:-10}"
      if healthy; then return 0; fi
    fi
    sleep 2
  done
  return 1
}

# Каталог pending есть, только пока идёт замена версии. Он переживает перезагрузку,
# поэтому прерванное обновление откатит следующий запуск.
rollback() {
  local old target
  old=$(cat "$STATE/pending/commit")
  target=$(cat "$STATE/pending/target")
  echo "Возвращаю прежнюю версию ${old:0:7}"
  echo "$target" > "$STATE/blocked"
  docker compose stop app
  docker tag "$(cat "$STATE/pending/image")" "$IMAGE"
  git reset -q --keep "$old"
  if [ -f "$STATE/pending/db" ]; then
    in_data 'rm -f /data/health.db*; cp -p /data/before-update/health.db* /data/'
  fi
  start "$target" "$old"
  if ! wait_healthy; then
    docker compose logs --tail 30 app
    echo 'ПРЕЖНЯЯ ВЕРСИЯ ТОЖЕ НЕ ОТВЕЧАЕТ, причина в строках выше'
    return 1
  fi
  rm -rf "$STATE/pending"
  echo "ОБНОВЛЕНИЕ НЕ УДАЛОСЬ, работает прежняя версия ${old:0:7}, данные на месте"
}

# shellcheck disable=SC2317,SC2329  # вызывается через trap
finish() {
  local code=$?
  trap - EXIT
  if [ -d "$STATE/pending" ]; then
    docker compose logs --tail 30 app || true
    rollback
    exit 1
  fi
  exit "$code"
}

build() {
  # Сборка не трогает ни рабочий каталог, ни запущенный сервер
  if ! git archive "$1" | docker build -t "$IMAGE:next" --label "$LABEL=$1" -; then
    echo "$1" > "$STATE/build-failed"
    echo 'НОВАЯ ВЕРСИЯ НЕ СОБРАЛАСЬ, работает прежняя'
    exit 1
  fi
  rm -f "$STATE/build-failed"
}

replace() {
  local target=$1 old id
  old=$(git rev-parse HEAD)
  id=$(container)
  if [ -n "$id" ]; then
    docker tag "$(docker inspect -f '{{.Image}}' "$id")" "$IMAGE:previous"
    rm -rf "$STATE/pending.new"
    mkdir "$STATE/pending.new"
    echo "$old" > "$STATE/pending.new/commit"
    echo "$target" > "$STATE/pending.new/target"
    echo "$IMAGE:previous" > "$STATE/pending.new/image"
    mv "$STATE/pending.new" "$STATE/pending"
  fi
  git merge -q --ff-only "$target"
  docker tag "$IMAGE:next" "$IMAGE"
  if [ -n "$id" ]; then
    docker compose stop app
    in_data 'rm -rf /data/before-update; mkdir /data/before-update
      [ ! -f /data/health.db ] || cp -p /data/health.db* /data/before-update/
      sync'
    touch "$STATE/pending/db"
  fi
  start "$old" "$target"
  if ! wait_healthy; then
    echo 'HEALTH HUB НЕ ЗАПУСТИЛСЯ'
    exit 1
  fi
  rm -rf "$STATE/pending" "$STATE/blocked"
  docker image prune -f >/dev/null
  docker builder prune -f --filter until=168h >/dev/null
  echo "HEALTH HUB ОБНОВЛЁН И РАБОТАЕТ, версия ${target:0:7}"
}

status() {
  local version
  version=$(deployed)
  echo "Работает версия: ${version:-неизвестна}"
  if systemctl is-active -q healthhub-update.timer; then echo 'Автообновление: включено'; else echo 'Автообновление: выключено'; fi
  [ ! -f "$STATE/blocked" ] || echo "Не запустилась и пропущена версия: $(cat "$STATE/blocked")"
  [ ! -f "$STATE/build-failed" ] || echo "Не собралась версия: $(cat "$STATE/build-failed")"
  journalctl -u healthhub-update.service -n 15 --no-pager -o cat
}

update() {
  local auto=$1 target
  mkdir -p "$STATE"
  exec 9> "$STATE/lock"
  if ! flock -n 9; then
    [ -z "$auto" ] || exit 0
    echo 'Сейчас идёт автообновление, жду его окончания'
    flock 9
  fi

  if [ -d "$STATE/pending" ]; then
    echo 'Прошлое обновление прервалось'
    rollback
  fi
  trap finish EXIT

  if [ -z "$auto" ]; then
    ln -sf "$PWD/deploy/update.sh" "$BIN/hh-update"
  fi
  install_timer

  git fetch -q origin "$(git rev-parse --abbrev-ref HEAD)"
  target=$(git rev-parse FETCH_HEAD)

  if ! grep -qE '^GOOGLE_CLIENT_SECRET=.+' .env; then
    [ -z "$auto" ] || exit 0
    build "$target"
    git merge -q --ff-only "$target"
    docker tag "$IMAGE:next" "$IMAGE"
    echo 'HEALTH HUB ОБНОВЛЁН. Осталось один раз ввести данные Google: hh-setup'
    exit 0
  fi

  if [ "$(deployed)" = "$target" ]; then
    if [ -z "$auto" ]; then
      docker compose up -d --no-build
      echo "Уже работает последняя версия, ${target:0:7}"
    fi
    exit 0
  fi

  if [ -n "$auto" ]; then
    # Сервер, остановленный владельцем, сами не запускаем
    [ -n "$(docker compose ps -q --status running --status restarting app)" ] || exit 0
    if [ "$(cat "$STATE/blocked" 2>/dev/null)" = "$target" ]; then exit 0; fi
    # Сборка могла сорваться из-за сети, повторяем раз в час
    if [ "$(cat "$STATE/build-failed" 2>/dev/null)" = "$target" ] &&
      [ -n "$(find "$STATE/build-failed" -mmin -60)" ]; then exit 0; fi
    case $(checks "$target") in
      passed) ;;
      failed) echo "Версия ${target:0:7} не прошла тесты, не ставлю"; exit 0 ;;
      *) echo "Версия ${target:0:7} ждёт тестов"; exit 0 ;;
    esac
  fi
  build "$target"
  replace "$target"
}

main() {
  case ${1:-} in
    '') update '' ;;
    --auto) update 1 ;;
    status) status ;;
    on) systemctl enable --now healthhub-update.timer; echo 'Автообновление включено' ;;
    off) systemctl disable --now healthhub-update.timer; echo 'Автообновление выключено' ;;
    *) echo 'Команды: hh-update, hh-update status, hh-update on, hh-update off'; exit 2 ;;
  esac
}
# Функции читаются целиком до запуска, поэтому обновление может заменить этот файл
main "$@"
exit
