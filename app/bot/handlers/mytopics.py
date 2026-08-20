"""Личные темы пользователя (до N штук) и заявки админам на общий пул."""
import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ... import db, ingest, params
from ...db import repo
from ...seed import unique_slug
from .. import keyboards as kb
from .. import texts
from ..common import is_super, notify_admins, safe_edit
from ..states import UserTopicFlow

log = logging.getLogger(__name__)
router = Router(name="mytopics")

PERSONAL_EMOJI = "🔖"
MAX_KEYWORDS = 40


def parse_keywords(raw: str) -> list[str]:
    parts = [p.strip().lower() for p in raw.replace("\n", ",").split(",")]
    seen: list[str] = []
    for p in parts:
        if p and p not in seen and len(p) <= 48:
            seen.append(p)
    return seen[:MAX_KEYWORDS]


async def _view(user_id: int) -> tuple[str, object]:
    limit = params.get_int("max_user_topics")
    async with db.session() as s:
        topics = await repo.user_topics(s, user_id)
    intro = texts.MY_TOPICS_INTRO.format(used=len(topics), limit=limit)
    if topics:
        listing = "\n".join(
            f"• {t.emoji} <b>{html.escape(t.title)}</b>\n  <code>"
            f"{html.escape(', '.join(str(k) for k in (t.keywords or [])[:10]))}</code>"
            for t in topics
        )
        intro += f"\n\n{listing}"
    return intro, kb.my_topics_kb(topics, can_add=len(topics) < limit)


async def show_my_topics(message: Message, user_id: int) -> None:
    text, markup = await _view(user_id)
    await message.answer(text, reply_markup=markup)


@router.message(F.chat.type == "private", Command("mytopics"))
async def cmd_my_topics(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_my_topics(message, message.from_user.id)


@router.callback_query(kb.UtCb.filter(F.action == "list"))
async def cb_list(cb: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text, markup = await _view(cb.from_user.id)
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(kb.UtCb.filter(F.action == "add"))
async def cb_add(cb: CallbackQuery, state: FSMContext) -> None:
    limit = params.get_int("max_user_topics")
    async with db.session() as s:
        topics = await repo.user_topics(s, cb.from_user.id)
    if len(topics) >= limit:
        await cb.answer(f"Больше {limit} личных тем нельзя", show_alert=True)
        return
    await state.set_state(UserTopicFlow.title)
    await cb.message.answer(texts.TOPIC_ASK_TITLE, reply_markup=kb.cancel_kb())
    await cb.answer()


@router.message(UserTopicFlow.title, F.text)
async def got_title(message: Message, state: FSMContext) -> None:
    title = " ".join(message.text.split())[:64]
    if len(title) < 2:
        await message.answer("Слишком короткое название, попробуйте ещё раз.")
        return
    await state.update_data(title=title)
    await state.set_state(UserTopicFlow.keywords)
    await message.answer(
        texts.TOPIC_ASK_KEYWORDS
        + "\n\nОтправьте <code>-</code>, если ключевых слов нет.",
        reply_markup=kb.cancel_kb(),
    )


@router.message(UserTopicFlow.keywords, F.text)
async def got_keywords(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    title = data.get("title") or "Тема"
    raw = message.text.strip()
    keywords = [] if raw == "-" else parse_keywords(raw)
    await state.clear()

    user_id = message.from_user.id
    limit = params.get_int("max_user_topics")
    async with db.session() as s:
        await repo.get_or_create_user(s, message.from_user)
        existing = await repo.user_topics(s, user_id)
        if len(existing) >= limit:
            await s.commit()
            await message.answer(
                f"⛔ У вас уже {limit} личных тем — удалите одну, чтобы добавить новую.",
                reply_markup=kb.main_menu(is_super(user_id)),
            )
            return
        slug = await unique_slug(s, title, user_id)
        topic = await repo.create_topic(
            s,
            slug=slug,
            title=title,
            keywords=keywords or [title.lower()],
            emoji=PERSONAL_EMOJI,
            owner_id=user_id,
        )
        req = await repo.create_request(s, user_id, topic.id, title, keywords)
        await s.commit()
        topic_id, req_id = topic.id, req.id

    await message.answer(
        f"✅ Тема <b>{html.escape(title)}</b> добавлена.\n"
        "Новости из архива подтянутся в неё через минуту, дальше — автоматически.\n\n"
        "📨 Заявка на добавление темы в общий пул отправлена админам.",
        reply_markup=kb.main_menu(is_super(user_id)),
    )
    text, markup = await _view(user_id)
    await message.answer(text, reply_markup=markup)

    who = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else html.escape(message.from_user.first_name or str(user_id))
    )
    await notify_admins(
        message.bot,
        "📥 <b>Заявка на новую тему</b>\n\n"
        f"От: {who} (<code>{user_id}</code>)\n"
        f"Тема: <b>{html.escape(title)}</b>\n"
        f"Ключевые слова: <code>{html.escape(', '.join(keywords)) or '—'}</code>",
        kb.request_kb(req_id),
    )
    asyncio.create_task(_backfill(topic_id))


async def _backfill(topic_id: int) -> None:
    try:
        await ingest.backfill_topic(topic_id)
    except Exception:
        log.exception("Не удалось наполнить тему %s из архива", topic_id)


@router.callback_query(kb.UtCb.filter(F.action == "del"))
async def cb_del(cb: CallbackQuery, callback_data: kb.UtCb) -> None:
    async with db.session() as s:
        topic = await repo.get_topic(s, callback_data.id)
    if topic is None or topic.owner_id != cb.from_user.id:
        await cb.answer("Тема не найдена", show_alert=True)
        return
    await safe_edit(
        cb,
        f"Удалить тему <b>{html.escape(topic.title)}</b>?\n"
        "Новости останутся, тема пропадёт из ваших списков и сводок.",
        kb.confirm_topic_delete_kb(topic.id),
    )
    await cb.answer()


@router.callback_query(kb.UtCb.filter(F.action == "del_yes"))
async def cb_del_yes(cb: CallbackQuery, callback_data: kb.UtCb) -> None:
    async with db.session() as s:
        topic = await repo.get_topic(s, callback_data.id)
        if topic is None or topic.owner_id != cb.from_user.id:
            await cb.answer("Тема не найдена", show_alert=True)
            return
        await repo.delete_topic(s, topic.id)
        await s.commit()
    text, markup = await _view(cb.from_user.id)
    await safe_edit(cb, text, markup)
    await cb.answer("Тема удалена")
