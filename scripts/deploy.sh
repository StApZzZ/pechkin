#!/usr/bin/env bash
# ============================================================
#  Первичный деплой «Печкина»: спрашивает настройки, пишет .env
#  и поднимает docker compose (бот + PostgreSQL).
# ============================================================
set -euo pipefail
cd "$(dirname "$0")/.."

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ask() { # ask "вопрос" [значение по умолчанию] -> $REPLY
  local q="$1" def="${2:-}"
  if [ -n "$def" ]; then
    read -rp "$q [$def]: " REPLY || true
    REPLY="${REPLY:-$def}"
  else
    while true; do
      read -rp "$q: " REPLY || true
      [ -n "$REPLY" ] && break
      echo "  Значение обязательно."
    done
  fi
}

randpass() { head -c 18 /dev/urandom | od -An -tx1 | tr -d ' \n'; }

if [ -f .env ]; then
  bold "⚠️  .env уже существует."
  ask "Перезаписать? (yes/no)" "no"
  if [ "$REPLY" != "yes" ]; then
    echo "Ок, оставляю как есть. Запуск: docker compose up -d --build"
    exit 0
  fi
fi

bold "=== Печкин: первичная настройка ==="
echo
bold "1/4. Telegram"
ask "Токен бота (от @BotFather)"
BOT_TOKEN="$REPLY"
ask "Username бота (без @)" "StApZzZ_pechkin_bot"
BOT_USERNAME="$REPLY"
ask "ID супер-админа (через запятую, если несколько)" "514678162"
SUPER_ADMIN_IDS="$REPLY"
ask "ID админов бота (можно пусто)" ""
ADMIN_IDS="$REPLY"

echo
bold "2/4. Стартовая площадка"
ask "ID канала/чата для публикаций (0 — не создавать)" "5175655332"
DEFAULT_FEED_CHAT_ID="$REPLY"
ask "ID владельца этой площадки" "8156643264"
DEFAULT_FEED_OWNER_ID="$REPLY"

echo
bold "3/4. ИИ (можно пропустить — бот будет работать по ключевым словам)"
echo "  openai | gemini | anthropic | qwen | deepseek | selfhosted"
ask "Провайдер" "openai"
AI_PROVIDER="$REPLY"
ask "API-ключ (пусто — без ИИ)" ""
AI_API_KEY="$REPLY"
AI_BASE_URL=""
if [ "$AI_PROVIDER" = "selfhosted" ]; then
  ask "Базовый URL OpenAI-совместимого API" "http://ollama:11434/v1"
  AI_BASE_URL="$REPLY"
fi
ask "Модель (пусто — по умолчанию для провайдера)" ""
AI_MODEL="$REPLY"

echo
bold "4/4. Прочее"
ask "Часовой пояс расписаний" "Europe/Moscow"
TZ_NAME="$REPLY"
ask "Период сбора новостей, часов" "24"
DIGEST_PERIOD_HOURS="$REPLY"
ask "Новостей в каждой теме" "3"
ITEMS_PER_TOPIC="$REPLY"

PG_PASS="$(randpass)"
cat > .env <<EOF
BOT_TOKEN=$BOT_TOKEN
BOT_NAME=Печкин
BOT_USERNAME=$BOT_USERNAME

SUPER_ADMIN_IDS=$SUPER_ADMIN_IDS
ADMIN_IDS=$ADMIN_IDS

DEFAULT_FEED_CHAT_ID=$DEFAULT_FEED_CHAT_ID
DEFAULT_FEED_OWNER_ID=$DEFAULT_FEED_OWNER_ID

POSTGRES_USER=pechkin
POSTGRES_PASSWORD=$PG_PASS
POSTGRES_DB=pechkin
DATABASE_URL=postgresql+asyncpg://pechkin:$PG_PASS@db:5432/pechkin

AI_PROVIDER=$AI_PROVIDER
AI_API_KEY=$AI_API_KEY
AI_MODEL=$AI_MODEL
AI_BASE_URL=$AI_BASE_URL

TZ_NAME=$TZ_NAME
DIGEST_PERIOD_HOURS=$DIGEST_PERIOD_HOURS
ITEMS_PER_TOPIC=$ITEMS_PER_TOPIC
MAX_USER_TOPICS=3
INGEST_INTERVAL_MINUTES=30
DIGEST_HEADER=Топ тем
DIGEST_FOOTER=Для изучения всех новостей можно перейти в @{bot}

LOG_LEVEL=INFO
EOF
chmod 600 .env
bold "✅ .env записан."

echo
ask "Запустить docker compose сейчас? (yes/no)" "yes"
if [ "$REPLY" = "yes" ]; then
  docker compose up -d --build
  echo
  bold "Готово. Логи: docker compose logs -f bot"
else
  echo "Запуск вручную: docker compose up -d --build"
fi
