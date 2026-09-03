"""Точка входа: БД, параметры, стартовые данные, бот, фоновые циклы."""
import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats

from . import db, params, seed
from .bot.handlers import setup as setup_handlers
from .config import settings
from .scheduler import ingest_loop, publisher_loop

log = logging.getLogger(__name__)

PRIVATE_COMMANDS = [
    BotCommand(command="start", description="Меню"),
    BotCommand(command="news", description="Новости по темам"),
    BotCommand(command="digest", description="Моя сводка"),
    BotCommand(command="mytopics", description="Мои темы"),
    BotCommand(command="sources", description="Мои источники"),
    BotCommand(command="id", description="ID чата"),
    BotCommand(command="help", description="Помощь"),
]

GROUP_COMMANDS = [
    BotCommand(command="setup", description="Настроить сводку в этом чате"),
    BotCommand(command="id", description="ID чата"),
]


async def main() -> None:
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not settings.bot_token:
        raise SystemExit("Не задан BOT_TOKEN (см. .env.example)")

    await db.init(settings.database_url)
    await params.load()
    await seed.run()
    log.info("БД готова, параметры загружены")

    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )
    dp = Dispatcher(storage=MemoryStorage())
    setup_handlers(dp)

    await bot.set_my_commands(PRIVATE_COMMANDS)
    await bot.set_my_commands(GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())

    tasks = [
        asyncio.create_task(publisher_loop(bot)),
        asyncio.create_task(ingest_loop()),
    ]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info("Бот запущен (polling)")
        await dp.start_polling(bot)
    finally:
        for task in tasks:
            task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
