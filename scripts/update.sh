#!/usr/bin/env bash
# Обновление боевого стенда: забрать изменения и пересобрать контейнер.
#   ssh root@<сервер> 'cd /opt/pechkin && ./scripts/update.sh'
set -euo pipefail
cd "$(dirname "$0")/.."

git pull --ff-only
docker compose up -d --build
docker image prune -f >/dev/null
echo
docker compose ps
echo
docker compose logs bot --tail 20 --no-log-prefix
