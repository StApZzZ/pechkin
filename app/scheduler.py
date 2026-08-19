"""Фоновые циклы: опрос источников и публикация выпусков по расписанию."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot

from . import db, ingest, params
from .db import repo
from .digest import publish
from .timeutil import compute_next_run

log = logging.getLogger(__name__)

PUBLISH_CHECK_INTERVAL = 30  # с


async def _publish_tick(bot: Bot) -> None:
    now = datetime.now(timezone.utc)
    async with db.session() as s:
        due = await repo.due_feeds(s, now)
        jobs: list[int] = []
        for feed in due:
            # сдвигаем расписание сразу, чтобы сбойный выпуск не зациклился
            feed.next_run_at = compute_next_run(feed.times, feed.days, after=now)
            jobs.append(feed.id)
        await s.commit()
    for feed_id in jobs:
        try:
            count = await publish(bot, feed_id)
            log.info("Площадка %s: опубликовано новостей %s", feed_id, count)
        except Exception:
            log.exception("Сбой публикации выпуска площадки %s", feed_id)


async def publisher_loop(bot: Bot) -> None:
    log.info("Планировщик публикаций запущен")
    while True:
        try:
            await _publish_tick(bot)
        except Exception:
            log.exception("Ошибка планировщика публикаций")
        await asyncio.sleep(PUBLISH_CHECK_INTERVAL)


async def ingest_loop() -> None:
    log.info("Сборщик новостей запущен")
    next_cleanup = datetime.now(timezone.utc)
    while True:
        try:
            await ingest.run_once()
            now = datetime.now(timezone.utc)
            if now >= next_cleanup:
                await ingest.cleanup()
                next_cleanup = now + timedelta(hours=12)
        except Exception:
            log.exception("Ошибка сбора новостей")
        await asyncio.sleep(max(1, params.get_int("ingest_interval_minutes")) * 60)
