# Health Hub

MCP-сервер для Claude. Он собирает данные Garmin, ведёт дневник питания и считает, сколько ещё можно съесть сегодня.
Еду по фото распознаёт Claude, сервер принимает только готовые числа и проверяет их.

- **Вход** через Google. Чужие войти не могут: владелец приглашает людей по адресу почты.
- **Garmin не обязателен.** Без него человек записывает еду и вес, а расход берётся из дневной нормы, заданной в чате.
- **Garmin** подключается личным ключом [Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-faq/). У каждого свой ключ, пароль не нужен.
- **История** Garmin загружается постепенно, в пределах суточного лимита запросов.
- **Копии** каждую ночь уходят на Google Диск самого человека, в папку Health Hub. Ключей и токенов в них нет.

## Установка на дроплет

Нужны дроплет с Docker, открытые порты 80 и 443 и домен, который на него указывает.

На дроплете с Ubuntu шаг 2, кроме данных Google, делает скрипт [deploy/install.sh](deploy/install.sh): поменяйте в нём `DOMAIN` и запустите от root.
Потом `hh-garmin` проверит Garmin, а `hh-setup` спросит почту и данные Google и запустит сервер.

1. **Google.** В [Google Cloud](https://console.cloud.google.com/) создайте проект и включите Google Drive API.
   - Экран согласия: тип External, доступы `openid`, `email`, `drive.file`.
   - Переведите приложение в статус **In production**. В статусе Testing доступ к Диску пропадает через 7 дней.
   - Создайте OAuth client ID типа Web application с адресом возврата `https://ВАШ_ДОМЕН/google/callback`.
2. **Настройки.**
   ```sh
   git clone https://github.com/vetumac/health-hub && cd health-hub
   cp .env.example .env && chmod 600 .env
   docker compose build
   docker compose run --rm --no-deps app python -m healthhub.cli new-key
   ```
   Впишите в `.env` домен, почту владельца, данные Google и полученный ключ шифрования.
3. **Проверка Garmin.** Команда спросит личный ключ, ничего не сохранит и покажет калории за неделю:
   ```sh
   docker compose run --rm --no-deps app python -m healthhub.cli check-garmin
   ```
   Ошибка 500 при верном ключе означает, что Garmin сейчас не отвечает этому облачному серверу.
4. **Запуск.** `docker compose up -d`, затем откройте `https://ВАШ_ДОМЕН/healthz`.
5. **Claude.** Настройки → Connectors → Add custom connector, адрес `https://ВАШ_ДОМЕН/mcp`. Claude откроет вход через Google, затем страницу, где можно подключить Garmin или продолжить без него.

Чтобы пригласить человека, напишите в чате: «Добавь friend@gmail.com в Health Hub». Он подключает тот же адрес у себя. Консоль сервера для этого не нужна.

## Обновление

```sh
cd /opt/health-hub && git pull && bash deploy/update.sh
```

Данные и настройки сохраняются. После первого раза достаточно команды `hh-update`.

## Как считается остаток

`можно съесть = пассивные за сутки + активные × поправка + цель − съедено`

Без Garmin: `можно съесть = дневная норма + цель − съедено`. Норму сервер считает по полу, возрасту, росту, весу и активности.

- Цель задаётся в чате: −400 — дефицит, +300 — профицит. Смена цели не меняет прошлые дни.
- Пассивные калории незаконченного дня берутся как медиана последних семи полных дней.
- Поправка по умолчанию 0,8, потому что часы часто завышают расход. Через три недели записей сервер предложит точнее.

## Восстановление

```sh
docker compose cp health-hub-2026-12-23.json.gz app:/tmp/copy.json.gz
docker compose exec app python -m healthhub.cli restore you@example.com /tmp/copy.json.gz
```

Сначала человек должен один раз подключиться через Claude. Файлы тренировок сервер заново скачает из Garmin.

## Разработка

```sh
pip install -e '.[dev]'
ruff check . && ruff format --check . && pytest
```

Тесты работают с поддельными Garmin и Google, сеть и ключи не нужны.
