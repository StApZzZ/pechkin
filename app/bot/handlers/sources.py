"""Личный список источников: что читать, а что нет, и заявка на свой.

Общий список источников один на всех и правится админом. Но читают его разные
люди: кому-то лента вендора нужна, а кому-то она каждый день перебивает всё
остальное. Поэтому выключение источника здесь — личное: оно вычитается из
ленты новостей и из личной сводки того, кто выключил, и ни на кого больше не
влияет.

Свой источник пользователь предлагает заявкой. До одобрения админом бот его не
опрашивает: ходить по произвольному адресу с сервера по первой просьбе —
плохая идея, даже если адрес выглядит безобидно.
"""
import html
import logging
import math

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ... import db, params, sources as feeds_source
from ...db import repo
from ...db.models import FILTER_SOURCE, SCOPE_USER
from .. import keyboards as kb
from .. import texts
from ..common import is_super, notify_admins, replace_note, safe_edit
from ..states import SourceFlow

log = logging.getLogger(__name__)
router = Router(name="sources")

async def _view(user_id: int, page: int = 0) -> tuple[str, object]:
    per_page = kb.PAGE_SOURCES
    async with db.session() as s:
        rows = await repo.sources(s, enabled_only=True)
        muted = await repo.filter_ids(s, SCOPE_USER, user_id, FILTER_SOURCE)
        pending = len(await repo.user_source_requests(s, user_id))
    pages = max(1, math.ceil(len(rows) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = rows[page * per_page : (page + 1) * per_page]
    off = len(muted & {r.id for r in rows})
    text = texts.SOURCES_INTRO + f"\n\nВсего лент: {len(rows)}"
    if off:
        text += f" · выключено вами: {off}"
    if pending:
        text += f"\n⏳ Ваших заявок на рассмотрении: {pending}"
    return text, kb.sources_kb(
        chunk,
        muted,
        page,
        pages,
        can_add=params.get_bool("user_sources"),
        pending=pending,
    )


async def show_sources(message: Message, user_id: int) -> None:
    text, markup = await _view(user_id)
    await message.answer(text, reply_markup=markup)


@router.message(F.chat.type == "private", Command("sources"))
async def cmd_sources(message: Message, state: FSMContext) -> None:
    await state.clear()
    async with db.session() as s:
        await repo.get_or_create_user(s, message.from_user)
        await s.commit()
    await show_sources(message, message.from_user.id)


@router.callback_query(kb.SrcCb.filter(F.action == "list"))
async def cb_list(cb: CallbackQuery, callback_data: kb.SrcCb, state: FSMContext) -> None:
    await state.clear()
    text, markup = await _view(cb.from_user.id, callback_data.page)
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(kb.SrcCb.filter(F.action == "tog"))
async def cb_toggle(cb: CallbackQuery, callback_data: kb.SrcCb) -> None:
    async with db.session() as s:
        src = await repo.get_source(s, callback_data.id)
        if src is None:
            await cb.answer("Источник удалён", show_alert=True)
            return
        muted = await repo.toggle_filter(
            s, SCOPE_USER, cb.from_user.id, FILTER_SOURCE, src.id
        )
        title = src.title or src.url
        await s.commit()
    text, markup = await _view(cb.from_user.id, callback_data.page)
    await safe_edit(cb, text, markup)
    await cb.answer(f"{'🚫 Выключен' if muted else '✅ Включён'}: {title}"[:200])


@router.callback_query(kb.SrcCb.filter(F.action == "all"))
async def cb_all(cb: CallbackQuery, callback_data: kb.SrcCb) -> None:
    async with db.session() as s:
        await repo.clear_filters(s, SCOPE_USER, cb.from_user.id, FILTER_SOURCE)
        await s.commit()
    text, markup = await _view(cb.from_user.id, callback_data.page)
    await safe_edit(cb, text, markup)
    await cb.answer("Все источники включены")


@router.callback_query(kb.SrcCb.filter(F.action == "mine"))
async def cb_mine(cb: CallbackQuery) -> None:
    async with db.session() as s:
        rows = await repo.user_source_requests(s, cb.from_user.id)
    if not rows:
        await safe_edit(cb, "⏳ Заявок на рассмотрении нет.", kb.back_to_sources_kb())
        await cb.answer()
        return
    lines = ["⏳ <b>Ваши заявки на источники</b>", ""]
    lines += [
        f"• <code>{html.escape(r.url)}</code>"
        + (f"\n  {html.escape(r.title)}" if r.title else "")
        for r in rows
    ]
    lines += ["", "Админ посмотрит их и добавит источник либо отклонит заявку."]
    await safe_edit(cb, "\n".join(lines), kb.back_to_sources_kb())
    await cb.answer()


@router.callback_query(kb.SrcCb.filter(F.action == "add"))
async def cb_add(cb: CallbackQuery, state: FSMContext) -> None:
    if not params.get_bool("user_sources"):
        await cb.answer("Приём заявок на источники сейчас выключен", show_alert=True)
        return
    limit = params.get_int("max_user_source_requests")
    async with db.session() as s:
        mine = await repo.user_source_requests(s, cb.from_user.id)
    if len(mine) >= limit:
        await cb.answer(
            f"У вас уже {len(mine)} заявок на рассмотрении — дождитесь ответа.",
            show_alert=True,
        )
        return
    await state.set_state(SourceFlow.url)
    await cb.message.answer(texts.SOURCE_ASK, reply_markup=kb.cancel_kb())
    await cb.answer()


@router.message(SourceFlow.url, F.text)
async def got_url(message: Message, state: FSMContext) -> None:
    """Заявка на источник — можно сразу пачкой адресов.

    Пачка упирается в тот же лимит нерассмотренных заявок: сколько осталось
    свободных, столько адресов из сообщения и берём, про остальные говорим
    прямо. Иначе человек прислал бы двенадцать каналов, увидел «заявка
    отправлена» и ждал одиннадцати, которых нет.
    """
    user_id = message.from_user.id
    if not params.get_bool("user_sources"):
        await state.clear()
        await message.answer("Приём заявок на источники сейчас выключен.")
        return
    limit = params.get_int("max_user_source_requests")
    async with db.session() as s:
        await repo.get_or_create_user(s, message.from_user)
        await s.commit()
        free = limit - len(await repo.user_source_requests(s, user_id))
    if free <= 0:
        await state.clear()
        await message.answer(
            f"У вас уже {limit} заявок на рассмотрении — дождитесь ответа.",
            reply_markup=kb.main_menu(is_super(user_id)),
        )
        return

    refs = feeds_source.split_refs(message.text)
    if not refs:
        await message.answer("⚠️ Адресов в сообщении не нашлось. " + texts.SOURCE_HINT)
        return
    extra = refs[free:]
    refs = refs[:free]
    note = None
    if len(refs) > 1:
        note = await message.answer(f"⏳ Проверяю адреса: {len(refs)}…")
    # адреса чужие, поэтому строгая проверка: не локальная сеть и не служебный
    # адрес облака, — а дальше всё равно модерация
    results = await feeds_source.probe_many(refs, strict=True)

    sent: list[str] = []
    known: list[str] = []
    bad: list[str] = []
    notices: list[tuple[int, str, str, str, int]] = []
    async with db.session() as s:
        for ref, found in results:
            if found is None:
                bad.append(ref)
                continue
            kind, url, title, count = found
            if await repo.source_by_url(s, url) is not None:
                known.append(f"{title or url} — уже в списке")
                continue
            if await repo.source_request_by_url(s, url) is not None:
                known.append(f"{title or url} — заявка уже на рассмотрении")
                continue
            req = await repo.create_source_request(s, user_id, kind, url, title)
            sent.append(title or url)
            notices.append((req.id, kind, url, title or url, count))
        await s.commit()

    lines: list[str] = []
    if sent:
        lines.append(f"📨 <b>Заявок отправлено: {len(sent)}</b>")
        lines += [f"• {html.escape(name)}" for name in sent]
        lines.append(
            "Одобрят — источник появится в списке, и его новости начнут приходить."
        )
    if known:
        lines += ["", f"ℹ️ Пропущено: {len(known)}"]
        lines += [f"• {html.escape(name)}" for name in known]
    if bad:
        lines += ["", f"⚠️ Не подошли: {len(bad)}"]
        lines += [f"• <code>{html.escape(ref)}</code>" for ref in bad]
    if extra:
        lines += [
            "",
            f"…остальные {len(extra)} не взяли: на рассмотрении можно держать "
            f"не больше {limit} заявок. Пришлите их, когда эти рассмотрят.",
        ]
    if not sent and not known:
        lines += ["", texts.SOURCE_HINT, "Пришлите другой адрес."]
    await replace_note(
        message,
        note,
        "\n".join(lines),
        kb.main_menu(is_super(user_id)) if sent or known else None,
    )
    if not sent and not known:
        return
    await state.clear()

    who = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else html.escape(message.from_user.first_name or str(user_id))
    )
    for req_id, kind, url, title, count in notices:
        await notify_admins(
            message.bot,
            "📥 <b>Заявка на источник</b>\n\n"
            f"От: {who} (<code>{user_id}</code>)\n"
            f"Название: <b>{html.escape(title)}</b>\n"
            f"Тип: {'Telegram-канал' if kind == 'tg' else 'RSS/Atom'}\n"
            f"Адрес: <code>{html.escape(url)}</code>\n"
            f"На пробу получено новостей: {count}",
            kb.source_request_kb(req_id),
        )
    if not sent:
        return
    text, markup = await _view(user_id)
    await message.answer(text, reply_markup=markup)
