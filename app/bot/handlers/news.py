"""Просмотр новостей в личке: темы, теги, страницы и скрытие лишнего.

Лента здесь личная: скрытые пользователем теги и источники из неё вычитаются
сразу — теми же фильтрами, по которым потом собирается его личная сводка.
Скрыть можно, не выходя из списка: кнопки 🙈 стоят прямо под ним, потому что
решение «это мне не интересно» приходит во время чтения, а не в настройках.
"""
import html
import math

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ... import db, params
from ...db import repo
from ...db.models import FILTER_SOURCE, FILTER_TAG, SCOPE_USER, Topic
from ...digest import period_since
from .. import keyboards as kb
from .. import texts
from ..common import news_line, safe_edit

router = Router(name="news")

# Клавиатура Telegram держит около сотни кнопок, а на странице из двадцати
# новостей тегов набирается вдвое больше. Показываем самые частые: скрывают
# обычно то, что мозолит глаза, а не то, что попалось однажды.
HIDE_TAGS = 18
HIDE_SOURCES = 10


async def _topics_view(user_id: int) -> tuple[str, object]:
    since = period_since()
    async with db.session() as s:
        topics = await repo.visible_topics(s, user_id)
        flt = await repo.user_filters(s, user_id)
        counts = {t.id: await repo.count_for_topic(s, t.id, since, flt=flt) for t in topics}
        total = await repo.count_since(s, since, flt)
        hidden = len(flt.sources) + len(flt.tags)
    if not total:
        return (
            texts.NEWS_EMPTY.format(minutes=params.get_int("ingest_interval_minutes")),
            kb.news_topics_kb(topics, counts, hidden),
        )
    text = (
        f"📰 <b>Новости</b>\n"
        f"За последние {params.get_int('digest_period_hours')} ч. собрано "
        f"{total} новостей.\n\nВыберите тему 👇"
    )
    return text, kb.news_topics_kb(topics, counts, hidden)


async def show_topics(message: Message, user_id: int) -> None:
    text, markup = await _topics_view(user_id)
    await message.answer(text, reply_markup=markup)


@router.message(F.chat.type == "private", Command("news"))
async def cmd_news(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_topics(message, message.from_user.id)


@router.callback_query(kb.NewsCb.filter(F.action == "topics"))
async def cb_topics(cb: CallbackQuery) -> None:
    text, markup = await _topics_view(cb.from_user.id)
    await safe_edit(cb, text, markup)
    await cb.answer()


def _render_items(title: str, subtitle: str, items, tags: dict) -> str:
    if not items:
        return f"{title}\n<i>{subtitle}</i>\n\nЗдесь пока пусто."
    body = "\n\n".join(
        news_line(i, item, tags=tags.get(item.id))
        for i, item in enumerate(items, 1)
    )
    return f"{title}\n<i>{subtitle}</i>\n\n{body}"


def _quick_hide(tags: dict, hidden: set[int]) -> list:
    """Самые частые теги страницы — те, что стоит предложить скрыть первыми."""
    counts: dict[int, int] = {}
    seen: dict[int, object] = {}
    for row in tags.values():
        for tag in row:
            if tag.id in hidden:
                continue
            counts[tag.id] = counts.get(tag.id, 0) + 1
            seen[tag.id] = tag
    best = sorted(counts, key=lambda tid: (-counts[tid], seen[tid].slug))
    return [seen[tid] for tid in best[: kb.QUICK_HIDE]]


# --- Лента темы ---

async def _topic_page(user_id: int, topic_id: int, page: int, mode: str):
    """(текст, клавиатура) либо None, если тема пропала или чужая."""
    page_size = params.get_int("news_page_size")
    hours = params.get_int("digest_period_hours")
    since = period_since(hours)
    by_importance = mode == "top"
    async with db.session() as s:
        topic: Topic | None = await repo.get_topic(s, topic_id)
        if topic is None or (not topic.is_global and topic.owner_id != user_id):
            return None
        flt = await repo.user_filters(s, user_id)
        total = await repo.count_for_topic(s, topic.id, since, flt=flt)
        items = await repo.items_for_topic(
            s,
            topic.id,
            since,
            limit=page_size,
            offset=page * page_size,
            by_importance=by_importance,
            flt=flt,
        )
        tags = await repo.tags_for_items(s, [i.id for i in items])
    pages = max(1, math.ceil(total / page_size))
    title = f"{topic.emoji} <b>{html.escape(topic.title)}</b>".strip()
    subtitle = (
        f"за {hours} ч. · всего {total} · "
        + ("сначала важные 🔥" if by_importance else "сначала свежие 🕓")
    )
    return (
        _render_items(title, subtitle, items, tags),
        kb.news_page_kb(
            topic.id, page, pages, mode, quick=_quick_hide(tags, flt.tags)
        ),
    )


@router.callback_query(kb.NewsCb.filter(F.action == "topic"))
async def cb_topic(cb: CallbackQuery, callback_data: kb.NewsCb) -> None:
    view = await _topic_page(
        cb.from_user.id, callback_data.topic_id, callback_data.page, callback_data.mode
    )
    if view is None:
        await cb.answer("Тема недоступна", show_alert=True)
        return
    await safe_edit(cb, *view)
    await cb.answer()


async def _fresh_page(user_id: int, page: int):
    page_size = params.get_int("news_page_size")
    hours = params.get_int("digest_period_hours")
    since = period_since(hours)
    async with db.session() as s:
        flt = await repo.user_filters(s, user_id)
        total = await repo.count_since(s, since, flt)
        items = await repo.latest_items(
            s, since, limit=page_size, offset=page * page_size, flt=flt
        )
        tags = await repo.tags_for_items(s, [i.id for i in items])
    pages = max(1, math.ceil(total / page_size))
    return (
        _render_items(
            "🕓 <b>Свежее по всем темам</b>", f"за {hours} ч. · всего {total}", items, tags
        ),
        kb.news_page_kb(
            0, page, pages, "new", action="fresh", quick=_quick_hide(tags, flt.tags)
        ),
    )


@router.callback_query(kb.NewsCb.filter(F.action == "fresh"))
async def cb_fresh(cb: CallbackQuery, callback_data: kb.NewsCb) -> None:
    await safe_edit(cb, *await _fresh_page(cb.from_user.id, callback_data.page))
    await cb.answer()


# --- Лента по тегу ---

async def _tag_page(user_id: int, tag_id: int, page: int):
    page_size = params.get_int("news_page_size")
    hours = params.get_int("digest_period_hours")
    since = period_since(hours)
    async with db.session() as s:
        tag = await repo.get_tag(s, tag_id)
        if tag is None:
            return None
        flt = await repo.user_filters(s, user_id)
        # свой тег из фильтра не вычитаем: иначе экран «скрытый тег» пуст, и
        # вернуть его обратно неоткуда
        only = repo.Filters(sources=flt.sources, only_tags=frozenset({tag.id}))
        total = await repo.count_since(s, since, only)
        items = await repo.latest_items(
            s, since, limit=page_size, offset=page * page_size, flt=only
        )
        tags = await repo.tags_for_items(s, [i.id for i in items])
        hidden = tag.id in flt.tags
    pages = max(1, math.ceil(total / page_size))
    return (
        _render_items(
            f"🏷 <b>{html.escape(tag.label)}</b>",
            f"за {hours} ч. · всего {total}" + (" · скрыт в ленте 🚫" if hidden else ""),
            items,
            tags,
        ),
        kb.tag_news_kb(tag.id, page, pages, hidden),
    )


@router.callback_query(kb.TagCb.filter(F.action == "list"))
async def cb_tag_list(cb: CallbackQuery, callback_data: kb.TagCb) -> None:
    since = period_since()
    async with db.session() as s:
        rows = await repo.tags_since(s, since, limit=200)
        hidden = await repo.filter_ids(s, SCOPE_USER, cb.from_user.id, FILTER_TAG)
    if not rows:
        await safe_edit(cb, texts.TAGS_EMPTY, kb.tags_browse_kb([], 0, 1, hidden))
        await cb.answer()
        return
    per_page = kb.PAGE_TAGS
    pages = max(1, math.ceil(len(rows) / per_page))
    page = max(0, min(callback_data.page, pages - 1))
    chunk = rows[page * per_page : (page + 1) * per_page]
    await safe_edit(
        cb,
        f"{texts.TAGS_INTRO}\n\nЗа период встретилось тегов: {len(rows)}.",
        kb.tags_browse_kb(chunk, page, pages, hidden),
    )
    await cb.answer()


@router.callback_query(kb.TagCb.filter(F.action == "news"))
async def cb_tag_news(cb: CallbackQuery, callback_data: kb.TagCb) -> None:
    view = await _tag_page(cb.from_user.id, callback_data.id, callback_data.page)
    if view is None:
        await cb.answer("Тег удалён", show_alert=True)
        return
    await safe_edit(cb, *view)
    await cb.answer()


# --- Скрытие тегов и источников ---

async def _restore(cb: CallbackQuery, ctx: kb.FltCb) -> None:
    """Возвращает пользователя ровно туда, откуда он нажал «скрыть»."""
    if ctx.view == "my":
        await _show_my_filters(cb)
        return
    if ctx.view == "tag":
        view = await _tag_page(cb.from_user.id, ctx.topic_id, ctx.page)
        if view is None:
            await cb.answer("Тег удалён", show_alert=True)
            return
    elif ctx.view == "fresh":
        view = await _fresh_page(cb.from_user.id, ctx.page)
    else:
        view = await _topic_page(cb.from_user.id, ctx.topic_id, ctx.page, ctx.mode)
        if view is None:
            await cb.answer("Тема недоступна", show_alert=True)
            return
    await safe_edit(cb, *view)


async def _page_items(user_id: int, ctx: kb.FltCb):
    """Что стоит на странице — чтобы предложить скрыть именно это.

    Личные фильтры здесь намеренно не применяются: скрытый тег должен остаться
    в списке с пометкой 🚫, иначе вернуть его было бы нечем — новости, по
    которым он виден, уже не показываются.
    """
    page_size = params.get_int("news_page_size")
    since = period_since()
    async with db.session() as s:
        if ctx.view not in ("tag", "fresh"):
            topic = await repo.get_topic(s, ctx.topic_id)
            if topic is None or (not topic.is_global and topic.owner_id != user_id):
                return [], [], set(), set()
        if ctx.view == "tag":
            only = repo.Filters(only_tags=frozenset({ctx.topic_id}))
            items = await repo.latest_items(
                s, since, limit=page_size, offset=ctx.page * page_size, flt=only
            )
        elif ctx.view == "fresh":
            items = await repo.latest_items(
                s, since, limit=page_size, offset=ctx.page * page_size
            )
        else:
            items = await repo.items_for_topic(
                s,
                ctx.topic_id,
                since,
                limit=page_size,
                offset=ctx.page * page_size,
                by_importance=ctx.mode == "top",
            )
        tags = await repo.tags_for_items(s, [i.id for i in items])
        source_ids = {i.source_id for i in items if i.source_id}
        sources = [src for src in await repo.sources(s) if src.id in source_ids]
        hidden_tags = await repo.filter_ids(s, SCOPE_USER, user_id, FILTER_TAG)
        hidden_srcs = await repo.filter_ids(s, SCOPE_USER, user_id, FILTER_SOURCE)
    counts: dict[int, int] = {}
    seen: dict[int, object] = {}
    for row in tags.values():
        for tag in row:
            counts[tag.id] = counts.get(tag.id, 0) + 1
            seen.setdefault(tag.id, tag)
    order = sorted(counts, key=lambda tid: (-counts[tid], seen[tid].slug))
    return (
        [seen[tid] for tid in order[:HIDE_TAGS]],
        sources[:HIDE_SOURCES],
        hidden_tags,
        hidden_srcs,
    )


@router.callback_query(kb.FltCb.filter(F.action == "open"))
async def cb_hide_open(cb: CallbackQuery, callback_data: kb.FltCb) -> None:
    tags, sources, hidden_tags, hidden_srcs = await _page_items(
        cb.from_user.id, callback_data
    )
    if not tags and not sources:
        await cb.answer("На этой странице нечего скрывать", show_alert=True)
        return
    await safe_edit(
        cb,
        "🙈 <b>Скрыть из ленты</b>\n\nТеги и источники этой страницы. "
        "Скрытое пропадёт и из новостей, и из вашей сводки — вернуть можно "
        "в «🎛 Мои фильтры».",
        kb.hide_kb(tags, sources, hidden_tags, hidden_srcs, callback_data),
    )
    await cb.answer()


async def _toggle(cb: CallbackQuery, ctx: kb.FltCb, kind: str) -> bool:
    """Ставит или снимает личный фильтр. False — объекта уже нет."""
    async with db.session() as s:
        if kind == FILTER_TAG:
            row = await repo.get_tag(s, ctx.ref)
            name = row.label if row else ""
        else:
            row = await repo.get_source(s, ctx.ref)
            name = (row.title or row.url) if row else ""
        if row is None:
            await cb.answer("Уже удалено", show_alert=True)
            return False
        on = await repo.toggle_filter(s, SCOPE_USER, cb.from_user.id, kind, ctx.ref)
        await s.commit()
    await cb.answer(f"{'🙈 Скрыто' if on else '↩️ Вернули'}: {name}"[:200])
    return True


@router.callback_query(kb.FltCb.filter(F.action.in_({"tag", "src"})))
async def cb_hide_toggle(cb: CallbackQuery, callback_data: kb.FltCb) -> None:
    kind = FILTER_TAG if callback_data.action == "tag" else FILTER_SOURCE
    if await _toggle(cb, callback_data, kind):
        await _restore(cb, callback_data)


@router.callback_query(kb.FltCb.filter(F.action.in_({"htag", "hsrc"})))
async def cb_hide_toggle_stay(cb: CallbackQuery, callback_data: kb.FltCb) -> None:
    kind = FILTER_TAG if callback_data.action == "htag" else FILTER_SOURCE
    if not await _toggle(cb, callback_data, kind):
        return
    tags, sources, hidden_tags, hidden_srcs = await _page_items(
        cb.from_user.id, callback_data
    )
    if not tags and not sources:
        await _restore(cb, callback_data)
        return
    await safe_edit(
        cb,
        "🙈 <b>Скрыть из ленты</b>\n\nТеги и источники этой страницы. "
        "Скрытое пропадёт и из новостей, и из вашей сводки — вернуть можно "
        "в «🎛 Мои фильтры».",
        kb.hide_kb(tags, sources, hidden_tags, hidden_srcs, callback_data),
    )


@router.callback_query(kb.FltCb.filter(F.action == "back"))
async def cb_hide_back(cb: CallbackQuery, callback_data: kb.FltCb) -> None:
    await _restore(cb, callback_data)
    await cb.answer()


async def _show_my_filters(cb: CallbackQuery) -> None:
    async with db.session() as s:
        flt = await repo.user_filters(s, cb.from_user.id)
        tags = await repo.tags_by_ids(s, flt.tags)
        sources = [src for src in await repo.sources(s) if src.id in flt.sources]
    if not tags and not sources:
        await safe_edit(cb, texts.FILTERS_EMPTY, kb.my_filters_kb([], []))
        return
    # скрытого может накопиться сколько угодно, а клавиатура и сообщение
    # конечны: показываем начало списка, «вернуть всё» снимает остальное
    shown_tags, shown_sources = tags[:HIDE_TAGS], sources[:HIDE_SOURCES]
    lines = [texts.FILTERS_INTRO]
    if shown_tags:
        lines.append("\n🏷 Теги: " + ", ".join(html.escape(t.label) for t in shown_tags))
    if shown_sources:
        lines.append(
            "\n📡 Источники: "
            + ", ".join(html.escape(s.title or s.url) for s in shown_sources)
        )
    hidden_more = (len(tags) - len(shown_tags)) + (len(sources) - len(shown_sources))
    if hidden_more:
        lines.append(f"\n<i>…и ещё {hidden_more} — снимите «Вернуть всё»</i>")
    await safe_edit(cb, "\n".join(lines), kb.my_filters_kb(shown_tags, shown_sources))


@router.callback_query(kb.FltCb.filter(F.action == "my"))
async def cb_my_filters(cb: CallbackQuery) -> None:
    await _show_my_filters(cb)
    await cb.answer()


@router.callback_query(kb.FltCb.filter(F.action == "reset"))
async def cb_reset_filters(cb: CallbackQuery) -> None:
    async with db.session() as s:
        await repo.clear_filters(s, SCOPE_USER, cb.from_user.id)
        await s.commit()
    await _show_my_filters(cb)
    await cb.answer("Фильтры сняты")
