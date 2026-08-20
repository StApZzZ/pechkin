"""Первичное наполнение БД: админы, темы, источники, тестовая площадка."""
import logging
import re
from datetime import datetime, timezone

from . import db
from .config import settings
from .data.defaults import DEFAULT_SOURCES, DEFAULT_TOPICS
from .db import repo
from .db.models import GLOBAL
from .timeutil import compute_next_run

log = logging.getLogger(__name__)

TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
    "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(title: str, fallback: str = "topic") -> str:
    text = "".join(TRANSLIT.get(ch, ch) for ch in title.lower())
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return (text or fallback)[:40]


async def unique_slug(s, title: str, owner_id: int) -> str:
    base = slugify(title)
    slug = base
    n = 2
    while await repo.topic_by_slug(s, slug, owner_id) is not None:
        slug = f"{base}-{n}"
        n += 1
    return slug


async def run() -> None:
    async with db.session() as s:
        # права живут в .env; в базе только отметка — чтобы старые выдачи
        # прав из бота не пережили смену модели
        for user in await repo.admin_users(s):
            if user.id not in settings.super_admins:
                await repo.set_admin(s, user.id, False)
                log.info("Снята устаревшая отметка админа с %s", user.id)
        for uid in settings.super_admins:
            await repo.set_admin(s, uid, True)

        if not await repo.global_topics(s, enabled_only=False):
            for spec in DEFAULT_TOPICS:
                await repo.create_topic(
                    s,
                    slug=spec["slug"],
                    title=spec["title"],
                    keywords=spec["keywords"],
                    emoji=spec["emoji"],
                    owner_id=GLOBAL,
                )
            log.info("Заведены темы по умолчанию: %s", len(DEFAULT_TOPICS))

        if not await repo.sources(s):
            for kind, url, title in DEFAULT_SOURCES:
                await repo.create_source(s, kind, url, title)
            log.info("Заведены источники по умолчанию: %s", len(DEFAULT_SOURCES))

        if settings.default_feed_chat_id:
            existing = await repo.feed_for_chat(s, settings.default_feed_chat_id)
            if existing is None:
                topic_ids = [t.id for t in await repo.global_topics(s)]
                owner = settings.default_feed_owner_id or next(
                    iter(settings.super_admins), 0
                )
                if owner:
                    await repo.ensure_user(s, owner)
                feed = await repo.create_feed(
                    s,
                    chat_id=settings.default_feed_chat_id,
                    owner_id=owner,
                    kind="chat",
                    chat_title="Тестовая площадка",
                    topic_ids=topic_ids,
                )
                feed.next_run_at = compute_next_run(feed.times, feed.days)
                log.info("Заведена площадка %s", settings.default_feed_chat_id)

        # площадки без рассчитанного времени следующего выпуска
        now = datetime.now(timezone.utc)
        for feed in await repo.all_feeds(s):
            if feed.enabled and feed.next_run_at is None:
                feed.next_run_at = compute_next_run(feed.times, feed.days, after=now)
        await s.commit()
