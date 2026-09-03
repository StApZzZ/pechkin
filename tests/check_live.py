"""Живая проверка: реальные источники → сбор → выпуск (Telegram не задействован).

Нужен доступ в интернет. ИИ не вызывается, если не задан AI_API_KEY —
раскладка по темам тогда идёт по ключевым словам.

    python tests/check_live.py
"""
import asyncio
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DB_FILE = Path(tempfile.mkdtemp(prefix="pechkin-live-")) / "live.db"
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{DB_FILE}")
os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("DEFAULT_FEED_CHAT_ID", "5175655332")
os.environ.setdefault("DEFAULT_FEED_OWNER_ID", "8156643264")

from aiogram import Bot  # noqa: E402
from aiogram.client.default import DefaultBotProperties  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.enums import ParseMode  # noqa: E402
from aiogram.types import Chat, Message  # noqa: E402

from app import db, digest, ingest, params, scheduler, seed  # noqa: E402
from app.data.defaults import DEFAULT_SOURCES  # noqa: E402
from app.db import repo  # noqa: E402
from app.sources import rss  # noqa: E402

sent: list[tuple[int, str]] = []


class FakeSession(BaseSession):
    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        payload = method.model_dump(exclude_none=True)
        if type(method).__name__ == "SendMessage":
            sent.append((payload["chat_id"], payload["text"]))
            return Message.model_construct(
                message_id=len(sent), date=datetime.now(timezone.utc),
                chat=Chat(id=payload["chat_id"], type="channel"), text=payload["text"],
            )
        return True


async def check_sources() -> None:
    print("📡 Источники по умолчанию")

    async def probe(kind, url, title):
        try:
            _, items = await rss.fetch(url, 3)
            return f"  ✅ {title:20s} {len(items)} новостей"
        except Exception as e:
            return f"  ❌ {title:20s} {url} — {e}"

    for line in await asyncio.gather(*[probe(*src) for src in DEFAULT_SOURCES]):
        print(line)


async def main() -> int:
    await db.init(os.environ["DATABASE_URL"])
    await params.load()
    await seed.run()
    await check_sources()

    print("\n🔄 Сбор новостей")
    result = await ingest.run_once()
    print(f"  добавлено {result['added']}, вычитано статей {result['read']} "
          f"(не отдались {result['read_failed']}), разобрано {result['classified']}, "
          f"саммари по разделам {result['sections']}, "
          f"источников с ошибкой {result['errors']}")

    since = digest.period_since()
    async with db.session() as s:
        for topic in await repo.global_topics(s):
            print(f"  {topic.emoji} {topic.title}: {await repo.count_for_topic(s, topic.id, since)}")
        top = await repo.tags_since(s, since, limit=15)
        if top:
            print("  🏷 частые теги: " + ", ".join(f"{t.label} ({t.uses})" for t in top))
        wrote_headline = sum(
            1 for i in await repo.latest_items(s, since, limit=200) if i.headline
        )
        print(f"  ✍️ новостей со своим заголовком: {wrote_headline}")
        feed = await repo.feed_for_chat(s, int(os.environ["DEFAULT_FEED_CHAT_ID"]))
        feed.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await s.commit()
        feed_id = feed.id

    bot = Bot(os.environ["BOT_TOKEN"], session=FakeSession(),
              default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    print("\n📬 Выпуск по расписанию")
    await scheduler._publish_tick(bot)
    if not sent:
        print("  ⚠️ выпуск не собран — вероятно, за период нет новостей")
        await bot.session.close()
        return 1
    for chat_id, text in sent:
        print(f"\n--- сообщение в {chat_id} ({len(text)} символов) ---\n{text}")

    urls = re.findall(r'href="([^"]+)"', "\n".join(t for _, t in sent))
    print(f"\n  ✅ ссылок на источники: {len(urls)}, дублей: {len(urls) - len(set(urls))}")

    async with db.session() as s:
        marked = await repo.sent_ids(s, feed_id)
        feed = await repo.get_feed(s, feed_id)
    pages, used = await digest.build_for_feed(feed)
    overlap = set(used) & marked
    print(f"  ✅ следующий выпуск не повторяет отправленное: пересечение {len(overlap)}")
    print(f"  ✅ следующий запуск площадки: {feed.next_run_at}")
    await bot.session.close()
    return 0 if not overlap and len(urls) == len(set(urls)) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
