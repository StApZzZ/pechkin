"""Просмотр новостей в личке: темы, страницы, ссылки на источники."""
import html
import math

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ... import db, params
from ...db import repo
from ...db.models import Topic
from ...digest import period_since
from .. import keyboards as kb
from .. import texts
from ..common import news_line, safe_edit

router = Router(name="news")


async def _topics_view(user_id: int) -> tuple[str, object]:
    since = period_since()
    async with db.session() as s:
        topics = await repo.visible_topics(s, user_id)
        counts = {t.id: await repo.count_for_topic(s, t.id, since) for t in topics}
        total = await repo.count_since(s, since)
    if not total:
        return (
            texts.NEWS_EMPTY.format(minutes=params.get_int("ingest_interval_minutes")),
            kb.news_topics_kb(topics, counts),
        )
    text = (
        f"📰 <b>Новости</b>\n"
        f"За последние {params.get_int('digest_period_hours')} ч. собрано "
        f"{total} новостей.\n\nВыберите тему 👇"
    )
    return text, kb.news_topics_kb(topics, counts)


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


def _render_items(title: str, subtitle: str, items, total: int) -> str:
    if not items:
        return f"{title}\n<i>{subtitle}</i>\n\nЗдесь пока пусто."
    body = "\n\n".join(news_line(i, item) for i, item in enumerate(items, 1))
    return f"{title}\n<i>{subtitle}</i>\n\n{body}"


@router.callback_query(kb.NewsCb.filter(F.action == "topic"))
async def cb_topic(cb: CallbackQuery, callback_data: kb.NewsCb) -> None:
    page_size = params.get_int("news_page_size")
    hours = params.get_int("digest_period_hours")
    since = period_since(hours)
    by_importance = callback_data.mode == "top"
    async with db.session() as s:
        topic: Topic | None = await repo.get_topic(s, callback_data.topic_id)
        if topic is None:
            await cb.answer("Тема удалена", show_alert=True)
            return
        if not topic.is_global and topic.owner_id != cb.from_user.id:
            await cb.answer("Это чужая тема", show_alert=True)
            return
        total = await repo.count_for_topic(s, topic.id, since)
        items = await repo.items_for_topic(
            s,
            topic.id,
            since,
            limit=page_size,
            offset=callback_data.page * page_size,
            by_importance=by_importance,
        )
    pages = max(1, math.ceil(total / page_size))
    title = f"{topic.emoji} <b>{html.escape(topic.title)}</b>".strip()
    subtitle = (
        f"за {hours} ч. · всего {total} · "
        + ("сначала важные 🔥" if by_importance else "сначала свежие 🕓")
    )
    await safe_edit(
        cb,
        _render_items(title, subtitle, items, total),
        kb.news_page_kb(topic.id, callback_data.page, pages, callback_data.mode),
    )
    await cb.answer()


@router.callback_query(kb.NewsCb.filter(F.action == "fresh"))
async def cb_fresh(cb: CallbackQuery, callback_data: kb.NewsCb) -> None:
    page_size = params.get_int("news_page_size")
    hours = params.get_int("digest_period_hours")
    since = period_since(hours)
    async with db.session() as s:
        total = await repo.count_since(s, since)
        items = await repo.latest_items(
            s, since, limit=page_size, offset=callback_data.page * page_size
        )
    pages = max(1, math.ceil(total / page_size))
    await safe_edit(
        cb,
        _render_items(
            "🕓 <b>Свежее по всем темам</b>", f"за {hours} ч. · всего {total}", items, total
        ),
        kb.news_page_kb(0, callback_data.page, pages, "new", action="fresh"),
    )
    await cb.answer()
