"""Сбор новостей из источников и раскладка их по темам."""
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from . import db, params
from .classify import classify_batch
from .db import repo
from .db.models import NewsItem
from .sources import RawItem, rss, telegram

log = logging.getLogger(__name__)

TRACKING_PARAMS = ("utm_", "yclid", "fbclid", "gclid", "from=rss", "_openstat")
NON_WORD_RE = re.compile(r"[^0-9a-zа-яё]+")
CLASSIFY_LIMIT = 200  # новостей за один проход


def normalize_url(url: str) -> str:
    url = url.strip()
    if "?" in url:
        base, _, query = url.partition("?")
        kept = [
            part
            for part in query.split("&")
            if part and not any(part.lower().startswith(p) or p in part.lower() for p in TRACKING_PARAMS)
        ]
        url = base + ("?" + "&".join(kept) if kept else "")
    return url.rstrip("/")


def url_hash(url: str) -> str:
    return hashlib.sha1(normalize_url(url).lower().encode("utf-8")).hexdigest()


def title_hash(title: str) -> str:
    norm = NON_WORD_RE.sub(" ", (title or "").lower()).strip()
    return hashlib.sha1(" ".join(norm.split()).encode("utf-8")).hexdigest()


async def _fetch_source(src) -> tuple[str, list[RawItem]]:
    limit = params.get_int("max_items_per_source")
    if src.kind == "tg":
        return await telegram.fetch(src.url, limit)
    return await rss.fetch(src.url, limit)


async def ingest_sources() -> tuple[int, int]:
    """Опрашивает все включённые источники. Возвращает (новых новостей, ошибок)."""
    now = datetime.now(timezone.utc)
    horizon = now - timedelta(hours=max(params.get_int("digest_period_hours") * 2, 48))
    dup_window = now - timedelta(days=3)
    added = errors = 0

    async with db.session() as s:
        sources = await repo.sources(s, enabled_only=True)

    for src in sources:
        try:
            feed_title, items = await _fetch_source(src)
        except Exception as e:
            errors += 1
            log.warning("Источник %s недоступен: %s", src.url, e)
            async with db.session() as s:
                row = await repo.get_source(s, src.id)
                if row is not None:
                    row.last_error = str(e)[:256]
                    row.last_fetch_at = now
                await s.commit()
            continue

        async with db.session() as s:
            row = await repo.get_source(s, src.id)
            if row is None:
                continue
            if feed_title and not row.title:
                row.title = feed_title[:128]
            row.last_error = None
            row.last_fetch_at = now
            source_title = row.title or feed_title or row.url

            fresh = [i for i in items if i.published_at >= horizon]
            hashes = {url_hash(i.url): i for i in fresh}
            known = await repo.known_hashes(s, list(hashes))
            for uh, item in hashes.items():
                if uh in known:
                    continue
                th = title_hash(item.title)
                if await repo.title_hash_exists(s, th, dup_window):
                    continue
                await repo.add_item(
                    s,
                    NewsItem(
                        source_id=row.id,
                        source_title=source_title[:128],
                        url=normalize_url(item.url),
                        url_hash=uh,
                        title_hash=th,
                        title=item.title[:400],
                        body=item.body,
                        published_at=item.published_at,
                        fetched_at=now,
                    ),
                )
                added += 1
            await s.commit()
    return added, errors


async def classify_pending() -> int:
    """Раскладывает по темам всё, что ещё не разложено. Возвращает число новостей."""
    batch_size = max(1, params.get_int("ai_batch_size"))
    processed = 0
    while processed < CLASSIFY_LIMIT:
        async with db.session() as s:
            topics = await repo.classifiable_topics(s)
            items = await repo.unclassified_items(s, batch_size)
        if not items:
            break
        verdicts = await classify_batch(items, topics)
        async with db.session() as s:
            for item, verdict in zip(items, verdicts):
                row = await s.get(NewsItem, item.id)
                if row is None:
                    continue
                row.summary = verdict.summary[:500]
                row.importance = verdict.importance
                row.classified = True
                await repo.set_item_topics(s, row.id, verdict.topic_ids)
            await s.commit()
        processed += len(items)
    return processed


async def reclassify_all() -> None:
    """Помечает все новости как неразобранные — например, после правки тем."""
    async with db.session() as s:
        from sqlalchemy import update

        await s.execute(update(NewsItem).values(classified=False))
        await s.commit()


async def backfill_topic(topic_id: int, days: int = 14) -> int:
    """Прогоняет ключевые слова новой темы по уже собранным новостям.

    Нужен, чтобы тема наполнилась сразу после создания, не дожидаясь
    переразбора всей ленты через ИИ.
    """
    from .classify import topic_patterns

    since = datetime.now(timezone.utc) - timedelta(days=days)
    linked = 0
    async with db.session() as s:
        topic = await repo.get_topic(s, topic_id)
        if topic is None:
            return 0
        patterns = topic_patterns(topic)
        if not patterns:
            return 0
        offset = 0
        while True:
            items = await repo.latest_items(s, since, limit=200, offset=offset)
            if not items:
                break
            for item in items:
                haystack = f"{item.title}\n{item.body}".lower()
                if any(p.search(haystack) for p in patterns):
                    if await repo.link_topic(s, item.id, topic.id):
                        linked += 1
            offset += len(items)
        await s.commit()
    log.info("Тема %s: привязано новостей из архива %s", topic_id, linked)
    return linked


async def cleanup() -> None:
    """Чистит старые новости и историю отправок."""
    days = params.get_int("sent_history_days")
    before = datetime.now(timezone.utc) - timedelta(days=days)
    async with db.session() as s:
        removed = await repo.purge_items_before(s, before)
        await repo.prune_sent(s, before)
        await s.commit()
    if removed:
        log.info("Удалено устаревших новостей: %s", removed)


async def run_once() -> dict:
    added, errors = await ingest_sources()
    classified = await classify_pending()
    log.info(
        "Сбор новостей: добавлено %s, разобрано %s, ошибок источников %s",
        added, classified, errors,
    )
    return {"added": added, "classified": classified, "errors": errors}
