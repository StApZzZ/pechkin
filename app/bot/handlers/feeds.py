"""Площадки публикации: личная сводка, каналы и чаты, их расписание и темы."""
import html
import logging
import math
from datetime import datetime, timezone

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from ... import db, digest, params
from ...db import repo
from ...db.models import (
    FILTER_SOURCE,
    FILTER_TAG,
    MODE_EXCLUDE,
    MODE_INCLUDE,
    SCOPE_FEED,
    SCOPE_USER,
    Feed,
)
from ...timeutil import DAY_PRESETS, add_time, compute_next_run, parse_hhmm, remove_time
from .. import keyboards as kb
from .. import texts
from ...config import settings
from ..common import (
    can_manage_feed,
    erase,
    feed_card_text,
    feed_owner_name,
    is_chat_admin,
    is_super,
    parse_topic_ref,
    reply_in_dm,
    safe_edit,
)
from ..states import FeedFlow

log = logging.getLogger(__name__)
router = Router(name="feeds")

GROUP_TYPES = ("group", "supergroup", "channel")


async def _reschedule(feed: Feed) -> None:
    feed.next_run_at = (
        compute_next_run(feed.times, feed.days, after=datetime.now(timezone.utc))
        if feed.enabled
        else None
    )


async def ensure_dm_feed(user_id: int) -> int:
    """Личная сводка пользователя: создаёт при первом обращении."""
    async with db.session() as s:
        feed = await repo.feed_for_chat(s, user_id)
        if feed is None:
            topic_ids = [t.id for t in await repo.global_topics(s)]
            feed = await repo.create_feed(
                s,
                chat_id=user_id,
                owner_id=user_id,
                kind="dm",
                chat_title="Личная сводка",
                topic_ids=topic_ids,
            )
            await _reschedule(feed)
        await s.commit()
        return feed.id


async def _feed_view(feed_id: int) -> tuple[str, object] | None:
    async with db.session() as s:
        feed = await repo.get_feed(s, feed_id)
        if feed is None:
            return None
        topics = await repo.feed_topics(s, feed.id)
    return feed_card_text(feed, topics), kb.feed_card_kb(feed)


async def show_my_digest(message: Message, user_id: int) -> None:
    feed_id = await ensure_dm_feed(user_id)
    view = await _feed_view(feed_id)
    if view is None:
        return
    text, markup = view
    await message.answer(f"{texts.DIGEST_INTRO}\n\n{text}", reply_markup=markup)


async def _manageable_feeds(user_id: int) -> list[Feed]:
    """Площадки, которыми человек распоряжается: свои — или все, если он
    супер-админ."""
    async with db.session() as s:
        if is_super(user_id):
            feeds = await repo.all_feeds(s, kind="chat")
        else:
            feeds = [f for f in await repo.user_feeds(s, user_id) if f.kind == "chat"]
    return feeds


async def show_places(message: Message, user_id: int) -> None:
    feeds = await _manageable_feeds(user_id)
    text = texts.PLACES_INTRO
    if not feeds:
        text += "\n\nПока ни одной площадки не добавлено."
    await message.answer(text, reply_markup=kb.feeds_list_kb(feeds))


@router.message(F.chat.type == "private", Command("digest"))
async def cmd_digest(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_my_digest(message, message.from_user.id)


@router.message(Command("setup"))
async def cmd_setup(message: Message, state: FSMContext) -> None:
    await state.clear()
    if message.chat.type == "private":
        await show_places(message, message.from_user.id)
        return
    if not await is_chat_admin(message.bot, message.chat.id, message.from_user.id):
        # в чат не отвечаем совсем: команда от неадмина не должна оставлять
        # следов ни своих, ни бота — объяснение уходит в личку
        await erase(message)
        await reply_in_dm(message, texts.SETUP_NOT_ADMIN)
        return
    # команда отправлена внутри топика форума — привязываемся к нему
    thread_id = message.message_thread_id if message.is_topic_message else None
    async with db.session() as s:
        existing = await repo.feed_for_chat(s, message.chat.id)
    if existing is not None and not can_manage_feed(message.from_user.id, existing):
        # чат уже подключён кем-то другим: переписывать чужие настройки
        # администратор чата не может — ботом здесь распоряжается тот, кто его привёл
        owner = await feed_owner_name(message.bot, existing)
        note = (
            f"ℹ️ Бота в «{html.escape(message.chat.title or str(message.chat.id))}» "
            f"подключил {owner} — настройки выпуска у него.\n"
            "Если нужно перенастроить, попросите его или обратитесь к супер-админу бота."
        )
        await reply_in_dm(message, note)
        return
    async with db.session() as s:
        feed = await repo.feed_for_chat(s, message.chat.id)
        if feed is None:
            topic_ids = [t.id for t in await repo.global_topics(s)]
            feed = await repo.create_feed(
                s,
                chat_id=message.chat.id,
                owner_id=message.from_user.id,
                kind="chat",
                chat_title=message.chat.title or str(message.chat.id),
                topic_ids=topic_ids,
                thread_id=thread_id,
            )
            await _reschedule(feed)
        else:
            if message.chat.title and feed.chat_title != message.chat.title:
                feed.chat_title = message.chat.title
            if thread_id is not None:
                feed.thread_id = thread_id
        await s.commit()
        feed_id = feed.id
    note = (
        f"🧵 Выпуск будет уходить в топик <code>{thread_id}</code> "
        f"чата «{html.escape(message.chat.title or str(message.chat.id))}».\n\n"
        if thread_id is not None
        else f"📣 Площадка «{html.escape(message.chat.title or str(message.chat.id))}» "
        "настраивается здесь.\n\n"
    )
    view = await _feed_view(feed_id)
    if view is None:
        return
    text, markup = view
    # карточка уходит в личку: в чате бот публикует только новости
    if not await reply_in_dm(message, note + text, markup):
        await message.answer(
            "Настройки я показываю только в личке. Напишите мне "
            f"@{settings.bot_username} и повторите /setup здесь."
        )


# --- Добавление площадки из лички ---

@router.callback_query(kb.FeedCb.filter(F.action == "new"))
async def cb_new_place(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(FeedFlow.add_place)
    await cb.message.answer(texts.PLACE_ADD, reply_markup=kb.place_picker())
    await cb.answer()


@router.message(F.chat_shared)
async def got_chat_shared(message: Message, state: FSMContext) -> None:
    shared = message.chat_shared
    title = shared.title or (f"@{shared.username}" if shared.username else str(shared.chat_id))
    await _create_place(message, shared.chat_id, title)
    await state.clear()


@router.message(FeedFlow.add_place, F.text)
async def got_chat_id(message: Message, state: FSMContext) -> None:
    raw = message.text.strip().replace(" ", "")
    if not raw.lstrip("-").isdigit():
        await message.answer(
            "Нужен числовой ID чата (например <code>-1001234567890</code>) "
            "или выбор чата кнопкой."
        )
        return
    chat_id = int(raw)
    user_id = message.from_user.id
    if not await is_chat_admin(message.bot, chat_id, user_id):
        await message.answer(
            "⛔ Не удалось подтвердить, что вы администратор этого чата. "
            "Добавьте бота в чат админом и выберите чат кнопкой ниже."
        )
        return
    title = str(chat_id)
    try:
        chat = await message.bot.get_chat(chat_id)
        title = chat.title or chat.full_name or title
    except Exception:
        log.info("Не удалось получить данные чата %s", chat_id)
    await _create_place(message, chat_id, title)
    await state.clear()


async def _create_place(message: Message, chat_id: int, title: str) -> None:
    async with db.session() as s:
        feed = await repo.feed_for_chat(s, chat_id)
        created = feed is None
        if feed is None:
            topic_ids = [t.id for t in await repo.global_topics(s)]
            feed = await repo.create_feed(
                s,
                chat_id=chat_id,
                owner_id=message.from_user.id,
                kind="chat",
                chat_title=title[:256],
                topic_ids=topic_ids,
            )
            await _reschedule(feed)
        else:
            feed.chat_title = title[:256]
        await s.commit()
        feed_id = feed.id
    await message.answer(
        ("✅ Площадка добавлена." if created else "ℹ️ Эта площадка уже настроена."),
        reply_markup=kb.main_menu(is_super(message.from_user.id)),
    )
    view = await _feed_view(feed_id)
    if view:
        text, markup = view
        await message.answer(text, reply_markup=markup)


@router.message(F.migrate_to_chat_id)
async def chat_upgraded(message: Message) -> None:
    """Обычную группу превратили в супергруппу — у чата новый id."""
    async with db.session() as s:
        feed = await repo.feed_for_chat(s, message.chat.id)
        if feed is None:
            return
        kept = await repo.move_feed_to_chat(s, feed.id, message.migrate_to_chat_id)
        await s.commit()
    log.info(
        "Площадка %s переехала: %s → %s (осталась %s)",
        feed.id, message.chat.id, message.migrate_to_chat_id, kept,
    )


@router.my_chat_member()
async def bot_membership(event: ChatMemberUpdated, bot: Bot) -> None:
    """Бота добавили в канал/чат или убрали оттуда."""
    if event.chat.type not in GROUP_TYPES:
        return
    status = event.new_chat_member.status
    actor = event.from_user.id if event.from_user else 0
    if status in ("administrator", "member"):
        async with db.session() as s:
            feed = await repo.feed_for_chat(s, event.chat.id)
            created = feed is None
            if feed is None:
                topic_ids = [t.id for t in await repo.global_topics(s)]
                feed = await repo.create_feed(
                    s,
                    chat_id=event.chat.id,
                    owner_id=actor,
                    kind="chat",
                    chat_title=(event.chat.title or str(event.chat.id))[:256],
                    topic_ids=topic_ids,
                )
                await _reschedule(feed)
            await s.commit()
            feed_id = feed.id
        if created and actor:
            view = await _feed_view(feed_id)
            if view:
                text, markup = view
                try:
                    await bot.send_message(
                        actor,
                        "📣 Бот добавлен в "
                        f"«{html.escape(event.chat.title or str(event.chat.id))}». "
                        "Настройте выпуск:\n\n" + text,
                        reply_markup=markup,
                    )
                except Exception:
                    log.info("Не удалось написать в личку пользователю %s", actor)
        return
    if status in ("left", "kicked"):
        async with db.session() as s:
            feed = await repo.feed_for_chat(s, event.chat.id)
            if feed is not None:
                feed.enabled = False
                feed.next_run_at = None
            await s.commit()


# --- Карточка площадки и её настройка ---

async def _load(cb: CallbackQuery, feed_id: int) -> Feed | None:
    async with db.session() as s:
        feed = await repo.get_feed(s, feed_id)
    if feed is None:
        await cb.answer("Площадка удалена", show_alert=True)
        return None
    if not can_manage_feed(cb.from_user.id, feed):
        owner = await feed_owner_name(cb.bot, feed)
        await cb.answer(
            f"⛔ Этой площадкой распоряжается тот, кто добавил сюда бота ({owner})",
            show_alert=True,
        )
        return None
    return feed


async def _refresh(cb: CallbackQuery, feed_id: int) -> None:
    view = await _feed_view(feed_id)
    if view is None:
        await cb.answer("Площадка удалена", show_alert=True)
        return
    text, markup = view
    await safe_edit(cb, text, markup)


@router.callback_query(kb.FeedCb.filter(F.action == "list"))
async def cb_list(cb: CallbackQuery) -> None:
    feeds = await _manageable_feeds(cb.from_user.id)
    await safe_edit(cb, texts.PLACES_INTRO, kb.feeds_list_kb(feeds))
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "open"))
async def cb_open(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    if await _load(cb, callback_data.id) is None:
        return
    await _refresh(cb, callback_data.id)
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "topics"))
async def cb_topics(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        available = await repo.global_topics(s)
        if feed.kind == "dm":
            available += await repo.user_topics(s, feed.owner_id)
        selected = set(await repo.feed_topic_ids(s, feed.id))
    await safe_edit(
        cb,
        "🗂 <b>Темы выпуска</b>\n\nОтметьте темы, которые попадут в сводку.",
        kb.feed_topics_kb(feed.id, available, selected),
    )
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "ttog"))
async def cb_topic_toggle(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    try:
        topic_id = int(callback_data.val)
    except ValueError:
        await cb.answer()
        return
    async with db.session() as s:
        await repo.toggle_feed_topic(s, feed.id, topic_id)
        available = await repo.global_topics(s)
        if feed.kind == "dm":
            available += await repo.user_topics(s, feed.owner_id)
        selected = set(await repo.feed_topic_ids(s, feed.id))
        await s.commit()
    await safe_edit(
        cb,
        "🗂 <b>Темы выпуска</b>\n\nОтметьте темы, которые попадут в сводку.",
        kb.feed_topics_kb(feed.id, available, selected),
    )
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "times"))
async def cb_times(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, _times_text(feed), kb.feed_times_kb(feed))
    await cb.answer()


def _times_text(feed: Feed) -> str:
    from ...config import settings

    return (
        "🕓 <b>Время выпуска</b>\n\n"
        f"Часовой пояс: {settings.tz_name}\n"
        "Можно задать несколько выпусков в день: добавьте нужные значения, "
        "лишние снимите кнопкой 🗑."
    )


@router.callback_query(kb.FeedCb.filter(F.action.in_({"tadd", "tdel"})))
async def cb_time_change(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    hhmm = parse_hhmm(callback_data.val)
    if hhmm is None:
        await cb.answer()
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            await cb.answer("Площадка удалена", show_alert=True)
            return
        if callback_data.action == "tadd":
            row.times = add_time(row.times, hhmm)
        else:
            updated = remove_time(row.times, hhmm)
            if not updated:
                await cb.answer("Оставьте хотя бы одно время", show_alert=True)
                return
            row.times = updated
        await _reschedule(row)
        await s.commit()
        feed = row
    await safe_edit(cb, _times_text(feed), kb.feed_times_kb(feed))
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "tcustom"))
async def cb_time_custom(cb: CallbackQuery, callback_data: kb.FeedCb, state: FSMContext) -> None:
    if await _load(cb, callback_data.id) is None:
        return
    await state.set_state(FeedFlow.custom_time)
    await state.update_data(feed_id=callback_data.id)
    await cb.message.answer(
        "✍️ Пришлите время в формате ЧЧ:ММ — например <code>07:30</code>.",
        reply_markup=kb.cancel_kb(),
    )
    await cb.answer()


@router.message(FeedFlow.custom_time, F.text)
async def got_custom_time(message: Message, state: FSMContext) -> None:
    hhmm = parse_hhmm(message.text)
    if hhmm is None:
        await message.answer("Не похоже на время. Пример: <code>07:30</code>")
        return
    data = await state.get_data()
    feed_id = int(data.get("feed_id") or 0)
    await state.clear()
    async with db.session() as s:
        feed = await repo.get_feed(s, feed_id)
        if feed is None:
            await message.answer("Площадка удалена.")
            return
        if not can_manage_feed(message.from_user.id, feed):
            await message.answer("⛔ Нет прав на эту площадку.")
            return
        feed.times = add_time(feed.times, hhmm)
        await _reschedule(feed)
        await s.commit()
    await message.answer(
        f"✅ Время {hhmm} добавлено.",
        reply_markup=kb.main_menu(is_super(message.from_user.id)),
    )
    view = await _feed_view(feed_id)
    if view:
        text, markup = view
        await message.answer(text, reply_markup=markup)


@router.callback_query(kb.FeedCb.filter(F.action == "days"))
async def cb_days(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, "📅 <b>Дни выпуска</b>", kb.feed_days_kb(feed))
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action.in_({"dtog", "dpreset"})))
async def cb_days_change(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            await cb.answer("Площадка удалена", show_alert=True)
            return
        if callback_data.action == "dpreset":
            row.days = DAY_PRESETS.get(callback_data.val, row.days)
        else:
            days = {int(x) for x in row.days.split(",") if x != ""}
            day = int(callback_data.val)
            days.symmetric_difference_update({day})
            if not days:
                await cb.answer("Оставьте хотя бы один день", show_alert=True)
                return
            row.days = ",".join(str(d) for d in sorted(days))
        await _reschedule(row)
        await s.commit()
        feed = row
    await safe_edit(cb, "📅 <b>Дни выпуска</b>", kb.feed_days_kb(feed))
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "period"))
async def cb_period(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(
        cb,
        "⏱ <b>Период сбора</b>\n\nЗа сколько часов брать новости в выпуск.",
        kb.feed_period_kb(feed),
    )
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "setperiod"))
async def cb_set_period(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            return
        value = int(callback_data.val or 0)
        row.period_hours = value or None
        await s.commit()
        feed = row
    await safe_edit(
        cb,
        "⏱ <b>Период сбора</b>\n\nЗа сколько часов брать новости в выпуск.",
        kb.feed_period_kb(feed),
    )
    await cb.answer("Сохранено")


@router.callback_query(kb.FeedCb.filter(F.action == "items"))
async def cb_items(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(
        cb,
        "🔢 <b>Новостей в теме</b>\n\nСколько новостей показывать в каждой теме.",
        kb.feed_items_kb(feed),
    )
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "setitems"))
async def cb_set_items(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            return
        value = int(callback_data.val or 0)
        row.items_per_topic = value or None
        await s.commit()
        feed = row
    await safe_edit(
        cb,
        "🔢 <b>Новостей в теме</b>\n\nСколько новостей показывать в каждой теме.",
        kb.feed_items_kb(feed),
    )
    await cb.answer("Сохранено")


LANGUAGE_INTRO = (
    "🌐 <b>Язык саммари</b>\n\n"
    "На этом языке ИИ пишет суть новостей в выпуске. Заголовки остаются "
    "как у источника — по ссылке открывается оригинал.\n\n"
    "Общий язык бота: <b>{common}</b>."
)


def _language_text() -> str:
    return LANGUAGE_INTRO.format(common=html.escape(params.get_str("summary_language")))


@router.callback_query(kb.FeedCb.filter(F.action == "lang"))
async def cb_language(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, _language_text(), kb.feed_language_kb(feed))
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "setlang"))
async def cb_set_language(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            return
        # «-» — вернуться к общему языку бота
        row.language = None if callback_data.val == "-" else callback_data.val[:32]
        await s.commit()
        feed = row
    await safe_edit(cb, _language_text(), kb.feed_language_kb(feed))
    await cb.answer("Сохранено")


@router.callback_query(kb.FeedCb.filter(F.action == "langcustom"))
async def cb_language_custom(
    cb: CallbackQuery, callback_data: kb.FeedCb, state: FSMContext
) -> None:
    if await _load(cb, callback_data.id) is None:
        return
    await state.set_state(FeedFlow.custom_language)
    await state.update_data(feed_id=callback_data.id)
    await cb.message.answer(
        "✍️ Пришлите название языка одним словом — например "
        "<code>казахский</code> или <code>португальский</code>.",
        reply_markup=kb.cancel_kb(),
    )
    await cb.answer()


@router.message(FeedFlow.custom_language, F.text)
async def got_custom_language(message: Message, state: FSMContext) -> None:
    language = " ".join(message.text.split())[:32]
    if len(language) < 2:
        await message.answer("Слишком короткое название языка, попробуйте ещё раз.")
        return
    data = await state.get_data()
    feed_id = int(data.get("feed_id") or 0)
    await state.clear()
    async with db.session() as s:
        feed = await repo.get_feed(s, feed_id)
        if feed is None:
            await message.answer("Площадка удалена.")
            return
        if not can_manage_feed(message.from_user.id, feed):
            await message.answer("⛔ Нет прав на эту площадку.")
            return
        feed.language = language
        await s.commit()
    await message.answer(
        f"✅ Язык саммари: <b>{html.escape(language)}</b>.",
        reply_markup=kb.main_menu(is_super(message.from_user.id)),
    )
    view = await _feed_view(feed_id)
    if view:
        text, markup = view
        await message.answer(text, reply_markup=markup)


THREAD_INTRO = (
    "🧵 <b>Топик форума</b>\n\n"
    "Если чат — форум (супергруппа с темами), выпуск можно слать в конкретный "
    "топик, а не в общий поток.\n\n"
    "Сейчас: {current}\n\n"
    "Самый простой способ: отправьте <code>/setup</code> прямо в нужном топике — "
    "бот привяжется к нему сам. Либо пришлите сюда ссылку на топик "
    "(<code>https://t.me/c/3947918213/2</code>) или его номер."
)


def _thread_text(feed: Feed) -> str:
    current = (
        f"топик <code>{feed.thread_id}</code>" if feed.thread_id else "общий поток чата"
    )
    return THREAD_INTRO.format(current=current)


@router.callback_query(kb.FeedCb.filter(F.action == "thread"))
async def cb_thread(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, _thread_text(feed), kb.feed_thread_kb(feed))
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "threadclear"))
async def cb_thread_clear(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            return
        row.thread_id = None
        await s.commit()
        feed = row
    await safe_edit(cb, _thread_text(feed), kb.feed_thread_kb(feed))
    await cb.answer("Пишем в общий поток")


@router.callback_query(kb.FeedCb.filter(F.action == "threadset"))
async def cb_thread_set(
    cb: CallbackQuery, callback_data: kb.FeedCb, state: FSMContext
) -> None:
    if await _load(cb, callback_data.id) is None:
        return
    await state.set_state(FeedFlow.custom_thread)
    await state.update_data(feed_id=callback_data.id)
    await cb.message.answer(
        "🧵 Пришлите ссылку на топик или его номер.\n"
        "Ссылку берите из любого сообщения в топике: «Копировать ссылку».",
        reply_markup=kb.cancel_kb(),
    )
    await cb.answer()


@router.message(FeedFlow.custom_thread, F.text)
async def got_thread(message: Message, state: FSMContext) -> None:
    chat_id, thread_id = parse_topic_ref(message.text)
    if thread_id is None:
        await message.answer(
            "Не разобрал. Пришлите ссылку вида "
            "<code>https://t.me/c/3947918213/2</code> или просто номер топика."
        )
        return
    data = await state.get_data()
    feed_id = int(data.get("feed_id") or 0)
    async with db.session() as s:
        feed = await repo.get_feed(s, feed_id)
        if feed is None:
            await state.clear()
            await message.answer("Площадка удалена.")
            return
        if not can_manage_feed(message.from_user.id, feed):
            await state.clear()
            await message.answer("⛔ Нет прав на эту площадку.")
            return
        if chat_id is not None and chat_id != feed.chat_id:
            # ссылка из другого чата: молча переносить публикации туда нельзя
            await message.answer(
                f"⚠️ Эта ссылка ведёт в другой чат (<code>{chat_id}</code>), "
                f"а площадка настроена на <code>{feed.chat_id}</code>.\n"
                "Добавьте тот чат отдельной площадкой либо пришлите ссылку "
                "из этого."
            )
            return
        feed.thread_id = thread_id
        await s.commit()
    await state.clear()
    await message.answer(
        f"✅ Выпуск будет уходить в топик <code>{thread_id}</code>.",
        reply_markup=kb.main_menu(is_super(message.from_user.id)),
    )
    view = await _feed_view(feed_id)
    if view:
        text, markup = view
        await message.answer(text, reply_markup=markup)


# --- Фильтры площадки: свой набор тегов и источников ---

def _filter_scope(feed: Feed) -> tuple[str, int]:
    """Чьи фильтры правит эта карточка.

    Личная сводка живёт фильтрами своего владельца — теми же, которыми он
    чистит ленту в личке: два независимых набора «что мне не интересно»
    человеку не нужны, он про них забудет.
    """
    if feed.kind == "dm":
        return SCOPE_USER, feed.owner_id
    return SCOPE_FEED, feed.id


async def _filters_view(feed: Feed) -> tuple[str, object]:
    scope, scope_id = _filter_scope(feed)
    async with db.session() as s:
        include = await repo.filter_ids(s, scope, scope_id, FILTER_TAG, MODE_INCLUDE)
        exclude = await repo.filter_ids(s, scope, scope_id, FILTER_TAG, MODE_EXCLUDE)
        muted = await repo.filter_ids(s, scope, scope_id, FILTER_SOURCE)
    intro = texts.FEED_FILTERS_DM if feed.kind == "dm" else texts.FEED_FILTERS_INTRO
    return intro, kb.feed_filters_kb(feed, len(include) + len(exclude), len(muted))


@router.callback_query(kb.FeedFltCb.filter(F.action == "menu"))
async def cb_filters(cb: CallbackQuery, callback_data: kb.FeedFltCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, *await _filters_view(feed))
    await cb.answer()


async def _tags_view(feed: Feed, page: int) -> tuple[str, object]:
    scope, scope_id = _filter_scope(feed)
    since = digest.period_since(digest.feed_period(feed))
    async with db.session() as s:
        rows = await repo.tags_since(s, since, limit=200)
        include = await repo.filter_ids(s, scope, scope_id, FILTER_TAG, MODE_INCLUDE)
        exclude = await repo.filter_ids(s, scope, scope_id, FILTER_TAG, MODE_EXCLUDE)
        # отмеченный тег остаётся в списке, даже если за период он не
        # встретился: иначе снять галочку было бы нечем
        extra = await repo.tags_by_ids(s, (include | exclude) - {t.id for t in rows})
    rows = rows + extra
    per_page = kb.PAGE_TAGS
    pages = max(1, math.ceil(len(rows) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per_page : (page + 1) * per_page]
    text = (
        "🏷 <b>Теги выпуска</b>\n\n"
        "☐ — тег ни на что не влияет\n"
        "✅ — в выпуск пойдут <b>только</b> новости с отмеченными тегами\n"
        "🚫 — такие новости в выпуск не попадут"
    )
    if feed.kind == "dm":
        text += "\n\nЭто ваши личные фильтры: они действуют и в списке новостей."
    if not rows:
        text += "\n\n<i>Тегов пока нет: они появляются, когда бот разбирает новости.</i>"
    return text, kb.feed_tags_kb(feed.id, chunk, include, exclude, page, pages)


@router.callback_query(kb.FeedFltCb.filter(F.action == "tags"))
async def cb_filter_tags(cb: CallbackQuery, callback_data: kb.FeedFltCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, *await _tags_view(feed, callback_data.page))
    await cb.answer()


@router.callback_query(kb.FeedFltCb.filter(F.action == "tag"))
async def cb_filter_tag(cb: CallbackQuery, callback_data: kb.FeedFltCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    scope, scope_id = _filter_scope(feed)
    async with db.session() as s:
        include = await repo.filter_ids(s, scope, scope_id, FILTER_TAG, MODE_INCLUDE)
        exclude = await repo.filter_ids(s, scope, scope_id, FILTER_TAG, MODE_EXCLUDE)
        # по кругу: ☐ → ✅ только он → 🚫 скрыть → ☐
        if callback_data.ref in include:
            await repo.toggle_filter(
                s, scope, scope_id, FILTER_TAG, callback_data.ref, MODE_EXCLUDE
            )
            note = "🚫 Скрыт"
        elif callback_data.ref in exclude:
            await repo.toggle_filter(
                s, scope, scope_id, FILTER_TAG, callback_data.ref, MODE_EXCLUDE
            )
            note = "☐ Не влияет"
        else:
            await repo.toggle_filter(
                s, scope, scope_id, FILTER_TAG, callback_data.ref, MODE_INCLUDE
            )
            note = "✅ Только он"
        await s.commit()
    await safe_edit(cb, *await _tags_view(feed, callback_data.page))
    await cb.answer(note)


async def _sources_view(feed: Feed, page: int) -> tuple[str, object]:
    scope, scope_id = _filter_scope(feed)
    async with db.session() as s:
        rows = await repo.sources(s, enabled_only=True)
        muted = await repo.filter_ids(s, scope, scope_id, FILTER_SOURCE)
    per_page = kb.PAGE_SOURCES
    pages = max(1, math.ceil(len(rows) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per_page : (page + 1) * per_page]
    text = (
        "📡 <b>Источники выпуска</b>\n\n"
        "🚫 — новости этой ленты в выпуск не попадут."
    )
    if feed.kind == "dm":
        text += "\nЭто те же настройки, что в разделе «📡 Источники»."
    return text, kb.feed_sources_kb(feed.id, chunk, muted, page, pages)


@router.callback_query(kb.FeedFltCb.filter(F.action == "srcs"))
async def cb_filter_sources(cb: CallbackQuery, callback_data: kb.FeedFltCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await safe_edit(cb, *await _sources_view(feed, callback_data.page))
    await cb.answer()


@router.callback_query(kb.FeedFltCb.filter(F.action == "src"))
async def cb_filter_source(cb: CallbackQuery, callback_data: kb.FeedFltCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    scope, scope_id = _filter_scope(feed)
    async with db.session() as s:
        on = await repo.toggle_filter(
            s, scope, scope_id, FILTER_SOURCE, callback_data.ref
        )
        await s.commit()
    await safe_edit(cb, *await _sources_view(feed, callback_data.page))
    await cb.answer("🚫 Выключен" if on else "✅ Включён")


@router.callback_query(kb.FeedFltCb.filter(F.action == "reset"))
async def cb_filter_reset(cb: CallbackQuery, callback_data: kb.FeedFltCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    scope, scope_id = _filter_scope(feed)
    async with db.session() as s:
        await repo.clear_filters(s, scope, scope_id)
        await s.commit()
    await safe_edit(cb, *await _filters_view(feed))
    await cb.answer("Фильтры сняты")


@router.callback_query(kb.FeedCb.filter(F.action == "toggle"))
async def cb_toggle(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        row = await repo.get_feed(s, feed.id)
        if row is None:
            return
        row.enabled = not row.enabled
        await _reschedule(row)
        await s.commit()
        enabled = row.enabled
    await _refresh(cb, callback_data.id)
    await cb.answer("Включено" if enabled else "Выключено")


@router.callback_query(kb.FeedCb.filter(F.action == "run"))
async def cb_run(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    await cb.answer("Собираю выпуск…")
    try:
        count = await digest.publish(cb.bot, feed.id)
    except Exception as e:
        log.exception("Ручная публикация площадки %s не удалась", feed.id)
        await cb.message.answer(f"⚠️ Не удалось опубликовать: {html.escape(str(e)[:200])}")
        return
    if not count:
        async with db.session() as s:
            topics = await repo.feed_topics(s, feed.id)
        reason = (
            "не выбрана ни одна тема"
            if not topics
            else f"за последние {digest.feed_period(feed)} ч. новых новостей нет"
        )
        await cb.message.answer(f"📭 Публиковать нечего: {reason}.")


@router.callback_query(kb.FeedCb.filter(F.action == "del"))
async def cb_delete(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    title = feed.chat_title or str(feed.chat_id)
    await safe_edit(
        cb,
        f"Удалить площадку <b>{html.escape(title)}</b>?\nРасписание и темы будут потеряны.",
        kb.feed_delete_kb(feed.id),
    )
    await cb.answer()


@router.callback_query(kb.FeedCb.filter(F.action == "del_yes"))
async def cb_delete_yes(cb: CallbackQuery, callback_data: kb.FeedCb) -> None:
    feed = await _load(cb, callback_data.id)
    if feed is None:
        return
    async with db.session() as s:
        await repo.delete_feed(s, feed.id)
        await s.commit()
    feeds = await _manageable_feeds(cb.from_user.id)
    await safe_edit(cb, texts.PLACES_INTRO, kb.feeds_list_kb(feeds))
    await cb.answer("Площадка удалена")
