# Развёртывание на сервере

Бот, AI-менеджер, админка и база работают круглосуточно на VPS в Docker.
После сбоя или перезагрузки сервера всё поднимается само.

## 1. Сервер

- **ОС:** Ubuntu 24.04
- **Ресурсы:** 1 vCPU, 2 ГБ RAM, 20 ГБ диска — хватит с запасом (~$5–10/мес)
- **Страна — НЕ Россия.** Claude API не работает с российских IP, AI-менеджер будет молчать.
  Подойдут Нидерланды, Германия, Финляндия и т. п. (Hetzner, DigitalOcean, Vultr, Aeza и др.)

После покупки провайдер пришлёт IP-адрес и пароль `root`.

## 2. Установка Docker

С вашего Mac:

```bash
ssh root@IP_СЕРВЕРА
```

На сервере:

```bash
curl -fsSL https://get.docker.com | sh
# Файрвол: открыть только SSH и HTTPS
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
```

## 3. Загрузка проекта

С вашего Mac (из папки проекта):

```bash
rsync -av --exclude '.venv*' --exclude '.idea' --exclude '__pycache__' --exclude '.env' --exclude 'ACCESS.md' \
  "./" root@IP_СЕРВЕРА:/opt/telegram-ai-crm/
```

## 4. Настройки `.env` на сервере

```bash
cd /opt/telegram-ai-crm
cp .env.example .env
nano .env
```

Заполните (значения для сервера — **новые**, не копируйте локальные пароли):

| Параметр | Что вписать |
|---|---|
| `BOT_TOKEN` | Токен бота (после `/revoke` в @BotFather — новый) |
| `ANTHROPIC_API_KEY` | Ключ Claude API (лучше создать отдельный для сервера) |
| `ADMIN_IDS` | `[761517835]` |
| `CHANNEL_URL`, `CHANNEL_ID` | `https://t.me/moodelle_store`, `-1003819200732` (числовой ID не ломается при смене ссылки канала) |
| `TIMEZONE` | Ваш часовой пояс, например `Europe/Moscow` |
| `POSTGRES_PASSWORD` | Длинный случайный пароль: `openssl rand -hex 16` |
| `ADMIN_PASSWORD` | Пароль входа в админку: `openssl rand -base64 12` |
| `ADMIN_API_KEY`, `SECRET_KEY` | `openssl rand -hex 32` (каждому свой). Без них или с `change-me` приложение не запустится |
| `DOMAIN` | Домен админки (см. п. 6) или пусто |

`DATABASE_URL` менять не нужно — в Docker адрес базы подставляется автоматически.

## 5. Запуск

> ⚠️ Сначала остановите бота на Mac — Telegram не даёт одному боту работать в двух местах.

```bash
docker compose up -d --build        # без домена
# или с доменом и HTTPS:
docker compose --profile https up -d --build
```

Проверка:

```bash
docker compose ps                   # все сервисы должны быть running / healthy
docker compose logs -f bot          # должно быть «Run polling for bot @moodelle_store_bot»
```

Напишите боту в Telegram — он должен ответить.

## 6. Вход в админку

**Вариант А — с доменом (удобно, можно с телефона).**
Купите домен (или используйте поддомен своего), в DNS добавьте запись `A`: `crm.ваш-домен.ru → IP_СЕРВЕРА`.
Впишите `DOMAIN=crm.ваш-домен.ru` в `.env` и запустите с `--profile https`.
Админка: `https://crm.ваш-домен.ru/admin` — сертификат HTTPS Caddy получит сам.

**Вариант Б — без домена (через SSH-туннель).**
Админка снаружи закрыта. На Mac:

```bash
ssh -L 8000:localhost:8000 root@IP_СЕРВЕРА
```

Пока окно открыто, админка доступна на Mac: http://localhost:8000/admin

## 7. Резервные копии базы

Ежедневный бэкап в 3:00, хранятся последние 14:

```bash
crontab -e
# добавить строку:
0 3 * * * cd /opt/telegram-ai-crm && sh deploy/backup.sh >> backups/backup.log 2>&1
```

Ручной бэкап: `sh deploy/backup.sh`. Восстановление:

```bash
gunzip -c backups/crm-ДАТА.sql.gz | docker compose exec -T db psql -U crm crm
```

Время от времени скачивайте бэкапы на Mac: `scp root@IP_СЕРВЕРА:/opt/telegram-ai-crm/backups/*.gz ./`

## 8. Обновление кода

С Mac загрузите новый код (команда из п. 3), затем на сервере:

```bash
cd /opt/telegram-ai-crm && sh deploy/update.sh
```

Скрипт делает бэкап, пересобирает и перезапускает сервисы; миграции базы применяются автоматически.

После настройки автодеплоя (п. 10) это происходит само после каждого слияния PR в `main`.

## 9. Перенос данных с Mac (по желанию)

Если в локальной базе уже есть товары и клиенты:

```bash
# на Mac
/opt/homebrew/opt/postgresql@16/bin/pg_dump -U crm --data-only --exclude-table=alembic_version crm > crm-data.sql
scp crm-data.sql root@IP_СЕРВЕРА:/opt/telegram-ai-crm/
# на сервере (после первого запуска, когда таблицы созданы)
docker compose exec -T db psql -U crm crm < crm-data.sql
```

## 10. Автодеплой из GitHub (CI/CD)

Workflow `.github/workflows/ci.yml`:

- на каждом PR и после слияния в `main` — тесты, проверка миграций на пустой базе и того, что для всех правок
  моделей есть миграции (`alembic check`);
- после слияния в `main`, если тесты прошли, — то же, что п. 8: загрузка кода на сервер, `deploy/update.sh`
  (бэкап, пересборка, перезапуск) и проверка, что API ответило. Если что-то не так, GitHub пришлёт письмо,
  а в журнале запуска (вкладка Actions) будут логи api и бота.

Пока деплой не настроен, workflow только проверяет код. Настройка — один раз:

**1. Отдельный SSH-ключ для GitHub** (на Mac, без пароля — его вводить будет некому):

```bash
ssh-keygen -t ed25519 -N "" -C github-deploy -f ~/.ssh/github_deploy
ssh-copy-id -i ~/.ssh/github_deploy.pub root@IP_СЕРВЕРА    # публичная часть — на сервер
ssh-keyscan -t ed25519 IP_СЕРВЕРА                          # отпечаток сервера — пригодится ниже
```

**2. Окружение и секреты.** В репозитории: Settings → Environments → New environment → `production`.
В нём добавьте секреты (Environment secrets):

| Секрет | Что вписать |
|---|---|
| `DEPLOY_HOST` | IP сервера (или домен) |
| `DEPLOY_SSH_KEY` | Содержимое `~/.ssh/github_deploy` целиком — **приватная** часть, с первой до последней строки |
| `DEPLOY_KNOWN_HOSTS` | Строка, которую вывел `ssh-keyscan` |

По желанию там же включите **Required reviewers** (себя): тогда каждый деплой ждёт вашего нажатия «Approve».

**3. Включить деплой.** Settings → Secrets and variables → Actions → Variables → New repository variable:
`DEPLOY_ENABLED` = `true`. Если путь или пользователь на сервере другие, добавьте `DEPLOY_PATH`
(по умолчанию `/opt/telegram-ai-crm`) и `DEPLOY_USER` (по умолчанию `root`).

Проверка: вкладка Actions → CI/CD → Run workflow → `main`.

**Откат.** Плохое обновление проще всего отменить кнопкой **Revert** в слитом PR: после слияния отката
задеплоится прежний код. Миграции базы при этом назад не откатываются — если PR менял базу, сначала
посмотрите, совместим ли с ней старый код. Отключить автодеплой: `DEPLOY_ENABLED` = `false`.

> Ключ `github_deploy` нужен только GitHub. Если он утёк, удалите его строку из `~/.ssh/authorized_keys` на сервере
> и создайте новый.

## Полезные команды

```bash
docker compose logs -f bot          # журнал бота
docker compose logs -f api          # журнал API и админки
docker compose restart bot          # перезапуск бота (например, после правки .env)
docker compose down                 # остановить всё (данные базы сохраняются)
```
