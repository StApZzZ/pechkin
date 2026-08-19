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
    # Супер-админ: назначает и снимает админов. Правится только здесь.
    super_admin_ids: str = "514678162"
    # Админы «из коробки» (список тем, источники, площадки). CSV id.
    admin_ids: str = ""

    # --- База данных ---
    database_url: str = "postgresql+asyncpg://pechkin:pechkin@db:5432/pechkin"

    # --- ИИ-провайдер ---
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
    digest_header: str = "Топ тем"
    digest_footer: str = "Для изучения всех новостей можно перейти в @{bot}"
    digest_show_summary: bool = True
    sent_history_days: int = 30

    # --- Тестовая площадка (создаётся при первом старте, если задана) ---
    default_feed_chat_id: int = 0
    default_feed_owner_id: int = 0

    log_level: str = "INFO"

    @property
    def super_admins(self) -> set[int]:
        return _ids(self.super_admin_ids)

    @property
    def initial_admins(self) -> set[int]:
        return _ids(self.admin_ids)


settings = Settings()
