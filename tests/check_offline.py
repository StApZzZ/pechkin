"""Офлайн-проверка без сети и без Telegram.

Прогоняет расписания, разбор ответа ИИ, параметры, клавиатуры и основные
сценарии хендлеров через Dispatcher с поддельной сессией Telegram.

    python tests/check_offline.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DB_FILE = Path(tempfile.mkdtemp(prefix="pechkin-test-")) / "check.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB_FILE}"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["SUPER_ADMIN_IDS"] = "514678162"
os.environ["ADMIN_IDS"] = ""
os.environ["DEFAULT_FEED_CHAT_ID"] = "5175655332"
os.environ["DEFAULT_FEED_OWNER_ID"] = "8156643264"

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.client.default import DefaultBotProperties  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.enums import ParseMode  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    ChatMemberMember,
    ChatMemberOwner,
    ChatShared,
    Message,
    Update,
    User as TgUser,
)

from app import ai, classify, db, params, seed  # noqa: E402
from app.bot import keyboards as kb  # noqa: E402
from app.bot.handlers import setup as setup_handlers  # noqa: E402
from app.db import repo  # noqa: E402
from app.db.models import Feed, Source, Topic  # noqa: E402
from app.timeutil import add_time, compute_next_run, humanize_days, remove_time  # noqa: E402

SUPER = 514678162
TESTADMIN = 8156643264
GROUP = -1001234567890

failures: list[str] = []
sent: list[tuple[str, int, str]] = []
deleted: list[tuple[int, int]] = []
alerts: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(("  ✅ " if condition else "  ❌ ") + name + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(name)


class FakeSession(BaseSession):
    """Заглушка Telegram API: ничего не шлёт, всё записывает."""

    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    fail_thread: int | None = None  # топик, который «не найден»
    chat_admins: set[int] = {SUPER, TESTADMIN}  # админы чата глазами Telegram

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        payload = method.model_dump(exclude_none=True)
        if (
            name == "SendMessage"
            and self.fail_thread is not None
            and payload.get("message_thread_id") == self.fail_thread
        ):
            from aiogram.exceptions import TelegramBadRequest

            raise TelegramBadRequest(
                method=method, message="Bad Request: message thread not found"
            )
        if name in ("SendMessage", "EditMessageText"):
            sent.append((name, payload.get("chat_id"), payload.get("text", "")))
            return Message.model_construct(
                message_id=len(sent),
                date=datetime.now(timezone.utc),
                chat=Chat(id=payload.get("chat_id", 0), type="private"),
                text=payload.get("text", ""),
            )
        if name == "GetChatMember":
            user = TgUser(id=payload["user_id"], is_bot=False, first_name="U")
            if payload["user_id"] in self.chat_admins:
                return ChatMemberOwner(user=user, status="creator", is_anonymous=False)
            return ChatMemberMember(user=user, status="member")
        if name == "DeleteMessage":
            deleted.append((payload["chat_id"], payload["message_id"]))
            return True
        if name == "AnswerCallbackQuery":
            if payload.get("text"):
                alerts.append(payload["text"])
            return True
        if name == "GetChat":
            return Chat.model_construct(id=payload["chat_id"], type="channel", title="Канал")
        return True


def message_update(text, uid=SUPER, chat_id=None, chat_type="private", **kwargs):
    chat_id = uid if chat_id is None else chat_id
    return Update(
        update_id=len(sent) + 1000,
        message=Message.model_construct(
            message_id=len(sent) + 1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type, title=None if chat_type == "private" else "Группа"),
            from_user=TgUser(id=uid, is_bot=False, first_name="Тест", username="tester"),
            text=text,
            **kwargs,
        ),
    )


def callback_update(data, uid=SUPER):
    return Update(
        update_id=len(sent) + 2000,
        callback_query=CallbackQuery.model_construct(
            id="cb",
            from_user=TgUser(id=uid, is_bot=False, first_name="Тест", username="tester"),
            chat_instance="ci",
            data=data,
            message=Message.model_construct(
                message_id=1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=uid, type="private"),
                text="карточка",
            ),
        ),
    )


def test_schedule() -> None:
    print("\n🕓 Расписание")
    wed_08_msk = datetime(2026, 8, 19, 5, 0, tzinfo=timezone.utc)
    check(
        "ближайшее время сегодня",
        compute_next_run("09:00", "0,1,2,3,4,5,6", wed_08_msk).hour == 6,
    )
    check(
        "прошедшее время переносится на завтра",
        compute_next_run("07:00", "0,1,2,3,4,5,6", wed_08_msk).day == 20,
    )
    check(
        "выходные пропускаются",
        compute_next_run("09:00", "0,1,2,3,4", datetime(2026, 8, 22, 20, 0, tzinfo=timezone.utc)).day == 24,
    )
    check("добавление времени", add_time("09:00", "7:5") == "07:05,09:00")
    check("удаление времени", remove_time("09:00,18:00", "09:00") == "18:00")
    check("подпись дней", humanize_days("0,1,2,3,4") == "по будням")


async def test_classify() -> None:
    print("\n🧠 Классификация")
    topics = [
        Topic(id=1, slug="linux", title="Линукс", emoji="🐧", keywords=["linux", "ядр*"], owner_id=0),
        Topic(id=2, slug="ai", title="AI", emoji="🤖", keywords=["нейросет*", "llm"], owner_id=0),
    ]

    class Item:
        def __init__(self, title, body):
            self.title, self.body = title, body

    items = [Item("Вышло ядро Linux 7.3", "релиз ядра"), Item("Новая LLM", "нейросети везде")]

    async def fake_chain(system, user, schema):
        return (
            {"items": [
                {"i": 0, "topics": ["t1"], "summary": "Релиз ядра", "importance": 5},
                {"i": 1, "topics": ["t2", "t404"], "summary": "Новая модель", "importance": 4},
            ]},
            "codex_cli",
        )

    async def broken_chain(system, user, schema):
        raise ai.AIError("не отработал ни один ИИ-провайдер")

    original_complete = ai.complete_json
    original_available = ai.any_available
    await params.set_value("ai_enabled", True)
    ai.complete_json, ai.any_available = fake_chain, lambda: True
    classify.ai = ai
    verdicts = await classify.classify_batch(items, topics)
    check("ИИ: темы разобраны", [v.topic_ids for v in verdicts] == [[1], [2]])
    check("ИИ: неизвестный slug отброшен", verdicts[1].topic_ids == [2])
    check("ИИ: суть и важность", verdicts[0].summary == "Релиз ядра" and verdicts[0].importance == 5)

    ai.complete_json = broken_chain
    verdicts = await classify.classify_batch(items, topics)
    check("отказ цепочки → ключевые слова", [v.topic_ids for v in verdicts] == [[1], [2]])
    ai.complete_json, ai.any_available = original_complete, original_available
    await params.reset("ai_enabled")

    strict = ai.cli.strict_schema(classify.SCHEMA)
    check("схема приведена к strict",
          strict["additionalProperties"] is False and strict["required"] == ["items"])
    chain = [name for name, _ in ai.chain_status()]
    check("цепочка провайдеров читается из AI_CHAIN", chain == ["codex_cli", "api"], ", ".join(chain))

    hit = classify.match_by_keywords("He said nothing", "just aid and mermaid", topics)
    check("нет ложных срабатываний внутри слов", hit.topic_ids == [])


async def test_params() -> None:
    print("\n🎛 Параметры")
    check("значение по умолчанию", params.get_int("digest_period_hours") == 24)
    check("проверка диапазона", params.validate("digest_period_hours", "500")[1] is not None)
    await params.set_value("digest_period_hours", 12)
    await params.load()
    check("значение переживает перезагрузку", params.get_int("digest_period_hours") == 12)
    await params.reset("digest_period_hours")
    check("сброс к умолчанию", params.get_int("digest_period_hours") == 24)


def test_keyboards() -> None:
    print("\n⌨️ Клавиатуры")
    feed = Feed(id=1, chat_id=-100, chat_title="Канал", kind="chat", owner_id=1,
                times="09:00,18:00", days="0,1,2,3,4", enabled=True)
    topics = [Topic(id=1, slug="linux", title="Линукс", emoji="🐧", keywords=[], owner_id=0),
              Topic(id=2, slug="ai", title="AI", emoji="🤖", keywords=[], owner_id=5)]
    source = Source(id=1, kind="rss", url="https://example.com/rss", title="X", enabled=True)
    markups = [
        kb.main_menu(True), kb.place_picker(), kb.cancel_kb(),
        kb.news_topics_kb(topics, {1: 5, 2: 0}), kb.news_page_kb(1, 0, 3, "top"),
        kb.my_topics_kb(topics[1:], True), kb.confirm_topic_delete_kb(2), kb.request_kb(1),
        kb.feeds_list_kb([feed]), kb.feed_card_kb(feed), kb.feed_topics_kb(1, topics, {1}),
        kb.feed_times_kb(feed), kb.feed_days_kb(feed), kb.feed_period_kb(feed),
        kb.feed_items_kb(feed), kb.feed_language_kb(feed), kb.feed_thread_kb(feed),
        kb.feed_delete_kb(1),
        kb.admin_menu_kb(2, True),
        kb.admin_back_kb(), kb.admin_topics_kb(topics), kb.admin_topic_kb(topics[0]),
        kb.admin_topic_delete_kb(1), kb.admin_sources_kb([source]), kb.admin_source_kb(source),
        kb.admin_source_delete_kb(1), kb.admin_params_kb(), kb.param_kb("digest_period_hours"),
        kb.param_kb("ai_enabled"), kb.admin_feeds_kb([feed]),
    ]
    payloads = [
        button.callback_data or ""
        for markup in markups if hasattr(markup, "inline_keyboard")
        for row in markup.inline_keyboard for button in row
    ]
    check(f"собрано клавиатур: {len(markups)}", len(markups) == 30)
    check("callback_data влезает в 64 байта", max(len(p.encode()) for p in payloads) <= 64)


async def test_language() -> None:
    print("\n🌐 Язык саммари")
    from app import digest
    from app.db.models import Feed as FeedModel

    check("общий язык по умолчанию — русский", params.get_str("summary_language") == "русский")
    feed = FeedModel(id=1, chat_id=-100, kind="chat", owner_id=1, times="09:00",
                     days="0,1,2,3,4,5,6", enabled=True, language=None)
    check("площадка без своего языка берёт общий", digest.feed_language(feed) == "русский")
    feed.language = "английский"
    check("свой язык площадки перебивает общий", digest.feed_language(feed) == "английский")
    await params.set_value("ai_enabled", False)
    kept = await classify.translate(["Вышло ядро Linux"], "английский")
    check("ИИ выключен — перевод не ломает выпуск", kept == ["Вышло ядро Linux"])
    await params.reset("ai_enabled")
    check("язык попал в промпт разбора", "русский" in classify.system_prompt())


async def test_render() -> None:
    print("\n🖋 Вёрстка выпуска")
    from app import digest
    from app.db.models import NewsItem, Topic as TopicModel

    topic = TopicModel(id=7, slug="devops", title="Девопс", emoji="🛠")
    items = [
        NewsItem(id=1, title="Retries didn't make GitHub resilient",
                 url="https://example.com/a?x=1&y=2", source_title="DEV Community",
                 summary="Сбой GitHub растянулся почти на восемь часов."),
        NewsItem(id=2, title="Танец с NFS", url="https://example.com/b",
                 source_title="", summary=""),
    ]
    block = digest.Block(topic=topic, items=items, total=38)
    text = digest.render_block(block, True, overview="Сегодня в фокусе архитектурные ловушки")

    check("шапка темы с эмодзи", text.startswith("🛠 <b>Девопс</b>"))
    check("обзорная фраза под шапкой",
          "<b>Сегодня в фокусе архитектурные ловушки</b>" in text)
    check("каждая новость — цитата", text.count("<blockquote>") == 2)
    check("новости разделены пустой строкой", "</blockquote>\n\n<blockquote>" in text)
    check(
        "сначала описание, потом источник со ссылкой",
        '1. Сбой GitHub растянулся почти на восемь часов · '
        '<a href="https://example.com/a?x=1&amp;y=2">DEV Community</a>' in text,
    )
    check("без сути в дело идёт заголовок", "2. Танец с NFS · " in text)
    check("безымянный источник не остаётся без ссылки", ">источник</a>" in text)
    check("счётчик темы на месте", text.rstrip().endswith("└ Всего новостей: 38"))

    empty = digest.render_block(digest.Block(topic=topic, items=[], total=0), True)
    check("пустая тема не ломает вёрстку", "новых новостей нет" in empty)

    pages = digest.render([block] * 40, "Топ тем", "подпись {bot}", 24)
    check("длинный выпуск режется на сообщения", len(pages) > 1)
    check("страницы влезают в лимит Telegram", max(len(p) for p in pages) < 4096)
    check("подпись только в последнем сообщении",
          pages[-1].endswith("подпись " + settings_bot_username()) and
          all("подпись" not in p for p in pages[:-1]))

    await params.set_value("ai_enabled", False)
    blank = await classify.overview(["Девопс"], [["новость"]], "русский")
    check("ИИ выключен — выпуск идёт без обзорных фраз", blank == [""])
    await params.reset("ai_enabled")


def settings_bot_username() -> str:
    from app.config import settings

    return settings.bot_username


def test_topic_links() -> None:
    print("\n🧵 Топики форума")
    from app.bot.common import parse_topic_ref

    cases = {
        "https://t.me/c/3947918213/2": (-1003947918213, 2),
        "t.me/c/3947918213/2/15": (-1003947918213, 2),
        "https://t.me/mychat/5/9": (None, 5),
        "7": (None, 7),
        "просто текст": (None, None),
    }
    for text, expected in cases.items():
        check(f"разбор «{text[:34]}»", parse_topic_ref(text) == expected,
              str(parse_topic_ref(text)))


async def test_handlers() -> None:
    print("\n🤖 Сценарии в боте")
    session = FakeSession()
    bot = Bot(
        os.environ["BOT_TOKEN"],
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp = Dispatcher(storage=MemoryStorage())
    setup_handlers(dp)
    check(
        "обрабатываются нужные типы апдейтов",
        set(dp.resolve_used_update_types()) == {"message", "callback_query", "my_chat_member"},
    )

    async def feed_update(update) -> list[str]:
        before = len(sent)
        await dp.feed_update(bot, update)
        return [text for _, _, text in sent[before:]]

    out = await feed_update(message_update("/start"))
    check("/start отвечает приветствием", any("Печкин" in t for t in out))
    out = await feed_update(message_update("что-то не то"))
    check("неизвестный текст → подсказка", any("кнопками меню" in t for t in out))
    out = await feed_update(message_update("📰 Новости"))
    check("кнопка «Новости» работает", len(out) == 1)

    async with db.session() as s:
        pool = await repo.global_topics(s)
    out = await feed_update(callback_update(f"n:topic:{pool[0].id}:0:top"))
    check("открывается карточка темы", any("Линукс" in t for t in out))

    await feed_update(callback_update("ut:add:0"))
    await feed_update(message_update("Kubernetes"))
    out = await feed_update(message_update("kubernetes, k8s, helm"))
    async with db.session() as s:
        mine = await repo.user_topics(s, SUPER)
        pending = await repo.pending_requests(s)
    check("личная тема заведена", [t.title for t in mine] == ["Kubernetes"])
    check("заявка ушла админам", len(pending) == 1 and any("Заявка" in t for t in out))

    await feed_update(callback_update(f"rq:ok:{pending[0].id}"))
    async with db.session() as s:
        titles = [t.title for t in await repo.global_topics(s)]
        left = await repo.user_topics(s, SUPER)
    check("тема переехала в общий пул", "Kubernetes" in titles and not left)

    await feed_update(message_update("📬 Моя сводка"))
    async with db.session() as s:
        dm_feed = await repo.feed_for_chat(s, SUPER)
    check("личная сводка создана", dm_feed is not None and dm_feed.kind == "dm")
    await feed_update(callback_update(f"f|ttog|{dm_feed.id}|{pool[0].id}"))
    await feed_update(callback_update(f"f|tadd|{dm_feed.id}|18:00"))
    await feed_update(callback_update(f"f|dpreset|{dm_feed.id}|weekdays"))
    async with db.session() as s:
        dm_feed = await repo.get_feed(s, dm_feed.id)
        selected = await repo.feed_topic_ids(s, dm_feed.id)
    check("тема снята", pool[0].id not in selected)
    check("второе время добавлено", dm_feed.times == "09:00,18:00")
    check("дни — будни", dm_feed.days == "0,1,2,3,4")
    check("следующий выпуск пересчитан", dm_feed.next_run_at is not None)

    await feed_update(callback_update(f"f|setlang|{dm_feed.id}|английский"))
    async with db.session() as s:
        dm_feed = await repo.get_feed(s, dm_feed.id)
    check("язык площадки меняется из лички", dm_feed.language == "английский")
    await feed_update(callback_update(f"f|setlang|{dm_feed.id}|-"))
    async with db.session() as s:
        dm_feed = await repo.get_feed(s, dm_feed.id)
    check("язык возвращается к общему", dm_feed.language is None)

    out = await feed_update(
        message_update("", chat_shared=ChatShared(request_id=1, chat_id=-1009999, title="Мой канал"))
    )
    async with db.session() as s:
        place = await repo.feed_for_chat(s, -1009999)
    check("канал добавлен кнопкой выбора", place is not None and place.kind == "chat")

    before = len(sent)
    await feed_update(message_update("/setup", uid=TESTADMIN, chat_id=GROUP, chat_type="supergroup"))
    replies = sent[before:]
    async with db.session() as s:
        group_feed = await repo.feed_for_chat(s, GROUP)
    check("/setup в группе создаёт площадку", group_feed is not None)
    check("карточка ушла в личку, а не в чат",
          bool(replies) and all(chat == TESTADMIN for _, chat, _ in replies),
          f"адресаты: {[c for _, c, _ in replies]}")

    before = len(sent)
    await feed_update(message_update(
        "/setup", uid=TESTADMIN, chat_id=GROUP, chat_type="supergroup",
        message_thread_id=2, is_topic_message=True,
    ))
    replies = sent[before:]
    async with db.session() as s:
        group_feed = await repo.feed_for_chat(s, GROUP)
    check("/setup в топике привязывает топик", group_feed.thread_id == 2)
    check("про топик сказано в личке",
          any("топик" in text for _, chat, text in replies if chat == TESTADMIN))

    before = len(sent)
    await feed_update(message_update("/start", uid=TESTADMIN, chat_id=GROUP, chat_type="supergroup"))
    await feed_update(message_update("/help", uid=TESTADMIN, chat_id=GROUP, chat_type="supergroup"))
    await feed_update(message_update("просто болтовня", uid=TESTADMIN, chat_id=GROUP,
                                     chat_type="supergroup"))
    check("в чат бот ничего не пишет", len(sent) == before,
          f"написал {len(sent) - before} раз")

    before = len(sent)
    await feed_update(message_update("/id", uid=TESTADMIN, chat_id=GROUP, chat_type="supergroup",
                                     message_thread_id=2, is_topic_message=True))
    replies = sent[before:]
    check("/id отвечает в личку и знает топик",
          bool(replies) and all(chat == TESTADMIN for _, chat, _ in replies)
          and any("Топик" in text for _, _, text in replies))

    await feed_update(callback_update(f"f|threadclear|{group_feed.id}|", uid=TESTADMIN))
    async with db.session() as s:
        group_feed = await repo.feed_for_chat(s, GROUP)
    check("топик снимается кнопкой", group_feed.thread_id is None)

    # переезд обычной группы в супергруппу: id меняется, дубля быть не должно
    SUPER_ID = -1009876543210
    async with db.session() as s:
        await repo.mark_sent(s, group_feed.id, [1, 2, 3])
        moved = await repo.create_feed(s, chat_id=SUPER_ID, owner_id=TESTADMIN,
                                       kind="chat", chat_title="Форум", thread_id=7)
        await repo.mark_sent(s, moved.id, [3, 4])
        kept = await repo.move_feed_to_chat(s, group_feed.id, SUPER_ID)
        await s.commit()
        rows = await repo.feeds_for_chat(s, SUPER_ID)
        history = await repo.sent_ids(s, kept)
    check("после переезда площадка одна", len(rows) == 1, f"осталась {kept}")
    check("история отправок слита", history == {1, 2, 3, 4}, str(sorted(history)))
    check("топик новой площадки сохранён", rows[0].thread_id == 7)

    out = await feed_update(message_update("⚙️ Админка"))
    check("админка открывается супер-админом", any("Админка" in t for t in out))
    await feed_update(callback_update("pr:edit:items_per_topic"))
    await feed_update(message_update("5"))
    check("параметр изменён из бота", params.get_int("items_per_topic") == 5)
    await params.reset("items_per_topic")

    out = await feed_update(callback_update("a:admins:0:0"))
    check("супер-админы перечислены из .env",
          any("SUPER_ADMIN_IDS" in text and str(SUPER) in text for text in out))

    out = await feed_update(message_update("/sources"))
    check("/sources открывает список источников", any("Источники" in t for t in out))
    out = await feed_update(message_update("/addsource"))
    check("/addsource без адреса просит адрес", any("адрес источника" in t for t in out))
    await feed_update(message_update("✖️ Отмена"))
    out = await feed_update(message_update("/sources", uid=999))
    check("посторонний источники не трогает", any("супер-админам" in t for t in out))

    out = await feed_update(message_update("ℹ️ Помощь"))
    check("в справке админа есть /addsource", any("/addsource" in t for t in out))

    out = await feed_update(message_update("⚙️ Админка", uid=999))
    check("посторонний в админку не попадает", any("супер-админам" in t for t in out))
    out = await feed_update(message_update("⚙️ Админка", uid=TESTADMIN))
    check("админ чата в админку бота не попадает", any("супер-админам" in t for t in out))

    # --- права на площадку: распоряжается тот, кто подключил бота ---
    # площадку группы увёл тест переезда — подключаем заново от имени TESTADMIN
    await feed_update(message_update("/setup", uid=TESTADMIN, chat_id=GROUP,
                                     chat_type="supergroup"))
    async with db.session() as s:
        group_feed = await repo.feed_for_chat(s, GROUP)
    alerts.clear()
    before = len(sent)
    await feed_update(callback_update(f"f|open|{group_feed.id}|", uid=TESTADMIN))
    check("владелец площадки её открывает", len(sent) > before)

    alerts.clear()
    before = len(sent)
    await feed_update(callback_update(f"f|toggle|{group_feed.id}|", uid=999))
    check("посторонний площадку не трогает",
          len(sent) == before and any("распоряжается" in a for a in alerts),
          "; ".join(alerts)[:80])

    before = len(sent)
    await feed_update(callback_update(f"f|open|{group_feed.id}|", uid=SUPER))
    check("супер-админ распоряжается любой площадкой", len(sent) > before)

    # --- /setup от неадмина: ни ответа в чат, ни следа от команды ---
    deleted.clear()
    before = len(sent)
    await feed_update(message_update("/setup", uid=999, chat_id=GROUP, chat_type="supergroup"))
    replies = sent[before:]
    check("на /setup от неадмина в чат ничего не уходит",
          all(chat != GROUP for _, chat, _ in replies),
          f"адресаты: {[c for _, c, _ in replies]}")
    check("сообщение неадмина стирается", any(chat == GROUP for chat, _ in deleted))
    check("отказ объясняется в личке",
          any(chat == 999 and "администратор чата" in text for _, chat, text in replies))

    # --- /setup от другого админа чата: настройки остаются у владельца ---
    OTHER_ADMIN = 777
    session.chat_admins.add(OTHER_ADMIN)
    before = len(sent)
    await feed_update(message_update("/setup", uid=OTHER_ADMIN, chat_id=GROUP,
                                     chat_type="supergroup", message_thread_id=5,
                                     is_topic_message=True))
    replies = sent[before:]
    async with db.session() as s:
        group_feed = await repo.feed_for_chat(s, GROUP)
    check("чужой админ не перенастраивает площадку", group_feed.thread_id != 5)
    check("ему в личке сказано, к кому идти",
          any(chat == OTHER_ADMIN and "подключил" in text for _, chat, text in replies))
    session.chat_admins.discard(OTHER_ADMIN)
    await test_publish_to_topic(bot, session)
    await bot.session.close()


async def test_publish_to_topic(bot, session) -> None:
    print("\n📮 Публикация в топик")
    from datetime import datetime, timezone

    from app import digest
    from app.db.models import NewsItem, NewsTopic

    async with db.session() as s:
        pool = await repo.global_topics(s)
        topic_id = pool[0].id
        for n in range(2):
            item = await repo.add_item(s, NewsItem(
                source_title="Тест", url=f"https://example.com/{n}",
                url_hash=f"hash{n}", title_hash=f"th{n}", title=f"Новость {n}",
                body="текст", summary="суть", importance=5,
                published_at=datetime.now(timezone.utc), classified=True,
            ))
            s.add(NewsTopic(news_id=item.id, topic_id=topic_id))
        feed = await repo.create_feed(s, chat_id=GROUP, owner_id=SUPER, kind="chat",
                                      chat_title="Форум", topic_ids=[topic_id],
                                      thread_id=42)
        await s.commit()
        feed_id = feed.id

    before = len(sent)
    count = await digest.publish(bot, feed_id)
    check("выпуск ушёл в топик", count == 2 and len(sent) > before)

    # топик исчез: выпуск всё равно должен дойти, привязка — сняться
    async with db.session() as s:
        row = await repo.get_feed(s, feed_id)
        row.thread_id = 999
        await repo.prune_sent(s, datetime.now(timezone.utc))
        await s.commit()
    session.fail_thread = 999
    before = len(sent)
    count = await digest.publish(bot, feed_id)
    session.fail_thread = None
    async with db.session() as s:
        row = await repo.get_feed(s, feed_id)
    check("пропавший топик не отменяет выпуск", count == 2 and len(sent) > before)
    check("привязка к топику снята", row.thread_id is None)
    check("владельца предупредили", any("Топик" in text for _, _, text in sent[before:]))
    async with db.session() as s:
        await repo.delete_feed(s, feed_id)
        await s.commit()


async def main() -> int:
    await db.init(os.environ["DATABASE_URL"])
    await params.load()
    await seed.run()

    async with db.session() as s:
        pool = await repo.global_topics(s)
        sources = await repo.sources(s)
        test_feed = await repo.feed_for_chat(s, 5175655332)
    print("\n🌱 Стартовые данные")
    check("темы общего пула заведены", len(pool) == 5, ", ".join(t.title for t in pool))
    check("источники заведены", len(sources) >= 10, f"{len(sources)} шт.")
    check(
        "тестовая площадка создана",
        test_feed is not None and test_feed.owner_id == TESTADMIN,
        f"chat_id={test_feed.chat_id if test_feed else '—'}",
    )

    test_schedule()
    await test_classify()
    await test_params()
    test_keyboards()
    test_topic_links()
    await test_language()
    await test_render()
    await test_handlers()

    print("\n" + ("💥 Провалено: " + ", ".join(failures) if failures else "✅ Все проверки пройдены"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
