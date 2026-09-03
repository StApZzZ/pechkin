"""Админка: темы общего пула, источники, заявки, параметры, админы."""
import asyncio
import html
import logging
import math
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ... import ai, db, ingest, params, summaries, tags as tagging
from ...db import repo
from ...db.models import GLOBAL
from ...digest import period_since
from ...seed import unique_slug
from .. import keyboards as kb
from .. import texts
from ..common import is_super, replace_note, safe_edit, super_admin_ids
from ..states import AdminFlow
from .mytopics import PERSONAL_EMOJI, parse_keywords

log = logging.getLogger(__name__)
router = Router(name="admin")

EMOJI_HINT = "🗂"


def split_emoji(title: str) -> tuple[str, str]:
    """«🐧 Линукс» → ('🐧', 'Линукс'). Если эмодзи нет — подставляем стандартный."""
    parts = title.split(maxsplit=1)
    if len(parts) == 2 and not parts[0][0].isalnum() and len(parts[0]) <= 4:
        return parts[0], parts[1].strip()
    return EMOJI_HINT, title.strip()


async def _guard(event, user_id: int) -> bool:
    """Админка — только супер-админам из .env: это настройки самого бота."""
    if is_super(user_id):
        return True
    if isinstance(event, CallbackQuery):
        await event.answer(texts.NOT_ADMIN, show_alert=True)
    else:
        await event.answer(texts.NOT_ADMIN)
    return False


async def _menu_view() -> tuple[str, object]:
    async with db.session() as s:
        data = await repo.stats(s, period_since())
    text = texts.admin_intro(
        f"📰 Новостей за период: <b>{data['news_period']}</b> "
        f"(всего в базе {data['news_total']}, не разобрано {data['unclassified']}, "
        f"не вычитано {data['unread']})\n"
        f"🗂 Темы: {data['topics_global']} общих, {data['topics_personal']} личных\n"
        f"🏷 Теги: {data['tags']}\n"
        f"📡 Источники: {data['sources_on']} включены, {data['sources_bad']} с ошибкой\n"
        f"📣 Площадки: {data['feeds_on']} из {data['feeds']} активны\n"
        f"👥 Пользователей: {data['users']}\n"
        f"📥 Заявок: {data['pending_topics']} на темы, "
        f"{data['pending_sources']} на источники"
    )
    return text, data


async def show_admin(message: Message, user_id: int) -> None:
    if not await _guard(message, user_id):
        return
    text, data = await _menu_view()
    await message.answer(text, reply_markup=kb.admin_menu_kb(data["pending"], is_super(user_id)))


@router.message(F.chat.type == "private", Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_admin(message, message.from_user.id)


@router.callback_query(kb.AdmCb.filter(F.action == "menu"))
async def cb_menu(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.clear()
    text, data = await _menu_view()
    await safe_edit(cb, text, kb.admin_menu_kb(data["pending"], is_super(cb.from_user.id)))
    await cb.answer()


# --- Темы общего пула ---

TOPICS_INTRO = (
    "🗂 <b>Темы общего пула</b>\n\n"
    "По ним раскладываются новости и собираются выпуски. "
    "Пользователи видят эти темы в личке и в своих сводках."
)


async def _topics_view():
    async with db.session() as s:
        topics = await repo.global_topics(s, enabled_only=False)
    return TOPICS_INTRO, kb.admin_topics_kb(topics)


@router.callback_query(kb.AdmCb.filter(F.action == "topics"))
async def cb_topics(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.clear()
    text, markup = await _topics_view()
    await safe_edit(cb, text, markup)
    await cb.answer()


async def _topic_card(topic_id: int) -> tuple[str, object] | None:
    since = period_since()
    async with db.session() as s:
        topic = await repo.get_topic(s, topic_id)
        if topic is None:
            return None
        count = await repo.count_for_topic(s, topic.id, since)
    keywords = ", ".join(str(k) for k in (topic.keywords or [])) or "—"
    text = (
        f"{topic.emoji} <b>{html.escape(topic.title)}</b>\n"
        f"Код: <code>{html.escape(topic.slug)}</code>\n"
        f"Статус: {'✅ включена' if topic.enabled else '⏸ выключена'}\n"
        f"Новостей за период: {count}\n\n"
        f"🔤 Ключевые слова:\n<code>{html.escape(keywords)}</code>"
    )
    return text, kb.admin_topic_kb(topic)


@router.callback_query(kb.AdmCb.filter(F.action == "topic"))
async def cb_topic(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    card = await _topic_card(callback_data.id)
    if card is None:
        await cb.answer("Тема удалена", show_alert=True)
        return
    await safe_edit(cb, *card)
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "ttog"))
async def cb_topic_toggle(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        topic = await repo.get_topic(s, callback_data.id)
        if topic is None:
            await cb.answer("Тема удалена", show_alert=True)
            return
        topic.enabled = not topic.enabled
        await s.commit()
    card = await _topic_card(callback_data.id)
    if card:
        await safe_edit(cb, *card)
    await cb.answer("Сохранено")


@router.callback_query(kb.AdmCb.filter(F.action == "tdel"))
async def cb_topic_delete(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        topic = await repo.get_topic(s, callback_data.id)
    if topic is None:
        await cb.answer("Тема удалена", show_alert=True)
        return
    await safe_edit(
        cb,
        f"Удалить тему <b>{html.escape(topic.title)}</b> из общего пула?\n"
        "Она пропадёт из всех выпусков и списков.",
        kb.admin_topic_delete_kb(topic.id),
    )
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "tdel_yes"))
async def cb_topic_delete_yes(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        await repo.delete_topic(s, callback_data.id)
        await s.commit()
    text, markup = await _topics_view()
    await safe_edit(cb, text, markup)
    await cb.answer("Тема удалена")


@router.callback_query(kb.AdmCb.filter(F.action == "tnew"))
async def cb_topic_new(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.set_state(AdminFlow.topic_title)
    await cb.message.answer(
        "✍️ Название новой темы.\n"
        "Можно с эмодзи в начале — например <code>🐧 Линукс</code>.",
        reply_markup=kb.cancel_kb(),
    )
    await cb.answer()


@router.message(AdminFlow.topic_title, F.text)
async def got_topic_title(message: Message, state: FSMContext) -> None:
    if not await _guard(message, message.from_user.id):
        await state.clear()
        return
    await state.update_data(title=" ".join(message.text.split())[:64])
    await state.set_state(AdminFlow.topic_keywords)
    await message.answer(texts.TOPIC_ASK_KEYWORDS, reply_markup=kb.cancel_kb())


@router.message(AdminFlow.topic_keywords, F.text)
async def got_topic_keywords(message: Message, state: FSMContext) -> None:
    if not await _guard(message, message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    await state.clear()
    emoji, title = split_emoji(data.get("title") or "Тема")
    keywords = parse_keywords(message.text)
    async with db.session() as s:
        slug = await unique_slug(s, title, GLOBAL)
        topic = await repo.create_topic(
            s, slug=slug, title=title, keywords=keywords or [title.lower()],
            emoji=emoji, owner_id=GLOBAL,
        )
        await s.commit()
        topic_id = topic.id
    await message.answer(
        f"✅ Тема {emoji} <b>{html.escape(title)}</b> добавлена в общий пул "
        "и в площадки, где набор тем не меняли.",
        reply_markup=kb.main_menu(True),
    )
    asyncio.create_task(_backfill(topic_id))
    text, markup = await _topics_view()
    await message.answer(text, reply_markup=markup)


@router.callback_query(kb.AdmCb.filter(F.action.in_({"tname", "tkw"})))
async def cb_topic_edit(cb: CallbackQuery, callback_data: kb.AdmCb, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        topic = await repo.get_topic(s, callback_data.id)
    if topic is None:
        await cb.answer("Тема удалена", show_alert=True)
        return
    await state.update_data(topic_id=topic.id)
    if callback_data.action == "tname":
        await state.set_state(AdminFlow.topic_rename)
        await cb.message.answer(
            f"✍️ Новое название темы (сейчас: {topic.emoji} {html.escape(topic.title)}).",
            reply_markup=kb.cancel_kb(),
        )
    else:
        await state.set_state(AdminFlow.topic_edit_keywords)
        current = ", ".join(str(k) for k in (topic.keywords or [])) or "—"
        await cb.message.answer(
            f"{texts.TOPIC_ASK_KEYWORDS}\n\nСейчас:\n<code>{html.escape(current)}</code>",
            reply_markup=kb.cancel_kb(),
        )
    await cb.answer()


@router.message(AdminFlow.topic_rename, F.text)
async def got_topic_rename(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    emoji, title = split_emoji(" ".join(message.text.split())[:64])
    async with db.session() as s:
        topic = await repo.get_topic(s, int(data.get("topic_id") or 0))
        if topic is None:
            await message.answer("Тема удалена.")
            return
        topic.title = title
        topic.emoji = emoji
        await s.commit()
        topic_id = topic.id
    await message.answer("✅ Название обновлено.", reply_markup=kb.main_menu(True))
    card = await _topic_card(topic_id)
    if card:
        await message.answer(card[0], reply_markup=card[1])


@router.message(AdminFlow.topic_edit_keywords, F.text)
async def got_topic_keywords_edit(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    keywords = parse_keywords(message.text)
    topic_id = int(data.get("topic_id") or 0)
    async with db.session() as s:
        topic = await repo.get_topic(s, topic_id)
        if topic is None:
            await message.answer("Тема удалена.")
            return
        topic.keywords = keywords
        await s.commit()
    await message.answer(
        f"✅ Ключевые слова обновлены ({len(keywords)} шт.).",
        reply_markup=kb.main_menu(True),
    )
    asyncio.create_task(_backfill(topic_id))
    card = await _topic_card(topic_id)
    if card:
        await message.answer(card[0], reply_markup=card[1])


async def _backfill(topic_id: int) -> None:
    try:
        await ingest.backfill_topic(topic_id)
    except Exception:
        log.exception("Не удалось наполнить тему %s из архива", topic_id)


# --- Заявки пользователей ---

@router.callback_query(kb.AdmCb.filter(F.action == "reqs"))
async def cb_requests(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        topics = await repo.pending_requests(s)
        sources = await repo.pending_source_requests(s)
    if not topics and not sources:
        await safe_edit(cb, "📥 Заявок нет.", kb.admin_back_kb())
        await cb.answer()
        return
    await safe_edit(
        cb,
        f"📥 <b>Заявки</b>\n\nНа темы: {len(topics)} · на источники: {len(sources)}",
        kb.admin_back_kb(),
    )
    for req in topics[:10]:
        kws = ", ".join(str(k) for k in (req.keywords or [])) or "—"
        await cb.message.answer(
            f"📥 <b>{html.escape(req.title)}</b>\n"
            f"От: <code>{req.user_id}</code>\n"
            f"Ключевые слова: <code>{html.escape(kws)}</code>",
            reply_markup=kb.request_kb(req.id),
        )
    for req in sources[:10]:
        await cb.message.answer(
            f"📥 <b>{html.escape(req.title or req.url)}</b>\n"
            f"От: <code>{req.user_id}</code>\n"
            f"Тип: {'Telegram-канал' if req.kind == 'tg' else 'RSS/Atom'}\n"
            f"Адрес: <code>{html.escape(req.url)}</code>",
            reply_markup=kb.source_request_kb(req.id),
        )
    await cb.answer()


@router.callback_query(kb.SrcReqCb.filter())
async def cb_source_request(cb: CallbackQuery, callback_data: kb.SrcReqCb) -> None:
    """Решение по заявке на источник. До одобрения адрес не опрашивается."""
    if not await _guard(cb, cb.from_user.id):
        return
    approve = callback_data.action == "ok"
    async with db.session() as s:
        req = await repo.get_source_request(s, callback_data.id)
        if req is None:
            await cb.answer("Заявка не найдена", show_alert=True)
            return
        if req.status != "pending":
            await cb.answer(f"Заявка уже обработана ({req.status})", show_alert=True)
            return
        req.status = "approved" if approve else "rejected"
        req.decided_by = cb.from_user.id
        req.decided_at = datetime.now(timezone.utc)
        duplicate = False
        if approve:
            existing = await repo.source_by_url(s, req.url)
            duplicate = existing is not None
            if existing is None:
                src = await repo.create_source(
                    s, req.kind, req.url, req.title or req.url, added_by=req.user_id
                )
                req.source_id = src.id
            else:
                req.source_id = existing.id
        user_id, title, url = req.user_id, req.title or req.url, req.url
        await s.commit()

    verdict = (
        f"✅ Источник <b>{html.escape(title)}</b> добавлен — его новости начнут "
        "приходить после ближайшего опроса."
        if approve
        else f"❌ Заявку на источник <b>{html.escape(title)}</b> отклонили."
    )
    try:
        await cb.bot.send_message(user_id, verdict)
    except Exception:
        log.info("Не удалось уведомить пользователя %s", user_id)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception as e:
        log.info("Кнопки заявки уже сняты: %s", e)
    if approve and duplicate:
        note = "ℹ️ Такой источник уже есть, заявка закрыта: "
    else:
        note = "✅ Источник добавлен: " if approve else "❌ Отклонено: "
    await cb.message.answer(note + html.escape(url))
    await cb.answer()


@router.callback_query(kb.ReqCb.filter())
async def cb_request_decide(cb: CallbackQuery, callback_data: kb.ReqCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    approve = callback_data.action == "ok"
    async with db.session() as s:
        req = await repo.get_request(s, callback_data.id)
        if req is None:
            await cb.answer("Заявка не найдена", show_alert=True)
            return
        if req.status != "pending":
            await cb.answer(f"Заявка уже обработана ({req.status})", show_alert=True)
            return
        req.status = "approved" if approve else "rejected"
        req.decided_by = cb.from_user.id
        req.decided_at = datetime.now(timezone.utc)
        topic_id = None
        duplicate = False
        if approve:
            wanted = req.title.strip().lower()
            pool = await repo.global_topics(s, enabled_only=False)
            duplicate = any(t.title.strip().lower() == wanted for t in pool)
            if not duplicate:
                emoji, name = split_emoji(req.title)
                personal = (
                    await repo.get_topic(s, req.topic_id) if req.topic_id else None
                )
                if personal is not None and personal.owner_id != GLOBAL:
                    # переносим личную тему в общий пул: у неё уже есть
                    # привязанные новости, и пользователь не теряет подписку
                    personal.owner_id = GLOBAL
                    personal.slug = await unique_slug(s, personal.title, GLOBAL)
                    personal.position = max((t.position for t in pool), default=0) + 1
                    if personal.emoji in ("", PERSONAL_EMOJI):
                        personal.emoji = emoji
                    # тема стала общей не через create_topic — площадки
                    # добираем отдельно
                    await repo.attach_to_default_feeds(s, personal.id)
                    topic_id = personal.id
                else:
                    topic = await repo.create_topic(
                        s,
                        slug=await unique_slug(s, name, GLOBAL),
                        title=name,
                        keywords=list(req.keywords or []) or [wanted],
                        emoji=emoji,
                        owner_id=GLOBAL,
                    )
                    topic_id = topic.id
        user_id, title = req.user_id, req.title
        await s.commit()

    if approve and topic_id:
        asyncio.create_task(_backfill(topic_id))
    verdict = (
        f"✅ Ваша тема <b>{html.escape(title)}</b> добавлена в общий пул — "
        "теперь она доступна всем."
        if approve
        else f"❌ Заявку на тему <b>{html.escape(title)}</b> отклонили. "
        "Личная тема осталась у вас."
    )
    try:
        await cb.bot.send_message(user_id, verdict)
    except Exception:
        log.info("Не удалось уведомить пользователя %s", user_id)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception as e:
        log.info("Кнопки заявки уже сняты: %s", e)
    if approve and duplicate:
        note = "ℹ️ Такая тема уже есть в пуле, заявка закрыта: "
    else:
        note = "✅ Добавлено в пул: " if approve else "❌ Отклонено: "
    await cb.message.answer(note + html.escape(title))
    await cb.answer()


# --- Источники ---

SOURCES_INTRO = (
    "📡 <b>Источники</b>\n\n"
    "RSS/Atom-ленты и публичные Telegram-каналы, которые опрашивает бот.\n"
    "⚠️ — источник отвечает ошибкой."
)


async def _sources_view(page: int = 0):
    per_page = kb.PAGE_ADMIN_SOURCES
    async with db.session() as s:
        rows = await repo.sources(s)
    pages = max(1, math.ceil(len(rows) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per_page : (page + 1) * per_page]
    broken = sum(1 for r in rows if r.last_error)
    text = SOURCES_INTRO + f"\n\nВсего лент: {len(rows)}"
    if broken:
        text += f" · с ошибкой: {broken}"
    return text, kb.admin_sources_kb(chunk, page, pages)


@router.callback_query(kb.AdmCb.filter(F.action == "srcs"))
async def cb_sources(
    cb: CallbackQuery, callback_data: kb.AdmCb, state: FSMContext
) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.clear()
    text, markup = await _sources_view(callback_data.page)
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "src"))
async def cb_source(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        src = await repo.get_source(s, callback_data.id)
    if src is None:
        await cb.answer("Источник удалён", show_alert=True)
        return
    from ...timeutil import fmt_local

    text = (
        f"📡 <b>{html.escape(src.title or src.url)}</b>\n"
        f"Тип: {'Telegram-канал' if src.kind == 'tg' else 'RSS/Atom'}\n"
        f"Адрес: <code>{html.escape(src.url)}</code>\n"
        f"Статус: {'✅ включён' if src.enabled else '⏸ выключен'}\n"
        f"Последний опрос: {fmt_local(src.last_fetch_at)}"
    )
    if src.added_by:
        text += f"\nПредложил: <code>{src.added_by}</code>"
    if src.last_error:
        text += f"\n⚠️ Ошибка: <code>{html.escape(src.last_error)}</code>"
    await safe_edit(cb, text, kb.admin_source_kb(src, callback_data.page))
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "stog"))
async def cb_source_toggle(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        src = await repo.get_source(s, callback_data.id)
        if src is None:
            await cb.answer("Источник удалён", show_alert=True)
            return
        src.enabled = not src.enabled
        await s.commit()
    text, markup = await _sources_view(callback_data.page)
    await safe_edit(cb, text, markup)
    await cb.answer("Сохранено")


@router.callback_query(kb.AdmCb.filter(F.action == "sdel"))
async def cb_source_delete(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        src = await repo.get_source(s, callback_data.id)
    if src is None:
        await cb.answer("Источник удалён", show_alert=True)
        return
    await safe_edit(
        cb,
        f"Удалить источник <b>{html.escape(src.title or src.url)}</b>?",
        kb.admin_source_delete_kb(src.id, callback_data.page),
    )
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "sdel_yes"))
async def cb_source_delete_yes(cb: CallbackQuery, callback_data: kb.AdmCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        await repo.delete_source(s, callback_data.id)
        await s.commit()
    text, markup = await _sources_view(callback_data.page)
    await safe_edit(cb, text, markup)
    await cb.answer("Источник удалён")


@router.callback_query(kb.AdmCb.filter(F.action == "snew"))
async def cb_source_new(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.set_state(AdminFlow.source_url)
    await cb.message.answer(texts.SOURCE_ASK_ADMIN, reply_markup=kb.cancel_kb())
    await cb.answer()


async def add_sources(message: Message, raw: str) -> bool:
    """Проверяет и заводит источники из сообщения. False — ни один не подошёл.

    Адресов в сообщении может быть много: список каналов проще прислать одним
    сообщением, чем открывать «➕ Добавить» по разу на канал. Ответ поэтому не
    «добавлено/не добавлено», а отчёт по каждому адресу: пачку присылают
    как есть, вперемешку с тем, что уже добавлено или не отвечает.
    """
    from ... import sources as feeds

    refs = feeds.split_refs(raw)
    if not refs:
        await message.answer("⚠️ Адресов в сообщении не нашлось. " + texts.SOURCE_HINT)
        return False
    extra = refs[feeds.MAX_REFS:]
    refs = refs[: feeds.MAX_REFS]
    note = None
    if len(refs) > 1:
        note = await message.answer(f"⏳ Проверяю адреса: {len(refs)}…")
    results = await feeds.probe_many(refs)

    added: list[str] = []
    known: list[str] = []
    bad: list[str] = []
    async with db.session() as s:
        for ref, found in results:
            if found is None:
                bad.append(ref)
                continue
            kind, url, title, count = found
            # проверка идёт по нормализованному адресу, поэтому здесь же
            # отсеиваются и повторы внутри самой пачки
            if await repo.source_by_url(s, url) is not None:
                known.append(title or url)
                continue
            await repo.create_source(s, kind, url, title)
            added.append(f"{title or url} — на пробу {count}")
        await s.commit()

    lines: list[str] = []
    if added:
        lines.append(f"✅ <b>Добавлено источников: {len(added)}</b>")
        lines += [f"• {html.escape(name)}" for name in added]
        lines.append("Новости из них подтянутся при ближайшем опросе.")
    if known:
        lines += ["", f"ℹ️ Уже были в списке: {len(known)}"]
        lines += [f"• {html.escape(name)}" for name in known]
    if bad:
        lines += ["", f"⚠️ Не подошли: {len(bad)}"]
        lines += [f"• <code>{html.escape(ref)}</code>" for ref in bad]
    if extra:
        lines += [
            "",
            f"…остальные {len(extra)} не взяли: за раз бот проверяет не больше "
            f"{feeds.MAX_REFS} адресов. Пришлите их следующим сообщением.",
        ]
    if not added and not known:
        lines += ["", texts.SOURCE_HINT, "Пришлите другой адрес."]
    await replace_note(
        message, note, "\n".join(lines), kb.main_menu(True) if added or known else None
    )
    if not added and not known:
        return False
    text, markup = await _sources_view()
    await message.answer(text, reply_markup=markup)
    return True


@router.message(AdminFlow.source_url, F.text)
async def got_source_url(message: Message, state: FSMContext) -> None:
    if not await _guard(message, message.from_user.id):
        await state.clear()
        return
    if await add_sources(message, message.text):
        await state.clear()


@router.message(F.chat.type == "private", Command("allsources"))
async def cmd_sources(message: Message, state: FSMContext) -> None:
    if not await _guard(message, message.from_user.id):
        return
    await state.clear()
    text, markup = await _sources_view()
    await message.answer(text, reply_markup=markup)


@router.message(F.chat.type == "private", Command("addsource"))
async def cmd_add_source(
    message: Message, command: CommandObject, state: FSMContext
) -> None:
    if not await _guard(message, message.from_user.id):
        return
    if not command.args:
        await state.set_state(AdminFlow.source_url)
        await message.answer(texts.SOURCE_ASK_ADMIN, reply_markup=kb.cancel_kb())
        return
    await state.clear()
    await add_sources(message, command.args)


# --- Справочник тегов ---

TAGS_INTRO = (
    "🏷 <b>Теги</b>\n\n"
    "Словарь растёт сам: теги предлагает ИИ при разборе новости, бот приводит "
    "их к канону. Здесь мусор прячется, а синонимы склеиваются.\n"
    "Рядом с тегом — на скольких новостях он стоит."
)


async def _tags_view(page: int) -> tuple[str, object]:
    per_page = kb.PAGE_TAGS
    async with db.session() as s:
        total = await repo.count_tags(s, with_hidden=True)
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(page, pages - 1))
        rows = await repo.tags_page(
            s, limit=per_page, offset=page * per_page, with_hidden=True
        )
    return f"{TAGS_INTRO}\n\nВсего тегов: {total}.", kb.admin_tags_kb(rows, page, pages)


@router.callback_query(kb.TagCb.filter(F.action == "admin"))
async def cb_tags(cb: CallbackQuery, callback_data: kb.TagCb, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.clear()
    await safe_edit(cb, *await _tags_view(callback_data.page))
    await cb.answer()


async def _tag_card(tag_id: int, page: int) -> tuple[str, object] | None:
    async with db.session() as s:
        tag = await repo.get_tag(s, tag_id)
        if tag is None:
            return None
        target = await repo.get_tag(s, tag.alias_of) if tag.alias_of else None
    text = (
        f"🏷 <b>{html.escape(tag.label)}</b>\n"
        f"Код: <code>{html.escape(tag.slug)}</code>\n"
        f"Вид: {tagging.kind_title(tag.kind)}\n"
        f"Новостей: {tag.uses}\n"
        f"Статус: {'⏸ скрыт' if tag.hidden else '✅ показывается'}"
    )
    if target is not None:
        text += f"\nСклеен с: <b>{html.escape(target.label)}</b>"
    return text, kb.admin_tag_kb(tag, page)


@router.callback_query(kb.TagCb.filter(F.action == "open"))
async def cb_tag_open(cb: CallbackQuery, callback_data: kb.TagCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    card = await _tag_card(callback_data.id, callback_data.page)
    if card is None:
        await cb.answer("Тег удалён", show_alert=True)
        return
    await safe_edit(cb, *card)
    await cb.answer()


@router.callback_query(kb.TagCb.filter(F.action == "hide"))
async def cb_tag_hide(cb: CallbackQuery, callback_data: kb.TagCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        tag = await repo.get_tag(s, callback_data.id)
        if tag is None:
            await cb.answer("Тег удалён", show_alert=True)
            return
        tag.hidden = not tag.hidden
        await s.commit()
    card = await _tag_card(callback_data.id, callback_data.page)
    if card:
        await safe_edit(cb, *card)
    await cb.answer("Сохранено")


@router.callback_query(kb.TagCb.filter(F.action == "kind"))
async def cb_tag_kind(cb: CallbackQuery, callback_data: kb.TagCb) -> None:
    """Вид тега переключается по кругу: видов четыре, отдельный экран лишний."""
    if not await _guard(cb, cb.from_user.id):
        return
    order = list(tagging.KINDS)
    async with db.session() as s:
        tag = await repo.get_tag(s, callback_data.id)
        if tag is None:
            await cb.answer("Тег удалён", show_alert=True)
            return
        current = order.index(tag.kind) if tag.kind in order else -1
        tag.kind = order[(current + 1) % len(order)]
        title = tagging.kind_title(tag.kind)
        await s.commit()
    card = await _tag_card(callback_data.id, callback_data.page)
    if card:
        await safe_edit(cb, *card)
    await cb.answer(title)


@router.callback_query(kb.TagCb.filter(F.action == "merge"))
async def cb_tag_merge(cb: CallbackQuery, callback_data: kb.TagCb, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        tag = await repo.get_tag(s, callback_data.id)
    if tag is None:
        await cb.answer("Тег удалён", show_alert=True)
        return
    await state.set_state(AdminFlow.tag_merge)
    await state.update_data(tag_id=tag.id, tag_page=callback_data.page)
    await cb.message.answer(
        f"🔗 В какой тег влить <b>{html.escape(tag.label)}</b>?\n"
        "Пришлите код целевого тега — например <code>kubernetes</code>.\n\n"
        "Новости переедут к нему, а этот останется синонимом: фильтры "
        "пользователей доедут до нового тега, а не осыплются.",
        reply_markup=kb.cancel_kb(),
    )
    await cb.answer()


@router.message(AdminFlow.tag_merge, F.text)
async def got_tag_merge(message: Message, state: FSMContext) -> None:
    if not await _guard(message, message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    src_id = int(data.get("tag_id") or 0)
    page = int(data.get("tag_page") or 0)
    slug = tagging.normalize(message.text)
    if slug is None:
        await message.answer("Не похоже на тег. Пришлите код — например <code>go</code>.")
        return
    async with db.session() as s:
        target = await repo.tag_by_slug(s, slug)
        if target is None:
            await message.answer(
                f"Тега <code>{html.escape(slug)}</code> нет. "
                "Пришлите код существующего тега."
            )
            return
        if target.id == src_id:
            await message.answer("Это тот же самый тег. Пришлите другой код.")
            return
        moved = await repo.merge_tags(s, src_id, target.id)
        name = target.label
        await s.commit()
    await state.clear()
    await message.answer(
        f"🔗 Склеено: новостей переехало {moved}, теперь это "
        f"<b>{html.escape(name)}</b>.",
        reply_markup=kb.main_menu(True),
    )
    text, markup = await _tags_view(page)
    await message.answer(text, reply_markup=markup)


# --- Параметры ---

@router.callback_query(kb.AdmCb.filter(F.action == "params"))
async def cb_params(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.clear()
    await safe_edit(
        cb,
        "🎛 <b>Параметры</b>\n\nЗначения применяются ко всему боту; "
        "у площадок период и число новостей можно переопределить отдельно.",
        kb.admin_params_kb(),
    )
    await cb.answer()


def _param_text(key: str) -> str:
    spec = params.BY_KEY[key]
    text = (
        f"🎛 <b>{html.escape(spec.title)}</b>\n\n"
        f"Текущее значение: <code>{html.escape(params.display(key))}</code>\n"
        f"По умолчанию: <code>{html.escape(str(spec.default()))}</code>"
    )
    if spec.hint:
        text += f"\n\n{html.escape(spec.hint)}"
    if spec.kind == "int" and (spec.minimum or spec.maximum):
        text += f"\n\nДопустимо: {spec.minimum}…{spec.maximum}"
    return text


@router.callback_query(kb.ParamCb.filter(F.action == "open"))
async def cb_param_open(cb: CallbackQuery, callback_data: kb.ParamCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    if callback_data.key not in params.BY_KEY:
        await cb.answer()
        return
    await safe_edit(cb, _param_text(callback_data.key), kb.param_kb(callback_data.key))
    await cb.answer()


@router.callback_query(kb.ParamCb.filter(F.action.in_({"toggle", "reset"})))
async def cb_param_change(cb: CallbackQuery, callback_data: kb.ParamCb) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    key = callback_data.key
    if key not in params.BY_KEY:
        await cb.answer()
        return
    if callback_data.action == "toggle":
        await params.set_value(key, not params.get_bool(key))
    else:
        await params.reset(key)
    await safe_edit(cb, _param_text(key), kb.param_kb(key))
    await cb.answer("Сохранено")


@router.callback_query(kb.ParamCb.filter(F.action == "edit"))
async def cb_param_edit(cb: CallbackQuery, callback_data: kb.ParamCb, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    if callback_data.key not in params.BY_KEY:
        await cb.answer()
        return
    await state.set_state(AdminFlow.param_value)
    await state.update_data(param_key=callback_data.key)
    await cb.message.answer(
        f"✍️ Новое значение для «{params.BY_KEY[callback_data.key].title}».",
        reply_markup=kb.cancel_kb(),
    )
    await cb.answer()


@router.message(AdminFlow.param_value, F.text)
async def got_param_value(message: Message, state: FSMContext) -> None:
    if not await _guard(message, message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    key = data.get("param_key")
    if key not in params.BY_KEY:
        await state.clear()
        return
    value, error = params.validate(key, message.text)
    if error:
        await message.answer(f"⚠️ {error}")
        return
    await params.set_value(key, value)
    await state.clear()
    await message.answer("✅ Параметр сохранён.", reply_markup=kb.main_menu(True))
    await message.answer(_param_text(key), reply_markup=kb.param_kb(key))


# --- Админы (только супер-админ) ---

@router.callback_query(kb.AdmCb.filter(F.action == "admins"))
async def cb_admins(cb: CallbackQuery, state: FSMContext) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await state.clear()
    lines = ["👑 <b>Супер-админы</b>", ""]
    async with db.session() as s:
        for uid in super_admin_ids():
            user = await repo.get_user_row(s, uid)
            name = ""
            if user and user.username:
                name = f" — @{user.username}"
            elif user and user.first_name:
                name = f" — {html.escape(user.first_name)}"
            lines.append(f"• <code>{uid}</code>{name}")
    lines += [
        "",
        "Они распоряжаются самим ботом: темы общего пула, источники, параметры, "
        "все площадки.",
        "",
        "Список задаётся на сервере — <code>SUPER_ADMIN_IDS</code> в "
        "<code>.env</code>, через запятую. Из бота он не меняется намеренно: "
        "права на бота не должны зависеть от нажатой кнопки.",
        "",
        "Настройками бота в конкретном чате распоряжается тот, кто добавил его "
        "в этот чат.",
    ]
    await safe_edit(cb, "\n".join(lines), kb.admin_back_kb())
    await cb.answer()


# --- Площадки, статистика, служебные действия ---

@router.callback_query(kb.AdmCb.filter(F.action == "feeds"))
async def cb_feeds(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    async with db.session() as s:
        feeds = await repo.all_feeds(s)
    await safe_edit(
        cb,
        "📣 <b>Все площадки</b>\n\n👤 — личные сводки, 📣 — каналы и чаты.",
        kb.admin_feeds_kb(feeds),
    )
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "stats"))
async def cb_stats(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    since = period_since()
    async with db.session() as s:
        data = await repo.stats(s, since)
        topics = await repo.global_topics(s, enabled_only=False)
        by_topic = {t.title: await repo.count_for_topic(s, t.id, since) for t in topics}
        top_tags = await repo.tags_since(s, since, limit=15)
    lines = [
        "📊 <b>Статистика</b>",
        "",
        f"Новостей за период: <b>{data['news_period']}</b>",
        f"Всего в базе: {data['news_total']} (не разобрано {data['unclassified']}, "
        f"не вычитано {data['unread']})",
        "",
        "<b>По темам за период:</b>",
    ]
    lines += [f"• {html.escape(name)}: {count}" for name, count in by_topic.items()]
    if top_tags:
        lines += [
            "",
            "<b>Частые теги за период:</b>",
            ", ".join(f"{html.escape(t.label)}" for t in top_tags),
        ]
    lines += [
        "",
        f"Источники: {data['sources_on']} вкл., {data['sources_bad']} с ошибкой",
        f"Теги: {data['tags']}",
        f"Площадки: {data['feeds_on']} из {data['feeds']}",
        f"Пользователи: {data['users']}",
        "",
        (
            f"ИИ: {'вкл' if params.get_bool('ai_enabled') else 'выкл'} · "
            f"{html.escape(ai.describe())}"
        ),
    ]
    await safe_edit(cb, "\n".join(lines), kb.admin_back_kb())
    await cb.answer()


@router.callback_query(kb.AdmCb.filter(F.action == "ingest"))
async def cb_ingest(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await cb.answer("Запускаю опрос источников…")
    try:
        result = await ingest.run_once()
    except Exception as e:
        log.exception("Ручной сбор новостей не удался")
        await cb.message.answer(f"⚠️ Сбой сбора: {html.escape(str(e)[:200])}")
        return
    await cb.message.answer(
        f"🔄 Готово. Новых новостей: <b>{result['added']}</b>, "
        f"вычитано статей: {result['read']} (не отдались {result['read_failed']}), "
        f"разобрано: {result['classified']}, "
        f"саммари по разделам: {result['sections']}, "
        f"источников с ошибкой: {result['errors']}."
    )


@router.callback_query(kb.AdmCb.filter(F.action == "resum"))
async def cb_resummarize(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await cb.answer("Пересобираю саммари…")
    try:
        sections = await summaries.rebuild()
    except Exception as e:
        log.exception("Пересборка саммари не удалась")
        await cb.message.answer(f"⚠️ Не вышло: {html.escape(str(e)[:200])}")
        return
    await cb.message.answer(
        f"🧠 Саммари пересобраны по {sections} разделам."
        if sections
        else "🧠 За период новостей нет — пересобирать нечего."
    )


@router.callback_query(kb.AdmCb.filter(F.action == "reread"))
async def cb_reread(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    count = await ingest.reread_recent()
    await cb.answer("Помечено к перечитыванию")
    await cb.message.answer(
        f"🔁 К повторному вычитыванию помечено новостей: <b>{count}</b>.\n"
        "Бот пройдёт по ссылкам в ближайшие циклы сбора — по "
        f"{params.get_int('article_read_limit')} за раз."
    )


@router.callback_query(kb.AdmCb.filter(F.action == "reclass"))
async def cb_reclass(cb: CallbackQuery) -> None:
    if not await _guard(cb, cb.from_user.id):
        return
    await ingest.reclassify_all()
    await cb.answer("Помечено к переразбору")
    await cb.message.answer(
        "♻️ Все новости помечены к переразбору по темам. "
        "Разбор идёт пачками при каждом опросе источников — "
        "часть новостей обновится сразу, остальные в ближайшие циклы."
    )
    asyncio.create_task(_reclassify())


async def _reclassify() -> None:
    try:
        await ingest.classify_pending()
    except Exception:
        log.exception("Переразбор новостей не удался")
