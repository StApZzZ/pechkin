"""Сбор новостей: опрос источников, вычитывание по ссылке, разбор, саммари.

Проход устроен четырьмя шагами, и порядок в нём главное:

1. опрос источников — из лент приезжают заголовок и анонс;
2. вычитывание — бот идёт по ссылке и забирает текст статьи целиком;
3. разбор — ИИ по полному тексту пишет свой заголовок, суть, темы и теги;
4. саммари — когда разобрано всё, считаются фразы про разделы и про день.

Шаг 3 не начинается раньше шага 2 для той же новости: иначе заголовок был бы
написан по анонсу из ленты за минуту до того, как приедет сама статья.
"""
import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from . import classify, db, params, summaries
from .classify import classify_batch
from .db import repo
from .db.models import READ_FAIL, READ_OK, READ_SKIP, NewsItem
from .sources import RawItem, article, rss, telegram

log = logging.getLogger(__name__)

TRACKING_PARAMS = ("utm_", "yclid", "fbclid", "gclid", "from=rss", "_openstat")
NON_WORD_RE = re.compile(r"[^0-9a-zа-яё]+")
CLASSIFY_LIMIT = 200  # новостей за один проход
# Сколько страниц тянем одновременно. Больше десятка — и бот начинает выглядеть
# для сайта-источника как сканер, меньше пяти — проход не укладывается в цикл.
READ_CONCURRENCY = 6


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


async def _read_one(item) -> tuple[int, str, str, str]:
    """(id, состояние, текст, ошибка) для одной новости."""
    if not article.is_fetchable(item.url):
        # пост Telegram-канала: его текст уже приехал целиком вместе с лентой
        return item.id, READ_SKIP, "", ""
    try:
        return item.id, READ_OK, await article.fetch(item.url), ""
    except RuntimeError as e:
        return item.id, READ_FAIL, "", str(e)[:200]
    except Exception as e:  # чужая страница может уронить разбор чем угодно
        log.info("Не вышло вычитать %s: %s", item.url, e)
        return item.id, READ_FAIL, "", f"{type(e).__name__}: {e}"[:200]


async def read_pending() -> tuple[int, int]:
    """Вычитывает статьи по ссылкам. Возвращает (получилось, не получилось).

    Выключенное вычитывание — не «отложить», а «не надо»: новости сразу
    помечаются skip, иначе разбор встал бы в ожидании текста, которого никто не
    собирается забирать.
    """
    if not params.get_bool("article_fetch"):
        async with db.session() as s:
            skipped = await repo.mark_unread_skipped(s)
            await s.commit()
        if skipped:
            log.info("Вычитывание выключено: %s новостей помечены к разбору", skipped)
        return 0, 0

    limit = max(1, params.get_int("article_read_limit"))
    async with db.session() as s:
        items = await repo.unread_items(s, limit)
    if not items:
        return 0, 0

    gate = asyncio.Semaphore(READ_CONCURRENCY)

    async def guarded(item):
        async with gate:
            return await _read_one(item)

    results = await asyncio.gather(*(guarded(i) for i in items))
    ok = fail = 0
    async with db.session() as s:
        for news_id, state, text, error in results:
            row = await s.get(NewsItem, news_id)
            if row is None:
                continue
            row.read_state = state
            row.read_error = error or None
            if text:
                row.article = text
            if state == READ_OK:
                ok += 1
            elif state == READ_FAIL:
                fail += 1
        await s.commit()
    log.info("Вычитано статей: %s, не отдались: %s", ok, fail)
    return ok, fail


def _fit_batch(items: list, max_items: int, max_chars: int, per_item: int) -> list:
    """Пачка для одного запроса к ИИ: и по числу новостей, и по объёму текста.

    Полный текст статьи в десятки раз длиннее анонса, поэтому одного лишь
    ограничения «15 новостей за раз» стало мало: пятнадцать лонгридов не влезут
    ни в контекст модели, ни в таймаут. Одна новость проходит всегда — иначе
    единственный сверхдлинный текст заткнул бы очередь навсегда.

    Считаем ровно то, что уедет в промпт: в запрос идёт не вся статья, а
    первые per_item символов. Мерить хранимую длину значит завысить объём в
    несколько раз — пачки выходят по одной новости, и запросов к ИИ втрое
    больше, чем нужно.
    """
    out: list = []
    total = 0
    for item in items:
        size = min(len(classify.item_text(item)), per_item)
        if out and (len(out) >= max_items or total + size > max_chars):
            break
        out.append(item)
        total += size
        if len(out) >= max_items:
            break
    return out


async def classify_pending() -> int:
    """Разбирает всё вычитанное: заголовок, суть, темы, теги. Возвращает число."""
    batch_size = max(1, params.get_int("ai_batch_size"))
    batch_chars = max(2000, params.get_int("ai_batch_chars"))
    per_item = max(400, params.get_int("article_chars"))
    max_tags = max(0, params.get_int("max_tags_per_item"))
    processed = 0
    while processed < CLASSIFY_LIMIT:
        async with db.session() as s:
            topics = await repo.classifiable_topics(s)
            queue = await repo.unclassified_items(s, batch_size)
        items = _fit_batch(queue, batch_size, batch_chars, per_item)
        if not items:
            break
        verdicts = await classify_batch(items, topics)
        async with db.session() as s:
            for item, verdict in zip(items, verdicts):
                row = await s.get(NewsItem, item.id)
                if row is None:
                    continue
                row.headline = verdict.headline[:400]
                row.summary = verdict.summary[:500]
                row.importance = verdict.importance
                row.classified = True
                await repo.set_item_topics(s, row.id, verdict.topic_ids)
                await repo.set_item_tags(s, row.id, verdict.tags[:max_tags])
            await s.commit()
        processed += len(items)
    return processed


async def reclassify_all() -> None:
    """Помечает все новости как неразобранные — например, после правки тем."""
    async with db.session() as s:
        from sqlalchemy import update

        await s.execute(update(NewsItem).values(classified=False))
        await s.commit()


async def reread_recent(days: int = 3) -> int:
    """Помечает свежие новости к повторному вычитыванию по ссылке.

    Нужно, когда вычитывание включили после того, как лента уже набралась:
    иначе полный текст появился бы только у новостей, пришедших с этой минуты.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with db.session() as s:
        count = await repo.mark_for_reread(s, since)
        await s.commit()
    log.info("К повторному вычитыванию помечено новостей: %s", count)
    return count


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
                haystack = f"{item.title}\n{item.headline}\n{item.full_text}".lower()
                if any(p.search(haystack) for p in patterns):
                    if await repo.link_topic(s, item.id, topic.id):
                        linked += 1
            offset += len(items)
        await s.commit()
    log.info("Тема %s: привязано новостей из архива %s", topic_id, linked)
    return linked


async def cleanup() -> None:
    """Чистит старые новости, историю отправок и осиротевшие теги."""
    days = params.get_int("sent_history_days")
    before = datetime.now(timezone.utc) - timedelta(days=days)
    async with db.session() as s:
        removed = await repo.purge_items_before(s, before)
        await repo.prune_sent(s, before)
        # счётчик использований копится при разборе, а новости с тех пор
        # удалялись — без пересчёта справочник тегов врёт тем сильнее, чем
        # дольше живёт бот
        await repo.refresh_tag_uses(s)
        dropped = await repo.purge_unused_tags(s)
        await s.commit()
    if removed or dropped:
        log.info("Удалено устаревших новостей: %s, тегов: %s", removed, dropped)


async def run_once() -> dict:
    added, errors = await ingest_sources()
    read_ok, read_fail = await read_pending()
    classified = await classify_pending()
    sections = await summaries.rebuild_if_needed(bool(classified))
    log.info(
        "Сбор новостей: добавлено %s, вычитано %s, разобрано %s, "
        "саммари по %s разделам, ошибок источников %s",
        added, read_ok, classified, sections, errors,
    )
    return {
        "added": added,
        "read": read_ok,
        "read_failed": read_fail,
        "classified": classified,
        "sections": sections,
        "errors": errors,
    }
