#!/bin/bash
# Подготовка облачной сессии Claude Code (claude.ai/code, в том числе с телефона):
# зависимости, PostgreSQL, базы crm и crm_test, .env с заглушками. Локально (на Mac) ничего не делает.
set -uo pipefail

[ "${CLAUDE_CODE_REMOTE:-}" = "true" ] || exit 0
cd "${CLAUDE_PROJECT_DIR:-$(dirname "$0")/../..}" || exit 1

# Python-зависимости — те же версии, что на сервере
PYTHON=$(command -v python3.12 || command -v python3)
[ -x .venv/bin/python ] || "$PYTHON" -m venv .venv
.venv/bin/pip install -q -r requirements.lock -r requirements-dev.txt || echo "⚠️ pip install не прошёл"

# .env только для облака: заглушки, чтобы загрузились настройки и шли тесты. Настоящих ключей здесь нет
if [ ! -f .env ]; then
  cat > .env <<EOF
BOT_TOKEN=0:cloud-placeholder
DATABASE_URL=postgresql+asyncpg://crm:crm@localhost:5432/crm
SECRET_KEY=$(openssl rand -hex 32)
ADMIN_API_KEY=$(openssl rand -hex 32)
EOF
fi

# PostgreSQL: рабочая база crm и тестовая crm_test (на ней тесты очереди задач)
if command -v psql >/dev/null; then
  service postgresql start >/dev/null 2>&1 || true
  pg() { su postgres -c "psql -qtA -c \"$1\"" 2>/dev/null; }
  for _ in 1 2 3 4 5; do pg "SELECT 1" >/dev/null && break; sleep 1; done
  [ "$(pg "SELECT 1 FROM pg_roles WHERE rolname='crm'")" = "1" ] || pg "CREATE USER crm WITH PASSWORD 'crm'"
  for db in crm crm_test; do
    [ "$(pg "SELECT 1 FROM pg_database WHERE datname='$db'")" = "1" ] || pg "CREATE DATABASE $db OWNER crm"
  done
  .venv/bin/alembic upgrade head >/dev/null 2>&1 || echo "⚠️ alembic upgrade head не прошёл"
else
  echo "⚠️ PostgreSQL не найден: тесты очереди задач будут пропущены"
fi

echo "Окружение готово: .venv/bin/pytest -q"
