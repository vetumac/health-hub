#!/bin/bash
# Обновить установленный Health Hub. Данные и .env не меняются.
set -euo pipefail
cd "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/.."

main() {
  git pull --ff-only
  ln -sf "$PWD/deploy/update.sh" /usr/local/bin/hh-update
  docker compose build app
  if grep -qE '^GOOGLE_CLIENT_SECRET=.+' .env; then
    docker compose up -d
    for _ in $(seq 30); do
      if docker compose exec -T app python -c \
        "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz')" 2>/dev/null; then
        docker image prune -f >/dev/null
        echo 'HEALTH HUB ОБНОВЛЁН И РАБОТАЕТ'
        return
      fi
      sleep 2
    done
    docker compose logs --tail 30 app
    echo 'HEALTH HUB НЕ ЗАПУСТИЛСЯ, причина в строках выше'
    exit 1
  fi
  echo 'HEALTH HUB ОБНОВЛЁН. Осталось один раз ввести данные Google: hh-setup'
}
# Функция читается целиком до запуска, поэтому git pull может заменить этот файл
main
exit
