"""Сборка выпуска «Топ тем» и публикация его в площадку."""
import html
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)

from . import classify, db, params
from .config import settings
from .db import repo
from .db.models import Feed, NewsItem, Topic
from .timeutil import fmt_date

log = logging.getLogger(__name__)

PAGE_LIMIT = 3500  # запас до лимита Telegram в 4096 символов
THREAD_ERRORS = (
    "message thread not found",
    "topic_closed",
    "topic closed",
    "topic_deleted",
)
PERMANENT_ERRORS = (
    "chat not found",
    "bot was kicked",
    "bot is not a member",
    "not enough rights",
    "have no rights",
    "chat_write_forbidden",
    "chat was deleted",
)
TITLE_LIMIT = 180
SUMMARY_LIMIT = 220
SOURCE_LIMIT = 40
OVERVIEW_LIMIT = 220


@dataclass
class Block:
    topic: Topic
    items: list[NewsItem]
    total: int


def period_since(hours: int | None = None) -> datetime:
    hours = hours or params.get_int("digest_period_hours")
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def feed_period(feed: Feed) -> int:
    return feed.period_hours or params.get_int("digest_period_hours")


def feed_items_per_topic(feed: Feed) -> int:
    return feed.items_per_topic or params.get_int("items_per_topic")


def feed_language(feed: Feed) -> str:
    return feed.language or params.get_str("summary_language")


def feed_header(feed: Feed) -> str:
    return feed.header or params.get_str("digest_header")


def feed_footer(feed: Feed) -> str:
    return feed.footer if feed.footer is not None else params.get_str("digest_footer")


def _clip(text: str, limit: int = TITLE_LIMIT) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def collect_blocks(
    s,
    topics: list[Topic],
    period_hours: int,
    items_per_topic: int,
    exclude_ids: set[int] | None = None,
) -> list[Block]:
    since = period_since(period_hours)
    # одна новость нередко подходит сразу нескольким темам — в выпуске
    # показываем её только в первой, чтобы разделы не дублировали друг друга
    taken: set[int] = set(exclude_ids or ())
    blocks: list[Block] = []
    for topic in topics:
        total = await repo.count_for_topic(s, topic.id, since)
        items = await repo.items_for_topic(
            s,
            topic.id,
            since,
            limit=items_per_topic,
            by_importance=True,
            exclude_ids=taken,
        )
        taken.update(i.id for i in items)
        blocks.append(Block(topic=topic, items=items, total=total))
    return blocks


def render_block(
    block: Block,
    show_summary: bool,
    summaries: dict[int, str] | None = None,
    overview: str = "",
) -> str:
    """Раздел выпуска: шапка темы, обзорная фраза и новости-цитаты.

    Внутри новости порядок перевёрнут: сперва о чём она, и лишь потом источник
    со ссылкой — так список читают, а не сканируют. Каждая новость завёрнута в
    цитату, чтобы было видно, где кончается одна и начинается следующая.
    """
    parts = [f"{block.topic.emoji} <b>{html.escape(block.topic.title)}</b>".strip()]
    if overview:
        parts.append(f"<b>{html.escape(_clip(overview, OVERVIEW_LIMIT))}</b>")
    for n, item in enumerate(block.items, 1):
        summary = (summaries or {}).get(item.id, item.summary)
        text = _clip(summary, SUMMARY_LIMIT) if show_summary and summary else ""
        if not text:
            text = _clip(item.title)
        # точка перед разделителем «·» выглядит опечаткой, убираем
        text = text[:-1] if text.endswith(".") else text
        url = html.escape(item.url, quote=True)
        source = _clip(item.source_title, SOURCE_LIMIT) or "источник"
        link = f'<a href="{url}">{html.escape(source)}</a>'
        parts.append(f"<blockquote>{n}. {html.escape(text)} · {link}</blockquote>")
    if not block.items:
        parts.append("<blockquote>новых новостей нет</blockquote>")
    parts.append(f"    └ Всего новостей: {block.total}")
    return "\n\n".join(parts)


def render(
    blocks: list[Block],
    header: str,
    footer: str,
    period_hours: int,
    show_summary: bool = True,
    summaries: dict[int, str] | None = None,
    overviews: dict[int, str] | None = None,
) -> list[str]:
    """Собирает выпуск и режет его на сообщения по границам тем."""
    head = (
        f"📰 <b>{html.escape(header)}</b>\n"
        f"<i>{fmt_date()} · за последние {period_hours} ч.</i>"
    )
    tail = ""
    if footer:
        tail = "\n\n" + footer.replace("{bot}", settings.bot_username)
    pages: list[str] = []
    current = head
    for block in blocks:
        chunk = render_block(
            block, show_summary, summaries, (overviews or {}).get(block.topic.id, "")
        )
        candidate = current + "\n\n" + chunk
        if len(candidate) > PAGE_LIMIT and current != head:
            pages.append(current)
            current = chunk
        else:
            current = candidate
    pages.append(current)
    pages[-1] = pages[-1] + tail
    return pages


async def build_for_feed(feed: Feed, skip_sent: bool = True) -> tuple[list[str], list[int]]:
    """(страницы выпуска, id использованных новостей). Пусто — публиковать нечего."""
    period = feed_period(feed)
    per_topic = feed_items_per_topic(feed)
    async with db.session() as s:
        topics = await repo.feed_topics(s, feed.id)
        if not topics:
            return [], []
        exclude = await repo.sent_ids(s, feed.id) if skip_sent else set()
        blocks = await collect_blocks(s, topics, period, per_topic, exclude)
    if not any(b.items for b in blocks):
        return [], []
    summaries = await _localized_summaries(feed, blocks)
    pages = render(
        blocks,
        feed_header(feed),
        feed_footer(feed),
        period,
        params.get_bool("digest_show_summary"),
        summaries,
        await _overviews(feed, blocks, summaries),
    )
    used = [item.id for b in blocks for item in b.items]
    return pages, used


async def _localized_summaries(
    feed: Feed, blocks: list[Block]
) -> dict[int, str] | None:
    """Описания на языке площадки.

    Суть новости пишется один раз при разборе и общая для всех выпусков, так
    что площадке с другим языком её нужно перевести — один запрос к ИИ на весь
    выпуск. Совпадает язык — ничего не делаем.
    """
    language = feed_language(feed)
    if language.strip().casefold() == params.get_str("summary_language").strip().casefold():
        return None
    items = [item for block in blocks for item in block.items if item.summary]
    if not items:
        return None
    translated = await classify.translate([i.summary for i in items], language)
    return {item.id: text for item, text in zip(items, translated)}


async def _overviews(
    feed: Feed, blocks: list[Block], summaries: dict[int, str] | None = None
) -> dict[int, str]:
    """Обзорная фраза по каждому разделу — чтобы понять, читать список или нет.

    Один запрос к ИИ на весь выпуск. Отказал ИИ или он выключен — раздел просто
    останется без обзорной фразы, выпуск от этого не пострадает.
    """
    if not params.get_bool("digest_show_overview"):
        return {}
    sections = [b for b in blocks if b.items]
    if not sections:
        return {}
    texts = [
        [
            _clip((summaries or {}).get(i.id, i.summary) or i.title, SUMMARY_LIMIT)
            for i in b.items
        ]
        for b in sections
    ]
    phrases = await classify.overview(
        [b.topic.title for b in sections], texts, feed_language(feed)
    )
    return {
        b.topic.id: phrase
        for b, phrase in zip(sections, phrases)
        if phrase.strip()
    }


async def send_pages(
    bot: Bot, chat_id: int, pages: list[str], thread_id: int | None = None
) -> None:
    import asyncio

    extra = {"message_thread_id": thread_id} if thread_id else {}
    for page in pages:
        try:
            await bot.send_message(chat_id, page, **extra)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            await bot.send_message(chat_id, page, **extra)


async def publish(bot: Bot, feed_id: int, mark: bool = True) -> int:
    """Публикует выпуск в площадку. Возвращает число новостей в выпуске."""
    async with db.session() as s:
        feed = await repo.get_feed(s, feed_id)
        if feed is None:
            return 0
        chat_id, owner_id, thread_id = feed.chat_id, feed.owner_id, feed.thread_id
    pages, used = await build_for_feed(feed)
    if not pages:
        log.info("Площадка %s: свежих новостей нет, выпуск пропущен", feed_id)
        return 0
    try:
        await send_pages(bot, chat_id, pages, thread_id)
    except TelegramMigrateToChat as e:
        # обычную группу превратили в супергруппу — у неё новый chat_id,
        # старый больше не работает; переезжаем и досылаем выпуск
        chat_id = e.migrate_to_chat_id
        log.info("Площадка %s переехала в чат %s", feed_id, chat_id)
        async with db.session() as s:
            feed_id = await repo.move_feed_to_chat(s, feed_id, chat_id)
            await s.commit()
        await send_pages(bot, chat_id, pages, thread_id)
    except TelegramForbiddenError as e:
        log.warning("Нет доступа к чату %s: %s", chat_id, e)
        await _disable_feed(bot, feed_id, owner_id, str(e))
        return 0
    except TelegramBadRequest as e:
        if any(m in str(e).lower() for m in THREAD_ERRORS):
            # топик удалили или закрыли: выпуск важнее места, уходим в общий
            # поток чата и снимаем привязку, чтобы не спотыкаться каждый раз
            log.warning("Топик %s в чате %s недоступен: %s", thread_id, chat_id, e)
            async with db.session() as s:
                row = await repo.get_feed(s, feed_id)
                if row is not None:
                    row.thread_id = None
                await s.commit()
            await send_pages(bot, chat_id, pages)
            await _warn_owner(
                bot,
                owner_id,
                f"🧵 Топик <code>{thread_id}</code> недоступен — выпуск ушёл в общий "
                "поток чата, привязка к топику снята.",
            )
        elif not any(m in str(e).lower() for m in PERMANENT_ERRORS):
            raise
        else:
            # чат удалён, бота исключили, отобрали право писать — чинить
            # нечем, площадку выключаем, чтобы не долбиться в неё каждый раз
            log.warning("Публикация в %s невозможна: %s", chat_id, e)
            await _disable_feed(bot, feed_id, owner_id, str(e))
            return 0
    except Exception:
        log.exception("Не удалось опубликовать выпуск в %s", chat_id)
        raise
    async with db.session() as s:
        row = await repo.get_feed(s, feed_id)
        if row is not None:
            row.last_run_at = datetime.now(timezone.utc)
        if mark:
            await repo.mark_sent(s, feed_id, used)
        await s.commit()
    return len(used)


async def _warn_owner(bot: Bot, owner_id: int, text: str) -> None:
    try:
        await bot.send_message(owner_id, text)
    except Exception:
        log.info("Не удалось предупредить владельца площадки %s", owner_id)


async def _disable_feed(bot: Bot, feed_id: int, owner_id: int, reason: str) -> None:
    async with db.session() as s:
        row = await repo.get_feed(s, feed_id)
        if row is None:
            return
        row.enabled = False
        title = row.chat_title or str(row.chat_id)
        await s.commit()
    await _warn_owner(
        bot,
        owner_id,
        f"⚠️ Публикация в «{html.escape(title)}» отключена: бот не может туда "
        f"писать.\nПричина: {html.escape(reason[:200])}\n\n"
        "Проверьте, что бот добавлен в чат и имеет право отправлять сообщения, "
        "затем включите площадку заново.",
    )
