#!/bin/bash
# Установка Health Hub на дроплет с Ubuntu, запускать от root. Секретов здесь нет.
# Повторный запуск безопасен: .env и данные сохраняются.
# Журнал: /var/log/healthhub-install.log
set -euo pipefail

LOG=/var/log/healthhub-install.log
UNIT=healthhub-install

# Ставим фоновой службой: закрытая консоль не прервёт сборку
if [ -z "${HH_BACKGROUND:-}" ]; then
  [ "$(id -u)" = 0 ] || { echo 'Запустите от root'; exit 1; }
  grep -q '^ID=ubuntu$' /etc/os-release || { echo 'Нужен дроплет с Ubuntu, а здесь:'; grep PRETTY_NAME /etc/os-release; exit 1; }
  if ! systemctl is-active -q "$UNIT"; then
    self=$(realpath "$0")
    [ "$self" = /root/healthhub-install.sh ] || cp "$self" /root/healthhub-install.sh
    : > "$LOG"
    systemd-run --quiet --collect --unit="$UNIT" --setenv=HH_BACKGROUND=1 bash /root/healthhub-install.sh
  fi
  echo 'Установка идёт в фоне. Консоль можно закрыть, журнал: tail -f '"$LOG"
  tail -n +1 -f "$LOG" &
  tail_pid=$!
  while systemctl is-active -q "$UNIT"; do sleep 2; done
  sleep 1
  kill "$tail_pid"
  grep -q 'УСТАНОВКА ЗАВЕРШЕНА' "$LOG" || { echo 'УСТАНОВКА НЕ УДАЛАСЬ, причина в последних строках выше'; exit 1; }
  exit 0
fi

exec >> "$LOG" 2>&1
set -x

DOMAIN=nemanhealthhub.duckdns.org
REPO=https://github.com/vetumac/health-hub
BRANCH=claude/project-thread-qgcq6z
DIR=/opt/health-hub

# На дроплете 512 МБ памяти, для сборки нужен файл подкачки
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

export HOME=/root DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=600 update
apt-get -o DPkg::Lock::Timeout=600 install -y git
# В образе с готовым Docker пакеты Ubuntu с ним конфликтуют
docker compose version || apt-get -o DPkg::Lock::Timeout=600 install -y docker.io docker-compose-v2 docker-buildx
systemctl enable --now docker

# Команды для владельца, ставим до сборки
cat > /usr/local/bin/hh-garmin <<'CMD'
#!/bin/bash
# Проверить, пускает ли Garmin запросы с этого сервера. Ключ не сохраняется.
cd /opt/health-hub && exec docker compose run --rm --no-deps app python -m healthhub.cli check-garmin
CMD

cat > /usr/local/bin/hh-setup <<'CMD'
#!/bin/bash
# Спросить почту и данные Google, записать их в .env и запустить Health Hub.
set -euo pipefail
cd /opt/health-hub
read -rp 'Google-почта владельца: ' email
read -rp 'Google Client ID: ' id
read -rsp 'Google Client Secret (не отображается): ' secret; echo
for v in "$email" "$id" "$secret"; do
  [[ "$v" =~ ^[A-Za-z0-9@._+-]+$ ]] || { echo 'Пустое значение или лишние символы, запустите hh-setup ещё раз'; exit 1; }
done
umask 077
grep -vE '^(OWNER_EMAIL|GOOGLE_CLIENT_ID|GOOGLE_CLIENT_SECRET)=' .env > .env.new
printf 'OWNER_EMAIL=%s\nGOOGLE_CLIENT_ID=%s\nGOOGLE_CLIENT_SECRET=%s\n' "$email" "$id" "$secret" >> .env.new
mv .env.new .env
docker compose up -d
sleep 15
docker compose ps
CMD
chmod 755 /usr/local/bin/hh-garmin /usr/local/bin/hh-setup

[ -d "$DIR/.git" ] || git clone --branch "$BRANCH" "$REPO" "$DIR"
cd "$DIR"
if [ ! -f .env ]; then
  umask 077
  sed "s/^DOMAIN=.*/DOMAIN=$DOMAIN/" .env.example > .env
fi
docker compose build
docker compose pull caddy

# Ключ шифрования создаётся на сервере и не попадает в журнал
if grep -q '^ENCRYPTION_KEY=$' .env; then
  set +x
  key=$(docker compose run --rm --no-deps -T app python -m healthhub.cli new-key)
  sed -i "s|^ENCRYPTION_KEY=.*|ENCRYPTION_KEY=$key|" .env
  set -x
fi
# Команда hh-update и автообновление
bash deploy/update.sh
echo 'HEALTH HUB: УСТАНОВКА ЗАВЕРШЕНА'
