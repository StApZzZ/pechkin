"""Конфигурация сервиса. Все параметры читаются из переменных окружения / .env.

Часть параметров (период сбора, число новостей в теме, тексты шапки и подписи…)
дублируется в БД и правится админом прямо из бота — см. app/params.py.
Значения отсюда служат для них значениями по умолчанию.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


def _ids(csv: str) -> set[int]:
    out: set[int] = set()
    for chunk in csv.replace(";", ",").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            out.add(int(chunk))
    return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- Telegram ---
    bot_token: str = ""
    bot_name: str = "Печкин"
    bot_username: str = "StApZzZ_pechkin_bot"  # для подписи «перейти в @…»

    # --- Права ---
    # Супер-админы: распоряжаются самим ботом — темы общего пула, источники,
    # параметры, все площадки. Список задаётся только здесь, из бота не меняется.
    super_admin_ids: str = "514678162"
    # Прежнее имя той же роли; оставлено, чтобы не ломать старые .env.
    admin_ids: str = ""

    # --- База данных ---
    database_url: str = "postgresql+asyncpg://pechkin:pechkin@db:5432/pechkin"

    # --- ИИ: цепочка провайдеров ---
    # Сначала подписочный CLI на сервере, HTTP API — запасной путь за деньги.
    ai_chain: str = "codex_cli,api"
    ai_timeout: float = 300.0
    ai_concurrency: int = 1

    # Codex CLI (подписка ChatGPT, `codex login --device-auth` на сервере)
    codex_bin: str = "codex"
    codex_home: str = ""     # каталог авторизации; пусто = ~/.codex
    codex_model: str = ""
    # Включает биллинг по API-ключу вместо подписки — осознанный переход
    codex_use_api_key: bool = False
    # Песочница агента: read-only | workspace-write | danger-full-access
    codex_sandbox: str = "read-only"
    # Куда класть временные каталоги запусков CLI
    work_dir: str = "/tmp/pechkin-work"

    # --- ИИ: запасной путь через HTTP API ---
    # openai | gemini | anthropic | qwen | deepseek | selfhosted
    ai_provider: str = "openai"
    ai_api_key: str = ""
    ai_model: str = ""      # пусто = модель по умолчанию для провайдера
    ai_base_url: str = ""   # обязателен для selfhosted (OpenAI-совместимый API)

    # --- Значения по умолчанию для параметров (правятся из бота) ---
    tz_name: str = "Europe/Moscow"
    digest_period_hours: int = 24
    items_per_topic: int = 3
    max_user_topics: int = 3
    ingest_interval_minutes: int = 30
    max_items_per_source: int = 40
    news_page_size: int = 5
    ai_batch_size: int = 15
    ai_batch_chars: int = 24000
    article_fetch: bool = True
    article_read_limit: int = 60
    article_chars: int = 4000
    max_tags_per_item: int = 5
    max_user_source_requests: int = 3
    user_sources: bool = True
    summary_language: str = "русский"
    digest_header: str = "Топ тем"
    digest_footer: str = "Для изучения всех новостей можно перейти в @{bot}"
    digest_show_summary: bool = True
    digest_show_overview: bool = True
    digest_show_day_overview: bool = True
    digest_collapse_quotes: bool = True
    digest_show_tags: bool = False
    sent_history_days: int = 30

    # --- Тестовая площадка (создаётся при первом старте, если задана) ---
    default_feed_chat_id: int = 0
    default_feed_owner_id: int = 0

    log_level: str = "INFO"

    @property
    def super_admins(self) -> set[int]:
        return _ids(self.super_admin_ids) | _ids(self.admin_ids)

    @property
    def ai_providers(self) -> list[str]:
        return [p.strip() for p in self.ai_chain.split(",") if p.strip()]


settings = Settings()
