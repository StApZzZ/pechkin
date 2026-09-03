"""Сборка выпуска «Топ тем» и публикация его в площадку."""
import asyncio
import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)

from . import classify, db, params, summaries
from .config import settings
from .db import repo
from .db.models import Feed, NewsItem, Topic
from .timeutil import fmt_date

log = logging.getLogger(__name__)

# Telegram считает лимит в 4096 по ВИДИМОМУ тексту: html-теги в него не входят,
# а длина меряется в UTF-16. Поэтому страницу меряем так же (_page_size), иначе
# из-за цитат и ссылок выпуск режется на вдвое большее число сообщений.
PAGE_LIMIT = 3500  # запас до лимита Telegram в 4096 символов
# Второй предел — число сущностей разметки: сервер держит около сотни на
# сообщение, дальше приходит ENTITIES_TOO_LONG. Короткие заголовки без сути
# упираются в него раньше, чем в лимит длины.
ENTITY_LIMIT = 80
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
PARSE_ERRORS = ("can't parse entities", "unsupported start tag")
TITLE_LIMIT = 180
SUMMARY_LIMIT = 220
SOURCE_LIMIT = 40
OVERVIEW_LIMIT = 220
DAY_OVERVIEW_LIMIT = 220
FOOTER_LIMIT = 600
# Раскрывающаяся цитата короче трёх строк выглядит как обычная и не показывает
# кнопку: сворачивать раздел есть смысл, только если под кнопкой правда прячется
# текст, иначе мы теряем границы новостей и не выигрываем ни строчки экрана.
COLLAPSE_MIN_ITEMS = 2
COLLAPSE_MIN_CHARS = 240
TAGS_IN_LINE = 4  # больше не помещается в строку и перестаёт читаться
EXPANDABLE = "<blockquote expandable>"
# граница раздела должна читаться сильнее границы новости
SECTION_GAP = "\n\n\n"

_TAGS = re.compile(r"<[^>]+>")
_OPEN_TAG = re.compile(r"<(?!/)")


def _page_size(text: str) -> int:
    """Длина видимого текста в UTF-16 — так лимит считает Telegram."""
    return len(html.unescape(_TAGS.sub("", text)).encode("utf-16-le")) // 2


def _entities(text: str) -> int:
    return len(_OPEN_TAG.findall(text))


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
    flt: repo.Filters | None = None,
) -> list[Block]:
    since = period_since(period_hours)
    # одна новость нередко подходит сразу нескольким темам — в выпуске
    # показываем её только в первой, чтобы разделы не дублировали друг друга
    taken: set[int] = set(exclude_ids or ())
    blocks: list[Block] = []
    for topic in topics:
        total = await repo.count_for_topic(s, topic.id, since, taken, flt)
        items = await repo.items_for_topic(
            s,
            topic.id,
            since,
            limit=items_per_topic,
            by_importance=True,
            exclude_ids=taken,
            flt=flt,
        )
        taken.update(i.id for i in items)
        blocks.append(Block(topic=topic, items=items, total=total))
    return blocks


def tags_line(tags) -> str:
    """Строка тегов новости. Решётки нет: их и так много на экране."""
    names = [t.label for t in (tags or [])][:TAGS_IN_LINE]
    return " · ".join(html.escape(name) for name in names if name)


def _item_line(
    n: int,
    item: NewsItem,
    show_summary: bool,
    summaries: dict[int, str] | None = None,
    tags: dict[int, list] | None = None,
) -> str:
    """Пункт списка: сперва о чём новость, в конце — источник со ссылкой."""
    summary = (summaries or {}).get(item.id, item.summary)
    text = _clip(summary, SUMMARY_LIMIT) if show_summary and summary else ""
    if not text:
        # заголовок бота, а не источника: он написан по полному тексту статьи
        text = _clip(item.display_title)
    # точка перед разделителем «·» выглядит опечаткой, убираем
    text = text[:-1] if text.endswith(".") else text
    url = html.escape(item.url, quote=True)
    source = _clip(item.source_title, SOURCE_LIMIT) or "источник"
    line = f'{n}. {html.escape(text)} · <a href="{url}">{html.escape(source)}</a>'
    marks = tags_line((tags or {}).get(item.id)) if tags else ""
    if marks:
        line += f"\n    <i>{marks}</i>"
    return line


def render_block(
    block: Block,
    show_summary: bool,
    summaries: dict[int, str] | None = None,
    overview: str = "",
    collapse: bool = False,
    tags: dict[int, list] | None = None,
) -> str:
    """Раздел выпуска: шапка темы, обзорная фраза и новости-цитаты.

    Внутри новости порядок перевёрнут: сперва о чём она, и лишь потом источник
    со ссылкой — так список читают, а не сканируют.

    Цитата показывает, где кончается одна новость и начинается следующая.
    Режима ровно два, и они несовместимы: либо каждая новость своей цитатой,
    либо весь раздел одной раскрывающейся — вложенные цитаты Telegram молча
    выбрасывает, не сообщая об ошибке.
    """
    head = f"{html.escape(block.topic.emoji)} <b>{html.escape(block.topic.title)}</b>".strip()
    if overview:
        head += f"\n<i>{html.escape(_clip(overview, OVERVIEW_LIMIT))}</i>"
    if not block.items:
        return head + "\n<i>новых новостей нет</i>"

    lines = [_item_line(n, item, show_summary, summaries, tags)
             for n, item in enumerate(block.items, 1)]
    body = "\n\n".join(lines)
    if collapse and len(lines) >= COLLAPSE_MIN_ITEMS and _page_size(body) >= COLLAPSE_MIN_CHARS:
        quotes = f"{EXPANDABLE}{body}</blockquote>"
    else:
        quotes = "\n\n".join(f"<blockquote>{line}</blockquote>" for line in lines)
    # счётчик всегда снаружи цитаты: в свёрнутом виде это единственный намёк,
    # что за кнопкой осталось ещё сто новостей
    return f"{head}\n\n{quotes}\n    └ Показано {len(lines)} из {block.total}"


def render(
    blocks: list[Block],
    header: str,
    footer: str,
    period_hours: int,
    show_summary: bool = True,
    summaries: dict[int, str] | None = None,
    overviews: dict[int, str] | None = None,
    day_overview: str = "",
    collapse: bool = False,
    tags: dict[int, list] | None = None,
) -> list[str]:
    """Собирает выпуск и режет его на сообщения по границам тем."""
    head = (
        f"📰 <b>{html.escape(header)}</b>\n"
        f"<i>{fmt_date()} · за последние {period_hours} ч.</i>"
    )
    if day_overview:
        # маркер — эмодзи, а не слово: у площадки может быть свой язык
        head += f"\n\n💡 <b>{html.escape(_clip(day_overview, DAY_OVERVIEW_LIMIT))}</b>"
    tail = ""
    if footer:
        tail = "\n\n" + html.escape(
            _clip(footer.replace("{bot}", settings.bot_username), FOOTER_LIMIT)
        )
    pages: list[str] = []
    current = head
    size, entities = _page_size(head), _entities(head)
    for block in blocks:
        chunk = render_block(block, show_summary, summaries,
                             (overviews or {}).get(block.topic.id, ""), collapse, tags)
        add, ent = _page_size(SECTION_GAP + chunk), _entities(chunk)
        if (size + add > PAGE_LIMIT or entities + ent > ENTITY_LIMIT) and current != head:
            pages.append(current)
            current, size, entities = chunk, _page_size(chunk), ent
        else:
            current += SECTION_GAP + chunk
            size, entities = size + add, entities + ent
    pages.append(current)
    if tail:
        # страница набирается под самый лимит, поэтому подпись, приклеенная
        # вслепую, способна вытолкнуть последнее сообщение за 4096 — и тогда
        # выпуск не досылается, а на следующем прогоне уходит заново
        if _page_size(pages[-1]) + _page_size(tail) > PAGE_LIMIT:
            pages.append(tail.lstrip("\n"))
        else:
            pages[-1] += tail
    return pages


async def build_for_feed(feed: Feed, skip_sent: bool = True) -> tuple[list[str], list[int]]:
    """(страницы выпуска, id использованных новостей). Пусто — публиковать нечего."""
    period = feed_period(feed)
    per_topic = feed_items_per_topic(feed)
    show_tags = params.get_bool("digest_show_tags")
    async with db.session() as s:
        topics = await repo.feed_topics(s, feed.id)
        if not topics:
            return [], []
        exclude = await repo.sent_ids(s, feed.id) if skip_sent else set()
        flt = await repo.feed_filters(s, feed)
        blocks = await collect_blocks(s, topics, period, per_topic, exclude, flt)
        used = [item.id for b in blocks for item in b.items]
        tags = await repo.tags_for_items(s, used) if show_tags else None
    if not any(b.items for b in blocks):
        return [], []
    texts = await _localized_summaries(feed, blocks)
    day, overviews = await _overviews(feed, blocks)
    pages = render(
        blocks,
        feed_header(feed),
        feed_footer(feed),
        period,
        params.get_bool("digest_show_summary"),
        texts,
        overviews,
        day,
        params.get_bool("digest_collapse_quotes"),
        tags,
    )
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
    items = [
        item for block in blocks for item in block.items if item.summary or item.headline
    ]
    if not items:
        return None
    translated = await classify.translate(
        [i.summary or i.display_title for i in items], language
    )
    return {item.id: text for item, text in zip(items, translated)}


async def _overviews(feed: Feed, blocks: list[Block]) -> tuple[str, dict[int, str]]:
    """Обзорные фразы выпуска — готовые, из таблицы саммари.

    Считаются один раз на всю ленту сразу после разбора новостей
    (app/summaries.py), поэтому здесь запроса к ИИ нет: площадка либо берёт
    готовую фразу, либо (при своём языке) один раз получает её перевод.

    Фраза дня — про весь поток новостей. Площадке, которая показывает не все
    общие темы, она не подходит: в ней сказано и про разделы, которых в выпуске
    нет. Такому выпуску фразы дня не будет — соврать хуже, чем промолчать.
    """
    day_on = params.get_bool("digest_show_day_overview")
    topic_on = params.get_bool("digest_show_overview")
    sections = [b for b in blocks if b.items]
    if not sections or not (day_on or topic_on):
        return "", {}
    shown = {b.topic.id for b in blocks}
    want_day = day_on and (await summaries.covered_topic_ids()) <= shown
    day, phrases = await summaries.for_topics(
        [b.topic.id for b in sections], feed_language(feed), want_day
    )
    return (day if want_day else ""), (phrases if topic_on else {})


async def _send_one(bot: Bot, chat_id: int, text: str, extra: dict) -> None:
    try:
        await bot.send_message(chat_id, text, **extra)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        await bot.send_message(chat_id, text, **extra)


async def send_pages(
    bot: Bot, chat_id: int, pages: list[str], thread_id: int | None = None
) -> None:
    extra = {"message_thread_id": thread_id} if thread_id else {}
    plain = False  # сервер не понял раскрывающуюся цитату — остальные шлём без неё
    for page in pages:
        if plain:
            page = page.replace(EXPANDABLE, "<blockquote>")
        try:
            await _send_one(bot, chat_id, page, extra)
        except TelegramBadRequest as e:
            # раскрывающиеся цитаты понимает Bot API 7.4 и новее; на сервере
            # постарше выпуск важнее оформления — шлём обычной цитатой
            if EXPANDABLE not in page or not any(
                m in str(e).lower() for m in PARSE_ERRORS
            ):
                raise
            log.warning("Раскрывающаяся цитата не принята (%s), шлю обычной", e)
            plain = True
            await _send_one(bot, chat_id, page.replace(EXPANDABLE, "<blockquote>"), extra)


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
