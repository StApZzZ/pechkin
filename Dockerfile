FROM python:3.12-slim

# Версия Codex CLI. Бинарь статический (musl) — Node в образ не нужен.
# Обновление: CODEX_VERSION=rust-vX.Y.Z в .env и пересборка.
ARG CODEX_VERSION=rust-v0.148.0

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CODEX_HOME=/state/codex \
    WORK_DIR=/tmp/pechkin-work \
    HOME=/tmp/pechkin-home

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends curl ca-certificates; \
    # Через -O (в stdout), а не распаковкой на месте: в архиве бинарь разрежен,
    # tar воссоздаёт дырки, и слой образа приезжает набитым нулями —
    # «exec format error» на ровном месте.
    curl -fsSL "https://github.com/openai/codex/releases/download/${CODEX_VERSION}/codex-x86_64-unknown-linux-musl.tar.gz" \
        | tar -xOz > /usr/local/bin/codex; \
    chmod 0755 /usr/local/bin/codex; \
    apt-get purge -y --auto-remove curl; \
    rm -rf /var/lib/apt/lists/*; \
    codex --version

COPY app ./app

# Фиксированный uid: каталог авторизации Codex монтируется с хоста, и его
# владелец должен совпадать с пользователем внутри контейнера.
RUN useradd --system --uid 10001 --user-group --no-create-home bot \
    && install -d -o bot -g bot -m 0700 /state/codex /tmp/pechkin-work /tmp/pechkin-home
USER bot

CMD ["python", "-m", "app.main"]
