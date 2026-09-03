from aiogram import Dispatcher

from . import admin, feeds, menu, mytopics, news, sources


def setup(dp: Dispatcher) -> None:
    # menu идёт первым: кнопки нижнего меню перехватываются в любом состоянии
    dp.include_router(menu.router)
    dp.include_router(news.router)
    dp.include_router(mytopics.router)
    dp.include_router(sources.router)
    dp.include_router(feeds.router)
    dp.include_router(admin.router)
    dp.include_router(menu.fallback_router)
