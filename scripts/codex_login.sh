#!/usr/bin/env bash
# ============================================================
#  Вход в подписку ChatGPT для Codex CLI внутри контейнера.
#  Делается один раз: авторизация ложится в каталог на хосте
#  и переживает пересборки. Флоу — device-auth: сервер печатает
#  ссылку и код, подтверждаете в браузере на своей машине.
# ============================================================
set -euo pipefail
cd "$(dirname "$0")/.."

STATE_DIR="${CODEX_STATE_DIR:-/var/lib/pechkin/codex}"
# uid 10001 — пользователь bot внутри образа (см. Dockerfile)
install -d -o 10001 -g 10001 -m 0700 "$STATE_DIR"

echo "Каталог авторизации: $STATE_DIR"
docker compose run --rm --no-deps --entrypoint codex bot login --device-auth
echo
docker compose run --rm --no-deps --entrypoint codex bot login status
echo
echo "Перезапускаю бота, чтобы он подхватил вход…"
docker compose up -d bot
docker compose logs bot --tail 5 --no-log-prefix
