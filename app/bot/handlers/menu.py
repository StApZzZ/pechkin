"""Команды, нижнее меню и обработка «всего остального».

Роутер подключается первым: кнопки меню должны срабатывать в любом состоянии.
"""
import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ... import db
from ...db import repo
from .. import keyboards as kb
from .. import texts
from ..common import is_super, reply_in_dm
from . import admin, feeds, mytopics, news, sources

log = logging.getLogger(__name__)
router = Router(name="menu")

PRIVATE = F.chat.type == "private"


async def _touch(message: Message) -> bool:
    """Запоминает пользователя и говорит, супер-админ ли он."""
    async with db.session() as s:
        await repo.get_or_create_user(s, message.from_user)
        await s.commit()
    return is_super(message.from_user.id)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    # в чатах бот молчит: там только новости, всё остальное — в личке
    if message.chat.type != "private":
        return
    admin_flag = await _touch(message)
    await message.answer(
        texts.welcome(message.from_user.first_name),
        reply_markup=kb.main_menu(admin_flag),
    )


@router.message(PRIVATE, Command("help"))
@router.message(PRIVATE, F.text == kb.BTN_HELP)
async def cmd_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    admin_flag = is_super(message.from_user.id)
    await message.answer(texts.help_text(admin_flag), reply_markup=kb.main_menu(admin_flag))


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    thread = (
        f"\nТопик: <code>{message.message_thread_id}</code>"
        if message.is_topic_message and message.message_thread_id
        else ""
    )
    answer = (
        f"ID чата: <code>{message.chat.id}</code>{thread}\n"
        f"Ваш ID: <code>{message.from_user.id}</code>"
    )
    if message.chat.type == "private":
        await message.answer(answer)
        return
    # в чат не пишем: ответ уходит в личку тому, кто спросил. Личка закрыта —
    # молчим: чат остаётся лентой новостей, а не перепиской с ботом
    await reply_in_dm(message, answer)


@router.message(PRIVATE, F.text == kb.BTN_CANCEL)
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Отменено.", reply_markup=kb.main_menu(is_super(message.from_user.id))
    )


@router.message(PRIVATE, F.text == kb.BTN_NEWS)
async def btn_news(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _touch(message)
    await news.show_topics(message, message.from_user.id)


@router.message(PRIVATE, F.text == kb.BTN_DIGEST)
async def btn_digest(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _touch(message)
    await feeds.show_my_digest(message, message.from_user.id)


@router.message(PRIVATE, F.text == kb.BTN_TOPICS)
async def btn_topics(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _touch(message)
    await mytopics.show_my_topics(message, message.from_user.id)


@router.message(PRIVATE, F.text == kb.BTN_SOURCES)
async def btn_sources(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _touch(message)
    await sources.show_sources(message, message.from_user.id)


@router.message(PRIVATE, F.text == kb.BTN_PLACES)
async def btn_places(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _touch(message)
    await feeds.show_places(message, message.from_user.id)


@router.message(PRIVATE, F.text == kb.BTN_ADMIN)
async def btn_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _touch(message)
    await admin.show_admin(message, message.from_user.id)


@router.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery) -> None:
    await cb.answer()


fallback_router = Router(name="fallback")


@fallback_router.message(PRIVATE, StateFilter(None), F.text)
async def fallback(message: Message) -> None:
    await message.answer(
        texts.USE_BUTTONS, reply_markup=kb.main_menu(is_super(message.from_user.id))
    )
