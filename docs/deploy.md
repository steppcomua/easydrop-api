# Запуск API на сервере

Конфигурация рассчитана на Linux с Docker Engine и Compose v2. API и воркер используют одну PostgreSQL. HTTPS завершает прокси на хосте. Первый запуск выполняется в режиме `preview`.

## Первый запуск

1. Распакуйте исходники в каталог сервиса. Выполните из него `python3 -m app configure-server`. Команда использует стандартную библиотеку Python, создаёт `.env` с правами `0600` и генерирует новые ключи. Существующий файл сохраняется.
2. Настройте DNS и HTTPS для домена сервиса. Направьте прокси на `127.0.0.1:8765` или на порт из `APP_PORT`. Если прокси уже работает, добавьте в него домен сервиса. Передавайте путь целиком, включая `/assets`, `/admin` и `/v1`.
3. Запустите контейнеры и проверьте их состояние.

```sh
docker compose config --quiet
docker compose build api
docker compose up -d --no-build --wait --wait-timeout 180
docker compose ps -a
curl --fail --silent --show-error http://127.0.0.1:8765/healthz
docker compose exec -T worker python -m app check-worker
```

Ожидаемый ответ API — `{"status":"ok","mode":"preview"}`. Контейнер `migrate` завершается с кодом 0. API и воркер должны стать `healthy`. PostgreSQL хранит данные в томе `database-data`. Порт базы доступен внутри сети Compose.

Проверьте `/healthz` по HTTPS, затем войдите в `/admin/` с `ADMIN_USERNAME` и `ADMIN_PASSWORD` из серверного `.env`. В админке проверьте, что воркер на связи, а Swagger загружает спецификацию. `SECURE_COOKIES=true` в серверной конфигурации требует HTTPS для входа.

## Проверка без магазина и CRM

Сначала создайте демонстрационный магазин с ключом из `.env`.

```sh
docker compose run --rm migrate python -m app init --demo
```

В том же каталоге выполните запрос в локальный API. Пример использует синтетические остатки, поэтому воркеру не требуются учётные данные CRM.

```sh
api_port=$(sed -n 's/^APP_PORT=//p' .env)
demo_key=$(sed -n 's/^DEMO_STORE_KEY=//p' .env)
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $demo_key" \
  -H 'Idempotency-Key: server-smoke-001' \
  -H 'Content-Type: application/json' \
  --data-binary @examples/api-preview-order.json \
  "http://127.0.0.1:${api_port:-8765}/v1/orders"
unset demo_key
```

Ожидается `202` с `id` и `queue_job_id`. В админке у этой заявки появится `preview_completed` и две части поставщиков. Повтор команды возвращает тот же `id` с `replayed: true`. `CHECKOUT_ALLOW_LIVE=false` блокирует рабочее оформление. URL вебхука и плагин можно настроить на этапе подключения магазина.

Chromium можно проверить прямо в контейнере воркера.

```sh
docker compose exec -T worker python - <<'PY'
from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    page = browser.new_page()
    page.set_content('<title>Browser ready</title>')
    assert page.title() == 'Browser ready'
    browser.close()
PY
```

## Резервная копия и обновление

Сохраняйте дамп PostgreSQL и серверный `.env` в защищённом хранилище. Для восстановления секретов из дампа нужен исходный `CONFIG_ENCRYPTION_KEY`. Проверяйте восстановление командой `pg_restore` на отдельной базе перед использованием резервной копии.

```sh
umask 077
mkdir -p backups
docker compose exec -T database pg_dump -U easydrop -d easydrop -Fc \
  > "backups/easydrop-$(date -u +%Y%m%d-%H%M%S).dump"
```

При обновлении сохраните текущие исходники и сделайте дамп. Остановите API и воркер через `docker compose stop api worker`, обновите файлы и повторите сборку и запуск из раздела «Первый запуск». Оставьте тот же каталог или закрепите прежнее имя проекта Compose, чтобы сохранить привязку к тому базы. После обновления проверьте `/healthz`, воркер и админку.

Для отката после изменения схемы поднимите предыдущую версию из сохранённых исходников и восстановите её дамп в отдельном томе. Проверьте данные и журнал до перенаправления трафика. Любое оформление, которое произошло после дампа, сначала сверьте с CRM.

## Диагностика и восстановление очереди

```sh
docker compose ps -a
docker compose logs --tail=100 migrate api worker database
```

При обычной остановке воркер завершает текущие задачи. После аварийной остановки проверьте очередь и карточки заказов. Для восстановления задач со статусом `doing` остановите все экземпляры воркера, включая экземпляры за пределами этого Compose, и выполните команды ниже. Если команда видит недавний сигнал воркера после аварии, подождите 45 секунд и повторите проверку.

```sh
docker compose stop worker
docker compose run --rm --no-deps worker python -m app recover-worker-jobs
docker compose up -d --wait worker
```

Восстановление возвращает прерванные задачи к обработке. Если оформление уже началось, воркер переводит его на ручную сверку. При наличии части с неподтверждённой отправкой используйте «Сверить в CRM» в карточке заказа. Вебхуки могут доставляться повторно с тем же `event_id`.
