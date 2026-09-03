"""Офлайн-проверка без сети и без Telegram.

Прогоняет расписания, разбор ответа ИИ, параметры, клавиатуры и основные
сценарии хендлеров через Dispatcher с поддельной сессией Telegram.

    python tests/check_offline.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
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
from app.db.models import Feed, Source, Tag, Topic  # noqa: E402
from app.timeutil import add_time, compute_next_run, humanize_days, remove_time  # noqa: E402

SUPER = 514678162
TESTADMIN = 8156643264
GROUP = -1001234567890

failures: list[str] = []
sent: list[tuple[str, int, str]] = []
deleted: list[tuple[int, int]] = []
threads: list[int | None] = []
alerts: list[str] = []
# подписи кнопок каждого отправленного сообщения — индексы совпадают с sent
buttons: list[list[str]] = []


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
    fail_expandable: bool = False  # сервер на Bot API < 7.4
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
        if (
            name == "SendMessage"
            and self.fail_expandable
            and "<blockquote expandable>" in payload.get("text", "")
        ):
            from aiogram.exceptions import TelegramBadRequest

            raise TelegramBadRequest(
                method=method,
                message="Bad Request: can't parse entities: Unsupported start tag",
            )
        if name in ("SendMessage", "EditMessageText"):
            threads.append(payload.get("message_thread_id"))
            markup = payload.get("reply_markup") or {}
            buttons.append([
                b.get("text", "")
                for row in markup.get("inline_keyboard") or []
                for b in row
            ])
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


# Роутеры цепляются к диспетчеру ровно один раз, поэтому бот и диспетчер в
# проверке общие: второй Dispatcher уронил бы «Router is already attached».
_bot: Bot | None = None
_dp: Dispatcher | None = None
_session = FakeSession()


def bot_and_dp() -> tuple[Bot, Dispatcher, FakeSession]:
    global _bot, _dp
    if _dp is None:
        _bot = Bot(
            os.environ["BOT_TOKEN"],
            session=_session,
            default=DefaultBotProperties(
                parse_mode=ParseMode.HTML, link_preview_is_disabled=True
            ),
        )
        _dp = Dispatcher(storage=MemoryStorage())
        setup_handlers(_dp)
    return _bot, _dp, _session


async def feed_update(update) -> list[str]:
    """Прогоняет апдейт через бота и отдаёт всё, что он на это написал."""
    bot, dp, _ = bot_and_dp()
    before = len(sent)
    await dp.feed_update(bot, update)
    return [text for _, _, text in sent[before:]]


async def feed_buttons(update) -> list[str]:
    """Подписи кнопок, которые бот показал в ответ на апдейт."""
    before = len(sent)
    await feed_update(update)
    return [text for row in buttons[before:] for text in row]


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
    dm = Feed(id=2, chat_id=7, chat_title="Личная сводка", kind="dm", owner_id=7,
              times="09:00", days="0,1,2,3,4,5,6", enabled=True)
    # длинный slug — проверка, что в callback_data едет id, а не название
    tag_list = [
        Tag(id=1, slug="kubernetes", title="Kubernetes", kind="tech", uses=12),
        Tag(id=2, slug="infrastructure-as-code" * 2, title="Infrastructure as Code" * 2,
            kind="method", uses=3),
    ]
    ctx = kb.FltCb(action="open", topic_id=99, page=3, mode="top", view="topic")
    markups = [
        kb.main_menu(True), kb.place_picker(), kb.cancel_kb(),
        kb.news_topics_kb(topics, {1: 5, 2: 0}, 2),
        kb.news_page_kb(1, 0, 3, "top", quick=tag_list),
        kb.hide_kb(tag_list, [source], {1}, set(), ctx),
        kb.my_filters_kb(tag_list, [source]),
        kb.tags_browse_kb(tag_list, 0, 2, {1}), kb.tag_news_kb(1, 0, 2, True),
        kb.sources_kb([source], {1}, 0, 2, True, 1), kb.source_request_kb(1),
        kb.back_to_sources_kb(),
        kb.my_topics_kb(topics[1:], True), kb.confirm_topic_delete_kb(2), kb.request_kb(1),
        kb.feeds_list_kb([feed]), kb.feed_card_kb(feed), kb.feed_card_kb(dm),
        kb.feed_topics_kb(1, topics, {1}),
        kb.feed_times_kb(feed), kb.feed_days_kb(feed), kb.feed_period_kb(feed),
        kb.feed_items_kb(feed), kb.feed_language_kb(feed), kb.feed_thread_kb(feed),
        kb.feed_delete_kb(1), kb.feed_filters_kb(feed, 2, 1),
        kb.feed_tags_kb(1, tag_list, {1}, {2}, 0, 2),
        kb.feed_sources_kb(1, [source], {1}, 0, 2),
        kb.admin_menu_kb(2, True),
        kb.admin_back_kb(), kb.admin_topics_kb(topics), kb.admin_topic_kb(topics[0]),
        kb.admin_topic_delete_kb(1), kb.admin_sources_kb([source]), kb.admin_source_kb(source),
        kb.admin_source_delete_kb(1), kb.admin_params_kb(), kb.param_kb("digest_period_hours"),
        kb.param_kb("ai_enabled"), kb.admin_feeds_kb([feed]),
        kb.admin_tags_kb(tag_list, 0, 2), kb.admin_tag_kb(tag_list[0], 0),
    ]
    payloads = [
        button.callback_data or ""
        for markup in markups if hasattr(markup, "inline_keyboard")
        for row in markup.inline_keyboard for button in row
    ]
    widest = max(payloads, key=lambda p: len(p.encode()))
    check(f"собрано клавиатур: {len(markups)}", len(markups) == 43)
    check("callback_data влезает в 64 байта",
          len(widest.encode()) <= 64, f"самый длинный: {widest}")
    buttons = [
        len(markup.inline_keyboard) and sum(len(r) for r in markup.inline_keyboard)
        for markup in markups if hasattr(markup, "inline_keyboard")
    ]
    check("кнопок на клавиатуре не больше сотни", max(buttons) <= 100, f"{max(buttons)}")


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
                 summary="Сбой GitHub растянулся почти на восемь часов, потому что "
                         "агрессивные повторы запросов перегрузили инфраструктуру."),
        NewsItem(id=2, title="A Symlink Swap Is Not a Zero-Downtime Deploy",
                 url="https://example.com/b", source_title="DEV Community",
                 summary="Автор показывает, почему атомарная смена симлинка не "
                         "устраняет ошибки 502 при перезапуске приложения."),
        NewsItem(id=3, title="Танец с NFS", url="https://example.com/c",
                 source_title="", summary=""),
    ]
    block = digest.Block(topic=topic, items=items, total=38)
    text = digest.render_block(block, True, overview="Сегодня в фокусе архитектурные ловушки")

    check("шапка темы с эмодзи", text.startswith("🛠 <b>Девопс</b>"))
    check("обзорная фраза под шапкой курсивом",
          "<i>Сегодня в фокусе архитектурные ловушки</i>" in text)
    check("каждая новость — своя цитата", text.count("<blockquote>") == 3)
    check("новости разделены пустой строкой", "</blockquote>\n\n<blockquote>" in text)
    check(
        "сначала описание, потом источник со ссылкой",
        '1. Сбой GitHub растянулся почти на восемь часов, потому что агрессивные '
        'повторы запросов перегрузили инфраструктуру · '
        '<a href="https://example.com/a?x=1&amp;y=2">DEV Community</a>' in text,
    )
    check("без сути в дело идёт заголовок", "3. Танец с NFS · " in text)
    check("безымянный источник не остаётся без ссылки", ">источник</a>" in text)
    check("счётчик показывает, сколько скрыто",
          text.rstrip().endswith("└ Показано 3 из 38"))

    folded = digest.render_block(block, True, collapse=True)
    check("свёрнутый раздел — одна раскрывающаяся цитата",
          folded.count("<blockquote") == 1 and digest.EXPANDABLE in folded)
    check("вложенных цитат не бывает", "<blockquote" not in folded[
        folded.index(digest.EXPANDABLE) + len(digest.EXPANDABLE):folded.index("</blockquote>")])
    check("внутри свёрнутой цитаты новости разделены пустой строкой",
          "инфраструктуру · " in folded and "\n\n3. Танец с NFS" in folded)
    check("ссылка и счётчик не теряются при свёртке",
          '<a href="https://example.com/c">' in folded
          and folded.rstrip().endswith("└ Показано 3 из 38"))
    check("цитата открывается вплотную к тексту",
          digest.EXPANDABLE + "1." in folded)

    check("тег свёртки — голое слово, как в Bot API 7.4",
          digest.EXPANDABLE == "<blockquote expandable>")

    # пороги свёртки проверяем поодиночке: иначе любой из них можно снять и
    # никто не заметит — второй прикроет
    big = NewsItem(id=80, title="Большая новость", url="https://example.com/z",
                   source_title="Информационная безопасность и всё такое",
                   summary="Очень подробное описание новости, которое само по себе "
                           "длиннее порога сворачивания и занимает несколько строк "
                           "на экране телефона, но остаётся единственным пунктом "
                           "своего раздела и потому прятать его не за чем совсем.")
    one_long = digest.Block(topic=topic, items=[big], total=1)
    check("длинную, но одну новость не сворачиваем",
          digest._page_size(digest._item_line(1, big, True, None)) >= digest.COLLAPSE_MIN_CHARS
          and digest.EXPANDABLE not in digest.render_block(one_long, True, collapse=True))
    tiny = [NewsItem(id=90 + n, title="Вышел Go 1.27", url=f"https://e.com/{n}",
                     source_title="Хабр", summary="") for n in range(3)]
    short_block = digest.Block(topic=topic, items=tiny, total=3)
    body = digest.render_block(short_block, True, collapse=True)
    check("три коротких новости сворачивать не за чем",
          digest._page_size("\n\n".join(
              digest._item_line(n, i, True, None) for n, i in enumerate(tiny, 1)
          )) < digest.COLLAPSE_MIN_CHARS and digest.EXPANDABLE not in body)

    poison = NewsItem(id=99, title="<b>Взлом</b> & Co",
                      url="https://e.com/?a=1&b=<2>", source_title="Q&A <i>Weekly</i>",
                      summary="Утечка <script>alert(1)</script> & прочее")
    dirty = digest.render_block(
        digest.Block(topic=TopicModel(id=8, slug="x", title="AI & <ML>", emoji="🤖<"),
                     items=[poison], total=1),
        True, overview="Обзор <b>дня</b> & ночи")
    check("суть новости экранируется",
          "Утечка &lt;script&gt;alert(1)&lt;/script&gt; &amp; прочее" in dirty)
    check("название источника экранируется", "Q&amp;A &lt;i&gt;Weekly&lt;/i&gt;" in dirty)
    check("тема и её эмодзи экранируются",
          "🤖&lt; <b>AI &amp; &lt;ML&gt;</b>" in dirty)
    check("обзорная фраза раздела экранируется",
          "<i>Обзор &lt;b&gt;дня&lt;/b&gt; &amp; ночи</i>" in dirty)
    check("адрес новости экранируется", 'href="https://e.com/?a=1&amp;b=&lt;2&gt;"' in dirty)
    check("чужой текст не приносит своей разметки",
          _tags(dirty) == {"b", "/b", "i", "/i", "a", "/a", "blockquote", "/blockquote"})

    poisoned_page = digest.render(
        [digest.Block(topic=topic, items=[poison], total=1)],
        "Топ <тем>", "", 24, day_overview="День <b>шумный</b> & длинный",
        overviews={7: "Раздел <i>дня</i>"},
    )[0]
    check("саммари дня экранируется",
          "💡 <b>День &lt;b&gt;шумный&lt;/b&gt; &amp; длинный</b>" in poisoned_page)

    empty = digest.render_block(digest.Block(topic=topic, items=[], total=0), True)
    check("пустая тема не ломает вёрстку",
          "новых новостей нет" in empty and "blockquote" not in empty)

    pages = digest.render([block] * 40, "Топ тем", "подпись {bot}", 24,
                          day_overview="День тихий", collapse=True)
    check("длинный выпуск режется на сообщения", len(pages) > 1)
    # меряем страницы независимо от digest: если бюджет снова начнут считать по
    # html-строке, число страниц изменится, и это должно быть видно
    sizes = [visible_len(p) for p in pages]
    check("страницы влезают в лимит Telegram", max(sizes) < 4096, f"максимум {max(sizes)}")
    check("страницы набираются под бюджет, а не дробятся зря",
          min(sizes[:-1]) > digest.PAGE_LIMIT * 0.8, f"минимум {min(sizes[:-1])}")
    check("разметки на странице меньше сотни сущностей",
          max(p.count("<a href") + p.count("<blockquote") for p in pages) < 100)
    tight = digest.render([block] * 40, "Топ тем", "П" * 900 + " {bot}", 24,
                          day_overview="День тихий", collapse=True)
    check("длинная подпись не выталкивает выпуск за лимит",
          max(visible_len(p) for p in tight) < 4096,
          f"максимум {max(visible_len(p) for p in tight)}")
    # страховка на случай, когда раздел сам по себе больше бюджета страницы:
    # подпись обязана уехать отдельным сообщением, а не вытолкнуть выпуск за 4096
    fat = digest.Block(topic=topic, items=[big] * 14, total=99)
    huge = digest.render([fat], "Топ тем", "П" * 900 + " {bot}", 24)
    check("подпись не влезла — уходит отдельным сообщением",
          len(huge) == 2 and huge[-1].startswith("П") and "📰" not in huge[-1])
    check("ни одна страница не выходит за лимит",
          max(visible_len(p) for p in huge) < 4096,
          f"максимум {max(visible_len(p) for p in huge)}")

    two = digest.render([block, block], "Топ тем", "", 24)[0]
    check("граница раздела шире границы новости",
          two.count("\n\n\n🛠") == 2 and "\n\n\n\n" not in two)
    check("саммари дня — только в первом сообщении",
          sum("💡" in p for p in pages) == 1)
    check("подпись только в последнем сообщении",
          pages[-1].endswith("подпись " + settings_bot_username()) and
          all("подпись" not in p for p in pages[:-1]))
    check("цитаты не рвутся между сообщениями",
          all(p.count("<blockquote") == p.count("</blockquote>") for p in pages))

    danger = digest.render([], "Топ <тем>", "подпись <b>жирная</b> {bot}", 24)
    check("шапка и подпись экранируются",
          "&lt;тем&gt;" in danger[0] and "&lt;b&gt;" in danger[0])

    # теги в выпуске: строка под новостью добавляет разметку, и её надо
    # учитывать в бюджете страницы, а имя тега приходит от ИИ — значит, чужое
    marks = {item.id: [Tag(id=1, slug="k8s", title="Kubernetes", kind="tech"),
                       Tag(id=2, slug="x", title="<b>жирный</b>", kind="tech")]
             for item in block.items}
    tagged = digest.render_block(block, True, tags=marks)
    check("теги показываются строкой под новостью", "Kubernetes" in tagged)
    check("имя тега экранируется", "&lt;b&gt;" in tagged and "<b>жирный" not in tagged)
    with_tags = digest.render([block] * 40, "Топ тем", "", 24, collapse=True, tags=marks)
    check("с тегами страницы всё равно влезают в лимит",
          max(visible_len(p) for p in with_tags) < 4096,
          f"максимум {max(visible_len(p) for p in with_tags)}")
    check("с тегами разметки на странице меньше сотни сущностей",
          max(digest._entities(p) for p in with_tags) < 100,
          f"максимум {max(digest._entities(p) for p in with_tags)}")

    await params.set_value("ai_enabled", False)
    day, blank = await classify.overview(["Девопс"], [["новость"]], "русский")
    check("ИИ выключен — выпуск идёт без обзорных фраз", day == "" and blank == [""])
    await params.reset("ai_enabled")
    await test_overview_ai()


async def test_overview_ai() -> None:
    """Разбор ответа ИИ: день и разделы читаются независимо друг от друга."""
    from app import ai

    calls: list[tuple[str, str]] = []
    answer: dict = {}

    async def fake_chain(system, user, schema):
        calls.append((system, user))
        return answer, "codex_cli"

    original_complete, original_available = ai.complete_json, ai.any_available
    ai.complete_json, ai.any_available = fake_chain, lambda: True
    await params.set_value("ai_enabled", True)
    try:
        answer = {"day": "День тихий", "items": [{"i": 1, "text": "Про девопс"},
                                                 {"i": 0, "text": "Про линукс"}]}
        day, phrases = await classify.overview(["Линукс", "Девопс"],
                                               [["а"], ["б"]], "русский")
        check("день и разделы приходят одним запросом",
              len(calls) == 1 and day == "День тихий"
              and phrases == ["Про линукс", "Про девопс"])
        check("язык площадки попал в запрос", "русский" in calls[0][1])

        answer = {"items": [{"i": 0, "text": "Про линукс"}]}
        day, phrases = await classify.overview(["Линукс"], [["а"]], "русский")
        check("нет саммари дня — разделы всё равно на месте",
              day == "" and phrases == ["Про линукс"])

        answer = {"day": "День шумный", "items": "мусор"}
        day, phrases = await classify.overview(["Линукс"], [["а"]], "русский")
        check("мусор в разделах не отменяет саммари дня",
              day == "День шумный" and phrases == [""])

        answer = {"day": "Д" * 400, "items": []}
        day, _ = await classify.overview(["Линукс"], [["а"]], "русский")
        from app import digest as _d

        check("слишком длинное саммари дня обрезается",
              0 < len(day) <= _d.DAY_OVERVIEW_LIMIT, f"{len(day)} символов")

        answer = {"day": None, "items": [{"i": 9, "text": "мимо"},
                                         {"i": "x", "text": "мимо"}]}
        day, phrases = await classify.overview(["Линукс"], [["а"]], "русский")
        check("кривые номера разделов не роняют выпуск",
              day == "" and phrases == [""])

        async def broken(system, user, schema):
            raise ai.AIError("провайдеры недоступны")

        ai.complete_json = broken
        day, phrases = await classify.overview(["Линукс"], [["а"]], "русский")
        check("отказ ИИ — выпуск без фраз, но не поломка",
              day == "" and phrases == [""])
        # обзорные фразы берутся готовыми из таблицы саммари: публикация к ИИ
        # за ними больше не ходит, сколько бы площадок ни выпускалось
        from app import digest as _d
        from app.db.models import DAY_SUMMARY
        from app.db.models import Feed as _Feed, NewsItem as _Item

        ai.complete_json = fake_chain
        async with db.session() as s:
            pool = await repo.global_topics(s)
            for t in pool:
                await repo.drop_summaries(s, t.id)
            await repo.save_summary(s, pool[0].id, "русский", "Раздел про линукс", 3, 24)
            await repo.save_summary(s, DAY_SUMMARY, "русский", "День спокойный", 1, 24)
            await s.commit()
        feed = _Feed(id=1, chat_id=-100, kind="chat", owner_id=1, times="09:00",
                     days="0,1,2,3,4,5,6", enabled=True)
        block = _d.Block(topic=pool[0],
                         items=[_Item(id=1, title="Т", url="https://e.com",
                                      source_title="Хабр", summary="суть")],
                         total=1)
        table = []
        for day_on in (True, False):
            for topic_on in (True, False):
                await params.set_value("digest_show_day_overview", day_on)
                await params.set_value("digest_show_overview", topic_on)
                calls.clear()
                got_day, got_topics = await _d._overviews(feed, [block])
                table.append((day_on, topic_on, bool(got_day), bool(got_topics), len(calls)))
        await params.reset("digest_show_day_overview")
        await params.reset("digest_show_overview")
        check("флаги обзоров управляют выпуском по отдельности",
              table == [(True, True, True, True, 0), (True, False, True, False, 0),
                        (False, True, False, True, 0), (False, False, False, False, 0)],
              str(table))
        check("за обзорами публикация в ИИ не ходит",
              all(row[4] == 0 for row in table))

        # площадка показывает не все общие темы — фразы дня не будет: она про
        # весь поток новостей, а тут показан только его кусок
        async with db.session() as s:
            await repo.save_summary(s, pool[1].id, "русский", "Раздел про девопс", 2, 24)
            await s.commit()
        await params.set_value("digest_show_day_overview", True)
        narrow_day, narrow_topics = await _d._overviews(feed, [block])
        await params.reset("digest_show_day_overview")
        check("узкой площадке фразу дня не показываем",
              narrow_day == "" and bool(narrow_topics))

        # саммари в базе нет — выпуск идёт без фраз и всё равно не зовёт ИИ
        async with db.session() as s:
            await repo.drop_summaries(s)
            await s.commit()
        calls.clear()
        no_day, no_topics = await _d._overviews(feed, [block])
        check("саммари нет — выпуск без фраз и без запроса к ИИ",
              no_day == "" and no_topics == {} and not calls)
    finally:
        ai.complete_json, ai.any_available = original_complete, original_available
        await params.reset("ai_enabled")


def visible_len(page: str) -> int:
    """Сколько символов увидит Telegram: без тегов, в UTF-16."""
    import html as _html
    import re as _re

    plain = _html.unescape(_re.sub(r"<[^>]+>", "", page))
    return len(plain.encode("utf-16-le")) // 2


def _tags(page: str) -> set[str]:
    import re as _re

    return {t.split()[0] for t in _re.findall(r"<(/?[^>]+)>", page)}


def settings_bot_username() -> str:
    from app.config import settings

    return settings.bot_username


def test_source_refs() -> None:
    """Разбор адресов источника: ссылка на канал, @имя, лента, пачка."""
    print("\n🔗 Разбор адресов источника")
    from app.sources import parse_ref, split_refs
    from app.sources.telegram import normalize

    check("ссылка на канал даёт имя", normalize("https://t.me/linkmeup_podcast")
          == "linkmeup_podcast")
    check("веб-превью канала — тот же канал", normalize("t.me/s/IT_Portal")
          == "it_portal")
    check("ссылка на пост — всё равно канал",
          normalize("https://telegram.me/durov/1234") == "durov")
    check("@упоминание и голое имя", normalize("@Durov") == "durov"
          and normalize("durov") == "durov")
    check("tg://resolve тоже понимается",
          normalize("tg://resolve?domain=Rublev_YouTube") == "rublev_youtube")
    check("приглашение в закрытый чат — не канал",
          normalize("https://t.me/+AbCdEf") == ""
          and normalize("https://t.me/joinchat/AbCdEf") == "")
    check("внутренний id t.me/c — не канал", normalize("https://t.me/c/123/4") == "")
    check("чужая ссылка не притворяется каналом",
          normalize("https://habr.com/ru/rss/articles/") == "")

    check("ссылка на канал не уезжает в разбор RSS",
          parse_ref("https://t.me/team_43tech") == ("tg", "team_43tech"))
    feed = "https://example.com/feed.xml"
    check("лента остаётся лентой", parse_ref(feed) == ("rss", feed))
    check("адрес без схемы дополняется",
          parse_ref("example.com/feed.xml") == ("rss", feed))
    check("закрытый чат не идёт ни в ленты, ни в каналы",
          parse_ref("https://t.me/+AbCdEf") is None)
    check("непохожее на адрес отбрасывается", parse_ref("привет всем") is None)

    refs = split_refs(
        "https://t.me/linkmeup_podcast\nhttps://t.me/team_43tech\n"
        "https://t.me/linkmeup_podcast, @durov; (example.com/feed.xml)"
    )
    check("пачка разбирается по строкам и запятым, без повторов",
          refs == ["https://t.me/linkmeup_podcast", "https://t.me/team_43tech",
                   "@durov", "example.com/feed.xml"], ", ".join(refs))
    check("пустое сообщение — пустая пачка", split_refs("   ") == [])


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
    bot, dp, session = bot_and_dp()
    check(
        "обрабатываются нужные типы апдейтов",
        set(dp.resolve_used_update_types()) == {"message", "callback_query", "my_chat_member"},
    )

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

    out = await feed_update(message_update("/allsources"))
    check("/allsources открывает список источников", any("Источники" in t for t in out))
    btns = await feed_buttons(message_update("/allsources"))
    # источники заводятся пачкой, и на сотне кнопок Telegram отказался бы
    # рисовать клавиатуру целиком — список обязан листаться
    check("список источников админки листается",
          any("/" in b and b.replace("/", "").isdigit() for b in btns),
          ", ".join(btns))
    check("на странице админки не больше PAGE_ADMIN_SOURCES лент",
          sum(1 for b in btns if b[:1] in ("✅", "⏸", "⚠")) <= kb.PAGE_ADMIN_SOURCES,
          ", ".join(btns))
    out = await feed_update(message_update("/addsource"))
    check("/addsource без адреса просит адрес", any("адрес источника" in t for t in out))
    await feed_update(message_update("✖️ Отмена"))

    from app import sources as source_probe

    async def fake_probe(raw, strict=False):
        if "bad" in raw:
            return None
        name = raw.rsplit("/", 1)[-1].lower()
        return ("tg", name, f"Канал {name}", 10)

    original = source_probe.probe
    source_probe.probe = fake_probe
    try:
        out = await feed_update(message_update(
            "/addsource https://t.me/One_Chan\nhttps://t.me/two_chan\n"
            "https://t.me/One_Chan\nhttps://t.me/bad_chan"
        ))
    finally:
        source_probe.probe = original
    async with db.session() as s:
        added = [
            r for r in await repo.sources(s) if r.url in ("one_chan", "two_chan")
        ]
    check("пачка каналов заводится одним сообщением", len(added) == 2,
          ", ".join(f"{r.kind}:{r.url}" for r in added))
    check("отчёт по пачке считает и негодные адреса",
          any("Добавлено источников: 2" in t and "Не подошли: 1" in t for t in out),
          " | ".join(out))
    async with db.session() as s:
        for row in added:
            await repo.delete_source(s, row.id)
        await s.commit()
    out = await feed_update(message_update("/allsources", uid=999))
    check("посторонний список бота не трогает", any("супер-админам" in t for t in out))
    out = await feed_update(message_update("/sources", uid=999))
    check("а свой список источников открыт всем",
          any("Выключенный источник" in t for t in out))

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


async def test_publish_to_topic(bot, session) -> None:
    print("\n📮 Публикация в топик")
    from datetime import datetime, timezone

    from app import digest
    from app.db.models import NewsItem, NewsTopic

    item_ids: list[int] = []
    async with db.session() as s:
        pool = await repo.global_topics(s)
        topic_id = pool[0].id
        for n in range(2):
            item = await repo.add_item(s, NewsItem(
                source_title="Тест", url=f"https://example.com/{n}",
                url_hash=f"hash{n}", title_hash=f"th{n}", title=f"Новость {n}",
                body="текст", importance=5,
                summary="Суть новости номер %s: подробное описание длиннее порога "
                        "сворачивания, чтобы раздел было что прятать под кнопку" % n,
                published_at=datetime.now(timezone.utc), classified=True,
            ))
            s.add(NewsTopic(news_id=item.id, topic_id=topic_id))
            item_ids.append(item.id)
        feed = await repo.create_feed(s, chat_id=GROUP, owner_id=SUPER, kind="chat",
                                      chat_title="Форум", topic_ids=[topic_id],
                                      thread_id=42)
        await s.commit()
        feed_id = feed.id

    before = len(sent)
    count = await digest.publish(bot, feed_id)
    check("выпуск ушёл в топик", count == 2 and len(sent) > before)
    page = sent[before][2]
    check("в топик уходит новая вёрстка",
          page.startswith("📰 <b>") and "<blockquote" in page
          and "└ Показано 2 из" in page,
          page[:60])
    check("выпуск свёрнут, как велит параметр",
          params.get_bool("digest_collapse_quotes")
          and "<blockquote expandable>" in page and "Суть новости номер 0" in page)

    # тот же выпуск с выключенным сворачиванием — каждая новость своей цитатой
    async with db.session() as s:
        await repo.prune_sent(s, datetime.now(timezone.utc))
        await s.commit()
    await params.set_value("digest_collapse_quotes", False)
    before = len(sent)
    await digest.publish(bot, feed_id)
    flat = sent[before][2]
    await params.reset("digest_collapse_quotes")
    check("параметр сворачивания правда читается из настроек",
          "<blockquote expandable>" not in flat and flat.count("<blockquote>") == 2)

    # «Показано N из M» обещает, что за кнопкой ещё M−N новостей: значит, M не
    # должен считать то, что уже ушло в эту площадку или в соседний раздел
    async with db.session() as s:
        since = digest.period_since(24)
        full = await repo.count_for_topic(s, topic_id, since)
        rest = await repo.count_for_topic(s, topic_id, since, {i for i in item_ids[:1]})
        blocks = await digest.collect_blocks(s, [await s.get(Topic, topic_id)], 24, 5,
                                             {item_ids[0]})
    check("счётчик не считает уже показанное",
          full == 2 and rest == 1 and blocks[0].total == 1,
          f"всего {full}, за вычетом показанного {rest}, в разделе {blocks[0].total}")

    # сервер на Bot API < 7.4 не понимает раскрывающуюся цитату: выпуск важнее
    # оформления, он должен дойти обычной цитатой и в тот же топик
    async with db.session() as s:
        await repo.prune_sent(s, datetime.now(timezone.utc))
        await s.commit()
    session.fail_expandable = True
    before, thread_before = len(sent), len(threads)
    count = await digest.publish(bot, feed_id)
    session.fail_expandable = False
    fallback = sent[before][2] if len(sent) > before else ""
    check("старый Telegram не отменяет выпуск",
          count == 2 and "<blockquote expandable>" not in fallback
          and "<blockquote>" in fallback)
    check("после отката выпуск остаётся в топике",
          threads[thread_before:] and all(t == 42 for t in threads[thread_before:]))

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


async def test_new_global_topic() -> None:
    """Новая общая тема доезжает до площадок сама — но не ломает чужой набор."""
    print("\n🗂 Новая общая тема")
    async with db.session() as s:
        pool = [t.id for t in await repo.global_topics(s)]
        full = await repo.create_feed(s, chat_id=-100777001, owner_id=SUPER,
                                      kind="chat", chat_title="Всё подряд",
                                      topic_ids=pool)
        picky = await repo.create_feed(s, chat_id=-100777002, owner_id=SUPER,
                                       kind="chat", chat_title="Свой набор",
                                       topic_ids=pool[:2])
        full_id, picky_id = full.id, picky.id
        await s.commit()

    async with db.session() as s:
        topic = await repo.create_topic(s, slug="qa-offline", title="QA",
                                        keywords=["qa"], emoji="🗂")
        new_id = topic.id
        await s.commit()
        in_full = await repo.feed_topic_ids(s, full_id)
        in_picky = await repo.feed_topic_ids(s, picky_id)
    check("нетронутая площадка получила новую тему", new_id in in_full)
    check("площадку со своим набором не трогаем", new_id not in in_picky,
          f"тем у неё {len(in_picky)}")

    async with db.session() as s:
        mine = await repo.create_topic(s, slug="my-offline", title="Личное",
                                       keywords=["личное"], owner_id=SUPER)
        mine_id = mine.id
        await s.commit()
        after = await repo.feed_topic_ids(s, full_id)
    check("личная тема в чужие площадки не лезет", mine_id not in after)

    # на SQLite внешние ключи выключены, каскад Postgres здесь не сработает —
    # прибираем связи руками, иначе следующая площадка займёт освободившийся id
    # и наткнётся на чужие строки
    async with db.session() as s:
        from sqlalchemy import delete as sa_delete

        from app.db.models import FeedTopic

        await repo.delete_topic(s, new_id)
        await repo.delete_topic(s, mine_id)
        await s.execute(sa_delete(FeedTopic).where(
            FeedTopic.feed_id.in_([full_id, picky_id])))
        await repo.delete_feed(s, full_id)
        await repo.delete_feed(s, picky_id)
        await s.commit()


ARTICLE_HTML = """
<html><head><meta property="og:description" content="Коротко из шапки"></head>
<body>
  <nav><a href="/">Главная</a><a href="/news">Новости</a></nav>
  <div class="sidebar"><p>Читайте также: одна ссылка, вторая ссылка, третья</p></div>
  <article>
    <h2>Что произошло</h2>
    <p>Первый абзац статьи, в котором достаточно текста, чтобы он прошёл порог
       длины и попал в результат разбора страницы, а не был принят за остаток
       навигации или за согласие на использование файлов cookie.</p>
    <p>Второй абзац с деталями события и <a href="#">ссылкой</a> внутри текста,
       тоже достаточно длинный, чтобы вместе с первым дать нормальную статью.</p>
    <ul><li>первый пункт</li><li>второй пункт</li></ul>
  </article>
  <div id="comments"><p>Комментарий читателя, длинный и подробный, но не статья</p></div>
  <footer><p>Копирайт</p></footer>
</body></html>
"""


# Вёрстка, на которой разбор ломался в проде: обёртка статьи с «sidebar» в
# классе, сама статья внутри <form>, текст без <p> — голым, с <br>, и врезка
# про автора рядом с ним.
TRICKY_HTML = """
<html><body>
  <div class="tm-page__main_has-sidebar">
    <form id="mainform" action="/search">
      <article class="full">
        <h2>Что произошло</h2>
        Первый кусок статьи идёт голым текстом, без обёртки в абзац, потому что
        так свёрстана половина новостных сайтов и ничего с этим не сделать.<br>
        Второй кусок, тоже голый, с подробностями события и цифрами, чтобы
        суммарной длины хватило на настоящую статью, а не на заглушку.<br>
        <p>А это уже настоящий абзац, единственный на всю страницу.</p>
        <div id="about-author">Михаил Ларабель — автор сайта с 2004 года.</div>
      </article>
      <div class="sidebar">Читайте также: раз, два, три, четыре, пять, шесть</div>
    </form>
  </div>
</body></html>
"""


class FakeStream:
    """Поток ответа aiohttp: отдаёт тело кусками, как настоящий."""

    def __init__(self, body: bytes, step: int = 1024):
        self.body, self.step = body, step

    async def iter_chunked(self, size):
        for i in range(0, len(self.body), self.step):
            yield self.body[i : i + self.step]


async def test_article() -> None:
    print("\n📄 Вычитывание статьи")
    from app.sources import article, safe_url

    text = article.extract(ARTICLE_HTML)
    check("текст статьи вынут", "Первый абзац статьи" in text)
    check("подзаголовок сохранён", "Что произошло" in text)
    check("пункты списка на месте", "первый пункт" in text and "второй пункт" in text)
    check("меню и подвал выброшены", "Главная" not in text and "Копирайт" not in text)
    check("комментарии и «читайте также» выброшены",
          "Комментарий читателя" not in text and "Читайте также" not in text)

    bare = article.extract("<html><body><div>совсем ничего</div></body></html>")
    check("страница без статьи — пустой результат, а не пара слов", bare == "")
    meta = article.extract(
        '<html><head><meta name="description" content="'
        + "Описание страницы. " * 20
        + '"></head><body><div>ничего</div></body></html>'
    )
    check("без абзацев берём описание из meta", meta.startswith("Описание страницы"))

    check("telegram по ссылке не качаем",
          not article.is_fetchable("https://t.me/durov/1"))
    check("ftp и данные не качаем",
          not article.is_fetchable("ftp://example.com/a")
          and not article.is_fetchable("data:text/html,x"))
    check("обычная ссылка качается", article.is_fetchable("https://example.com/a"))

    check("локальная сеть источником быть не может",
          not safe_url("http://127.0.0.1/feed.xml")
          and not safe_url("http://192.168.0.1/rss")
          and not safe_url("http://169.254.169.254/latest/meta-data/")
          and not safe_url("http://localhost:8080/rss")
          and not safe_url("http://backend/feed"))
    check("публичный адрес источником быть может",
          safe_url("https://example.com/feed.xml"))

    # ловушки, на которых разбор молча не работал на проде
    tricky = article.extract(TRICKY_HTML)
    check("обёртка со словом sidebar в классе не уносит статью",
          "Первый кусок статьи" in tricky, tricky[:80])
    check("статья внутри <form> не выкидывается вместе с формой",
          "Второй кусок" in tricky)
    check("текст без абзацев тоже собирается",
          len(tricky) > 300, f"{len(tricky)} символов")
    check("врезка про автора и «читайте также» выброшены",
          "Ларабель" not in tricky and "Читайте также" not in tricky, tricky)

    body = ("<html><body><article>" + "<p>Абзац статьи. </p>" * 400
            + "</article></body></html>").encode("utf-8")
    got = await article._read_capped(FakeStream(body))
    check("тело ответа читается целиком, а не первым куском",
          len(got) == len(body), f"{len(got)} из {len(body)}")
    big = b"x" * (article.MAX_BYTES + 500_000)
    cut = await article._read_capped(FakeStream(big, step=200_000))
    check("но не больше потолка", article.MAX_BYTES <= len(cut) < len(big),
          f"{len(cut)}")
    # адрес присылает человек: разбор кривой ссылки не должен ронять заявку
    broken = ["http://[::1/", "http://a:b/", "http://[fe80::1]:99999/", "http://", ""]
    check("кривой адрес не роняет проверку",
          not any(safe_url(u) for u in broken)
          and all(article.is_fetchable(u) in (True, False) for u in broken))


async def test_tags() -> None:
    print("\n🏷 Теги")
    from app import tags as tagging

    check("синонимы сходятся в один тег",
          tagging.normalize("K8s") == tagging.normalize("Kubernetes") == "kubernetes")
    check("мусорные теги отбрасываются",
          tagging.normalize("технологии") is None and tagging.normalize("42") is None)
    check("названия со знаками выживают",
          [tagging.normalize(x) for x in (".NET", "C++", "node.js", "CI/CD")]
          == ["dotnet", "c++", "nodejs", "ci/cd"])
    parsed = tagging.parse(
        [{"name": "K8S", "kind": "technology"}, {"name": "k8s"}, "GitOps",
         {"name": "SRE", "kind": "роль"}, "новости"],
        5,
    )
    check("ответ ИИ разбирается без повторов и мусора",
          parsed == [("kubernetes", "Kubernetes", "tech"),
                     ("gitops", "GitOps", "tech"),
                     ("sre", "SRE", "role")], str(parsed))
    check("лимит тегов соблюдается", len(tagging.parse(["a1", "b2", "c3", "d4"], 2)) == 2)

    async with db.session() as s:
        item = await repo.add_item(s, _news_item("Про кубер", "kube-1"))
        linked = await repo.set_item_tags(s, item.id, parsed)
        again = await repo.ensure_tag(s, "kubernetes", "Kubernetes", "tech")
        await s.commit()
        item_id = item.id
        tag_ids = [t.id for t in linked]
    check("теги записались", len(linked) == 3)
    check("повторный тег не плодит строк", again.id == tag_ids[0])

    async with db.session() as s:
        target = await repo.ensure_tag(s, "k8s-tools", "K8s tools", "tool")
        await s.flush()
        # у пользователя стоит фильтр на склеиваемый тег
        await repo.toggle_filter(s, "user", 4242, "tag", target.id)
        moved = await repo.merge_tags(s, target.id, tag_ids[0])
        alias = await repo.get_tag(s, target.id)
        moved_filter = await repo.filter_ids(s, "user", 4242, "tag")
        await s.commit()
    check("склейка оставляет синоним, а не дыру",
          alias is not None and alias.alias_of == tag_ids[0] and alias.hidden)
    check("фильтр пользователя переехал на новый тег",
          moved_filter == {tag_ids[0]}, str(moved_filter))
    check("склейка не потеряла связей", moved >= 0)

    async with db.session() as s:
        found = await repo.tags_for_items(s, [item_id])
        await repo.clear_filters(s, "user", 4242)
        await s.commit()
    check("теги достаются пачкой одним запросом", len(found.get(item_id, [])) == 3)
    await _drop_news([item_id])


async def _drop_news(ids) -> None:
    """Убирает тестовые новости вместе со связями.

    На SQLite внешние ключи выключены, каскада Postgres здесь нет: без ручной
    уборки следующая новость займёт освободившийся id и наткнётся на чужие
    строки в news_topics и news_tags.
    """
    from sqlalchemy import delete as sa_delete

    from app.db.models import NewsItem, NewsTag, NewsTopic

    ids = list(ids)
    if not ids:
        return
    async with db.session() as s:
        await s.execute(sa_delete(NewsTopic).where(NewsTopic.news_id.in_(ids)))
        await s.execute(sa_delete(NewsTag).where(NewsTag.news_id.in_(ids)))
        await s.execute(sa_delete(NewsItem).where(NewsItem.id.in_(ids)))
        await repo.refresh_tag_uses(s)
        await repo.purge_unused_tags(s)
        await s.commit()


def _news_item(title: str, key: str, source_id: int | None = None, **kwargs):
    from app.db.models import NewsItem

    return NewsItem(
        source_id=source_id,
        source_title=kwargs.pop("source_title", "Тест"),
        url=f"https://example.com/{key}",
        url_hash=f"h-{key}",
        title_hash=f"t-{key}",
        title=title,
        published_at=datetime.now(timezone.utc),
        **kwargs,
    )


async def test_filters() -> None:
    """Скрытое пользователем не показывается ни в ленте, ни в его сводке."""
    print("\n🎛 Фильтры ленты")
    from app import digest

    async with db.session() as s:
        good = await repo.create_source(s, "rss", "https://good.test/rss", "Хороший")
        noisy = await repo.create_source(s, "rss", "https://noisy.test/rss", "Шумный")
        topic = await repo.create_topic(s, slug="flt", title="Фильтры",
                                        keywords=["фильтр"], emoji="🎛")
        await s.flush()
        rows = [
            await repo.add_item(s, _news_item("Про go", "f1", good.id, importance=5)),
            await repo.add_item(s, _news_item("Про rust", "f2", good.id, importance=4)),
            await repo.add_item(s, _news_item("Реклама", "f3", noisy.id, importance=3)),
        ]
        for row in rows:
            await repo.set_item_topics(s, row.id, [topic.id])
        await repo.set_item_tags(s, rows[0].id, [("go", "Go", "tech")])
        await repo.set_item_tags(s, rows[1].id, [("rust", "Rust", "tech")])
        await s.commit()
        topic_id, good_id, noisy_id = topic.id, good.id, noisy.id
        news_ids = [r.id for r in rows]
        go_tag = (await repo.tag_by_slug(s, "go")).id

    since = digest.period_since(24)
    async with db.session() as s:
        base = await repo.count_for_topic(s, topic_id, since)
        await repo.toggle_filter(s, "user", 4243, "source", noisy_id)
        await s.commit()
        flt = await repo.user_filters(s, 4243)
        muted = await repo.count_for_topic(s, topic_id, since, flt=flt)
        items = await repo.items_for_topic(s, topic_id, since, limit=10, flt=flt)
    check("до фильтров видно всё", base == 3, str(base))
    check("выключенный источник вычитается", muted == 2 and len(items) == 2)
    check("счётчик и список согласованы", muted == len(items))

    async with db.session() as s:
        await repo.toggle_filter(s, "user", 4243, "tag", go_tag)
        await s.commit()
        flt = await repo.user_filters(s, 4243)
        left = await repo.items_for_topic(s, topic_id, since, limit=10, flt=flt)
    check("скрытый тег вычитается", [i.url for i in left] == ["https://example.com/f2"],
          str([i.url for i in left]))

    async with db.session() as s:
        await repo.clear_filters(s, "user", 4243, "tag")
        await repo.toggle_filter(s, "user", 4243, "tag", go_tag, "include")
        await s.commit()
        flt = await repo.user_filters(s, 4243)
        only = await repo.items_for_topic(s, topic_id, since, limit=10, flt=flt)
    check("режим «только этот тег» оставляет одну новость",
          [i.url for i in only] == ["https://example.com/f1"], str([i.url for i in only]))

    # личная сводка живёт фильтрами владельца — теми же, что и лента в личке
    async with db.session() as s:
        dm = await repo.create_feed(s, chat_id=4243, owner_id=4243, kind="dm",
                                    chat_title="Личная сводка", topic_ids=[topic_id])
        await s.commit()
        dm_id = dm.id
        dm_flt = await repo.feed_filters(s, dm)
    check("личная сводка берёт фильтры владельца", dm_flt.only_tags == frozenset({go_tag}))

    async with db.session() as s:
        row = await repo.get_feed(s, dm_id)
        pages, used = await digest.build_for_feed(row, skip_sent=False)
    check("выпуск собран по фильтру", len(used) == 1 and news_ids[0] in used)

    # у чата фильтры свои: набор владельца на него не распространяется
    async with db.session() as s:
        chat = await repo.create_feed(s, chat_id=-100999001, owner_id=4243, kind="chat",
                                      chat_title="Чат", topic_ids=[topic_id])
        await s.commit()
        chat_id = chat.id
        chat_flt = await repo.feed_filters(s, chat)
    check("у чата фильтры свои, а не владельца", not chat_flt)

    async with db.session() as s:
        await repo.toggle_filter(s, "feed", chat_id, "source", noisy_id)
        await s.commit()
        row = await repo.get_feed(s, chat_id)
        pages, used = await digest.build_for_feed(row, skip_sent=False)
    check("фильтр площадки применяется к её выпуску", len(used) == 2, str(len(used)))

    async with db.session() as s:
        await repo.delete_feed(s, chat_id)
        await s.commit()
        left_over = await repo.filters(s, "feed", chat_id)
    check("удаление площадки уносит её фильтры", left_over == [])

    async with db.session() as s:
        from sqlalchemy import delete as sa_delete

        from app.db.models import FeedTopic

        await repo.clear_filters(s, "user", 4243)
        # на SQLite внешние ключи выключены: связи площадки с темами надо снять
        # руками, иначе следующая площадка займёт освободившийся id и получит
        # чужой набор тем
        await s.execute(
            sa_delete(FeedTopic).where(FeedTopic.feed_id.in_([dm_id, chat_id]))
        )
        await repo.delete_feed(s, dm_id)
        await repo.delete_topic(s, topic_id)
        await repo.delete_source(s, good_id)
        await repo.delete_source(s, noisy_id)
        await s.commit()
    await _drop_news(news_ids)


async def test_pipeline() -> None:
    """Порядок прохода: сперва вычитать статью, потом разбирать."""
    print("\n🔁 Конвейер")
    from app import ingest
    from app.db.models import READ_NEW, READ_OK, READ_SKIP, NewsItem

    from app.sources import article

    async with db.session() as s:
        fresh = await repo.add_item(s, _news_item("Свежая", "p1"))
        post = await repo.add_item(
            s, _news_item("Пост канала", "p2")
        )
        post.url = "https://t.me/somechannel/42"
        post.body = "Текст поста целиком"
        await s.commit()
        ids = [fresh.id, post.id]
        waiting = await repo.unclassified_items(s, 10)
    check("невычитанное к разбору не берут",
          all(i.id not in ids for i in waiting), f"взято {len(waiting)}")

    # сети в офлайн-проверке нет: подменяем только скачивание, разбор настоящий
    visited: list[str] = []
    original_download = article.download

    async def fake_download(url, timeout=article.TIMEOUT):
        visited.append(url)
        return ARTICLE_HTML

    article.download = fake_download
    try:
        ok, fail = await ingest.read_pending()
    finally:
        article.download = original_download
    async with db.session() as s:
        rows = [await s.get(NewsItem, i) for i in ids]
        ready = {i.id for i in await repo.unclassified_items(s, 10)}
    check("телеграм-пост по ссылке не качается",
          rows[1].read_state == READ_SKIP
          and all("t.me" not in url for url in visited), str(visited))
    check("статья вычитана и легла в базу",
          ok == 1 and fail == 0 and "Первый абзац статьи" in rows[0].article)
    check("разбирать будут статью, а не анонс из ленты",
          rows[0].full_text.startswith("Что произошло"))
    check("после вычитывания новости уходят в разбор", set(ids) <= ready)

    await params.set_value("article_fetch", False)
    async with db.session() as s:
        skipped = await repo.add_item(s, _news_item("Без вычитывания", "p3"))
        await s.commit()
        skipped_id = skipped.id
    await ingest.read_pending()
    async with db.session() as s:
        row = await s.get(NewsItem, skipped_id)
    check("выключенное вычитывание не подвешивает разбор", row.read_state == READ_SKIP)
    await params.reset("article_fetch")

    class Big:
        def __init__(self, n, size):
            self.id, self.article, self.body = n, "x" * size, ""

    batch = ingest._fit_batch([Big(1, 5000), Big(2, 5000), Big(3, 5000)], 15, 12000, 5000)
    check("пачка режется по объёму текста", [b.id for b in batch] == [1, 2],
          str([b.id for b in batch]))
    by_count = ingest._fit_batch([Big(n, 10) for n in range(5)], 3, 12000, 5000)
    check("пачка режется и по числу новостей", len(by_count) == 3)
    # в промпт уходит только начало статьи — по нему и считаем
    trimmed = ingest._fit_batch([Big(n, 20000) for n in range(9)], 15, 24000, 4000)
    check("объём считается по обрезанному тексту, а не по хранимому",
          len(trimmed) == 6, f"{len(trimmed)} новостей в пачке")
    huge = ingest._fit_batch([Big(1, 999999), Big(2, 10)], 15, 12000, 999999)
    check("одна огромная статья очередь не затыкает", [b.id for b in huge] == [1])

    count = await ingest.reread_recent(days=1)
    async with db.session() as s:
        done, missed = await s.get(NewsItem, ids[0]), await s.get(NewsItem, skipped_id)
    check("перечитывание возвращает в очередь то, что не прочли",
          count >= 1 and missed.read_state == READ_NEW)
    check("уже вычитанное второй раз не качаем", done.read_state == READ_OK)

    await _drop_news([*ids, skipped_id])


async def test_classify_full() -> None:
    """Разбор пишет свой заголовок и теги, а без ИИ — не ломается."""
    print("\n✍️ Заголовок и теги от бота")
    from app import ingest
    from app.db.models import READ_OK, NewsItem

    async with db.session() as s:
        pool = await repo.global_topics(s)
        row = await repo.add_item(
            s,
            _news_item("Заголовок источника", "c1", read_state=READ_OK,
                       article="Полный текст статьи про Kubernetes и его релиз."),
        )
        await s.commit()
        news_id, topic_id = row.id, pool[0].id

    async def fake_chain(system, user, schema):
        return (
            {"items": [{
                "i": 0,
                "title": "Бот написал свой заголовок",
                "summary": "И свою суть",
                "topics": [f"t{topic_id}"],
                "tags": [{"name": "K8s", "kind": "technology"},
                         {"name": "новости", "kind": "tech"}],
                "importance": 4,
            }]},
            "codex_cli",
        )

    original_complete, original_available = ai.complete_json, ai.any_available
    ai.complete_json, ai.any_available = fake_chain, lambda: True
    await params.set_value("ai_enabled", True)
    try:
        check("полный текст попал в промпт",
              "Полный текст статьи" in classify._build_prompt(
                  [type("I", (), {"title": "Т", "article": "Полный текст статьи",
                                  "body": "", "source_title": "Х"})()], pool
              ))
        await ingest.classify_pending()
    finally:
        ai.complete_json, ai.any_available = original_complete, original_available
        await params.reset("ai_enabled")

    async with db.session() as s:
        row = await s.get(NewsItem, news_id)
        tags = (await repo.tags_for_items(s, [news_id])).get(news_id, [])
    check("заголовок написал бот", row.headline == "Бот написал свой заголовок")
    check("заголовок источника сохранён", row.title == "Заголовок источника")
    check("в списках показывается заголовок бота",
          row.display_title == "Бот написал свой заголовок")
    check("теги проставлены и приведены к канону",
          [t.slug for t in tags] == ["kubernetes"], str([t.slug for t in tags]))

    await _drop_news([news_id])


async def test_summaries() -> None:
    """Саммари считаются после разбора и лежат в базе, а не собираются заново."""
    print("\n🧠 Саммари тем")
    from app import summaries
    from app.db.models import DAY_SUMMARY

    calls: list[str] = []

    async def fake_chain(system, user, schema):
        calls.append(user)
        return ({"day": "День про ядро", "items": [{"i": 0, "text": "Раздел про ядро"}]},
                "codex_cli")

    async with db.session() as s:
        pool = await repo.global_topics(s)
        row = await repo.add_item(s, _news_item("Ядро", "s1", importance=5))
        await repo.set_item_topics(s, row.id, [pool[0].id])
        await s.commit()
        news_id, topic_id = row.id, pool[0].id

    original_complete, original_available = ai.complete_json, ai.any_available
    ai.complete_json, ai.any_available = fake_chain, lambda: True
    await params.set_value("ai_enabled", True)
    try:
        sections = await summaries.rebuild()
        async with db.session() as s:
            stored = await repo.summaries(s, "русский")
        check("саммари посчитаны один раз и легли в базу",
              sections == 1 and len(calls) == 1
              and stored[topic_id].text == "Раздел про ядро"
              and stored[DAY_SUMMARY].text == "День про ядро")

        calls.clear()
        day, phrases = await summaries.for_topics([topic_id], "русский")
        check("на своём языке фразы берутся готовыми, без ИИ",
              len(calls) == 0 and day == "День про ядро"
              and phrases[topic_id] == "Раздел про ядро")

        async def fake_translate(system, user, schema):
            calls.append(user)
            return ({"items": [{"i": i, "text": f"EN{i}"} for i in range(5)]}, "codex_cli")

        ai.complete_json = fake_translate
        day_en, phrases_en = await summaries.for_topics([topic_id], "английский")
        first = len(calls)
        day_again, _ = await summaries.for_topics([topic_id], "английский")
        check("перевод делается один раз и кэшируется",
              first == 1 and len(calls) == 1 and day_again == day_en and day_en)

        ai.complete_json = fake_chain
        calls.clear()
        check("холостой проход саммари не пересобирает",
              await summaries.rebuild_if_needed(False) == 0 and not calls)
    finally:
        ai.complete_json, ai.any_available = original_complete, original_available
        await params.reset("ai_enabled")

    # тема замолчала — её фраза не должна пережить следующий проход
    await _drop_news([news_id])
    await summaries.rebuild()
    async with db.session() as s:
        left = await repo.summaries(s, "русский")
        await repo.drop_summaries(s)
        await s.commit()
    check("замолчавшая тема забирает своё саммари с собой", topic_id not in left)


async def test_end_to_end() -> None:
    """Весь проход разом: лента → статья → свой заголовок и теги → выпуск."""
    print("\n🚚 Полный проход")
    from app import digest, ingest, summaries
    from app.sources import RawItem, article

    now = datetime.now(timezone.utc)

    async def fake_source(src):
        return "Лента", [
            RawItem(url="https://e2e.test/a", title="Заголовок ленты",
                    body="Куцый анонс из ленты", published_at=now)
        ]

    async def fake_download(url, timeout=article.TIMEOUT):
        return ARTICLE_HTML

    async def fake_ai(system, user, schema):
        if user.startswith("Темы:"):
            topic = int(user.split("- t", 1)[1].split(" ", 1)[0])
            return ({"items": [{
                "i": 0,
                "title": "Свой заголовок по статье",
                "summary": "И своя суть по статье",
                "topics": [f"t{topic}"],
                "tags": [{"name": "Kubernetes", "kind": "technology"}],
                "importance": 5,
            }]}, "codex_cli")
        return ({"day": "День тихий", "items": [{"i": 0, "text": "Про раздел"}]}, "codex_cli")

    original = (ingest._fetch_source, article.download, ai.complete_json, ai.any_available)
    ingest._fetch_source = fake_source
    article.download = fake_download
    ai.complete_json, ai.any_available = fake_ai, lambda: True
    await params.set_value("ai_enabled", True)
    try:
        result = await ingest.run_once()
    finally:
        ingest._fetch_source, article.download = original[0], original[1]
        ai.complete_json, ai.any_available = original[2], original[3]
        await params.reset("ai_enabled")

    check("проход отчитывается по всем шагам",
          result["added"] == 1 and result["read"] == 1
          and result["classified"] >= 1 and result["sections"] >= 1, str(result))

    async with db.session() as s:
        rows = await repo.latest_items(s, now - timedelta(hours=1), limit=5)
        item = next((r for r in rows if r.url == "https://e2e.test/a"), None)
        tags = await repo.tags_for_items(s, [item.id]) if item else {}
        stored = await repo.summaries(s, "русский")
    check("новость сохранена с текстом статьи",
          item is not None and "Первый абзац статьи" in item.article)
    check("заголовок и суть написал бот, а не лента",
          item.headline == "Свой заголовок по статье"
          and item.summary == "И своя суть по статье"
          and item.title == "Заголовок ленты")
    check("теги проставлены", [t.slug for t in tags.get(item.id, [])] == ["kubernetes"])
    check("саммари легли в базу", bool(stored))

    async with db.session() as s:
        feed = await repo.feed_for_chat(s, 5175655332)
    pages, used = await digest.build_for_feed(feed, skip_sent=False)
    text = "\n".join(pages)
    check("выпуск собрался", bool(pages) and item.id in used)
    check("в выпуск попала суть от бота", "И своя суть по статье" in text)
    check("обзорная фраза взята готовой", "Про раздел" in text)

    async with db.session() as s:
        await repo.drop_summaries(s)
        await s.commit()
    await _drop_news([r.id for r in rows])
    await summaries.rebuild_if_needed(False)


async def test_user_sources() -> None:
    """Пользователь выключает лишние ленты и предлагает свою — админ решает."""
    print("\n📡 Источники пользователя")
    from app import sources as source_probe
    from app.db.models import FILTER_SOURCE, SCOPE_USER

    user = 4244
    async with db.session() as s:
        rows = await repo.sources(s, enabled_only=True)
        src_id = rows[0].id

    out = await feed_update(message_update("📡 Источники", uid=user))
    check("раздел источников открывается кнопкой",
          any("Выключенный источник" in t for t in out))
    await feed_update(callback_update(f"s|tog|{src_id}|0", uid=user))
    async with db.session() as s:
        muted = await repo.filter_ids(s, SCOPE_USER, user, FILTER_SOURCE)
    check("источник выключается одним нажатием", muted == {src_id})
    await feed_update(callback_update("s|all|0|0", uid=user))
    async with db.session() as s:
        muted = await repo.filter_ids(s, SCOPE_USER, user, FILTER_SOURCE)
    check("«включить все» возвращает ленты", muted == set())

    original = source_probe.probe

    async def fake_probe(raw, strict=False):
        if "bad" in raw:
            return None
        if raw.startswith("@"):
            name = raw[1:].lower()
            return ("tg", name, f"Канал {name}", 5)
        return ("rss", "https://newsite.test/feed.xml", "Новый сайт", 7)

    source_probe.probe = fake_probe
    try:
        await feed_update(callback_update("s|add|0|0", uid=user))
        out = await feed_update(message_update("http://127.0.0.1/bad", uid=user))
        check("негодный адрес отклоняется без заявки",
              any("Не подошли" in t for t in out))
        out = await feed_update(
            message_update("https://newsite.test/feed.xml", uid=user)
        )
        check("заявка уходит админам",
              any("Заявок отправлено: 1" in t for t in out)
              and any("Заявка на источник" in t for t in out))
    finally:
        source_probe.probe = original

    async with db.session() as s:
        pending = await repo.pending_source_requests(s)
    check("заявка записана", len(pending) == 1 and pending[0].user_id == user)
    req_id = pending[0].id

    # пачка: адресов больше, чем осталось свободных заявок — берём сколько влезло
    source_probe.probe = fake_probe
    try:
        await feed_update(callback_update("s|add|0|0", uid=user))
        out = await feed_update(
            message_update("@alpha_news\n@beta_news\n@bad_one\n@gamma_news", uid=user)
        )
    finally:
        source_probe.probe = original
    async with db.session() as s:
        mine = await repo.user_source_requests(s, user)
    check("пачка заводит по заявке на адрес", len(mine) == 3,
          f"{len(mine)} шт.: " + ", ".join(r.url for r in mine))
    check("сверх лимита адреса не берутся",
          any("не взяли" in t for t in out), " | ".join(out))
    check("каналы из пачки распознаны как tg",
          {r.kind for r in mine if r.url != "https://newsite.test/feed.xml"} == {"tg"})
    async with db.session() as s:
        for req in mine:
            if req.id != req_id:
                await s.delete(req)
        await s.commit()

    before = len(alerts)
    await feed_update(callback_update(f"sq:no:{req_id}", uid=999))
    check("посторонний заявку не решает",
          any("супер-админам" in a for a in alerts[before:]), str(alerts[before:]))

    out = await feed_update(callback_update(f"sq:ok:{req_id}"))
    async with db.session() as s:
        created = await repo.source_by_url(s, "https://newsite.test/feed.xml")
        left = await repo.pending_source_requests(s)
    check("одобренный источник заводится",
          created is not None and created.added_by == user and not left)
    check("автору заявки сообщили", any("добавлен" in t for t in out))

    async with db.session() as s:
        await repo.delete_source(s, created.id)
        await repo.clear_filters(s, SCOPE_USER, user)
        await s.commit()


async def test_hide_while_reading() -> None:
    """Скрыть тег и источник можно прямо из списка новостей."""
    print("\n🙈 Скрытие на лету")
    from app.db.models import FILTER_SOURCE, FILTER_TAG, SCOPE_USER

    user = 4245
    async with db.session() as s:
        pool = await repo.global_topics(s)
        topic_id = pool[0].id
        src = await repo.create_source(s, "rss", "https://hide.test/rss", "Шумная лента")
        await s.flush()
        row = await repo.add_item(
            s, _news_item("Про кубер", "h1", src.id, source_title="Шумная лента",
                          importance=5)
        )
        await repo.set_item_topics(s, row.id, [topic_id])
        await repo.set_item_tags(s, row.id, [("kubernetes", "Kubernetes", "tech")])
        await s.commit()
        news_id, source_id = row.id, src.id
        tag_id = (await repo.tag_by_slug(s, "kubernetes")).id

    before = len(sent)
    out = await feed_update(callback_update(f"n:topic:{topic_id}:0:top", uid=user))
    labels = [b for row in buttons[before:] for b in row]
    check("теги видны в списке новостей", any("Kubernetes" in t for t in out))
    check("скрыть тег можно прямо из списка, одной кнопкой",
          any(b.startswith("🙈 Kubernetes") for b in labels), str(labels))

    before = len(sent)
    out = await feed_update(
        callback_update(f"fl|open|0|{topic_id}|0|top|topic", uid=user)
    )
    labels = [b for row in buttons[before:] for b in row]
    check("экран скрытия показывает теги и источники страницы",
          any("Скрыть из ленты" in t for t in out)
          and any("Kubernetes" in b for b in labels)
          and any("Шумная лента" in b for b in labels), str(labels))

    await feed_update(
        callback_update(f"fl|hsrc|{source_id}|{topic_id}|0|top|topic", uid=user)
    )
    async with db.session() as s:
        off = await repo.filter_ids(s, SCOPE_USER, user, FILTER_SOURCE)
    check("источник тоже скрывается прямо из чтения", off == {source_id})
    await feed_update(
        callback_update(f"fl|hsrc|{source_id}|{topic_id}|0|top|topic", uid=user)
    )

    await feed_update(
        callback_update(f"fl|htag|{tag_id}|{topic_id}|0|top|topic", uid=user)
    )
    async with db.session() as s:
        hidden = await repo.filter_ids(s, SCOPE_USER, user, FILTER_TAG)
    check("тег скрыт одним нажатием", hidden == {tag_id})

    out = await feed_update(callback_update(f"n:topic:{topic_id}:0:top", uid=user))
    check("скрытая новость пропала из ленты",
          all("Про кубер" not in t for t in out))

    out = await feed_update(callback_update("fl|my|0|0|0|top|topic", uid=user))
    check("скрытое видно в «моих фильтрах»", any("Kubernetes" in t for t in out))
    labels = await feed_buttons(callback_update(f"n:topic:{topic_id}:0:top", uid=user))
    check("быстрых кнопок скрытия по скрытому тегу больше нет",
          not any(b.startswith("🙈 Kubernetes") for b in labels), str(labels))
    await feed_update(callback_update("fl|reset|0|0|0|top|my", uid=user))
    async with db.session() as s:
        hidden = await repo.filter_ids(s, SCOPE_USER, user, FILTER_TAG)
    check("фильтры снимаются целиком", hidden == set())

    labels = await feed_buttons(callback_update("t|list|0|0", uid=user))
    check("лента листается по тегам",
          any("Kubernetes" in b for b in labels), str(labels[:6]))
    out = await feed_update(callback_update(f"t|news|{tag_id}|0", uid=user))
    check("тег открывает свою ленту", any("Про кубер" in t for t in out))

    async with db.session() as s:
        await repo.clear_filters(s, SCOPE_USER, user)
        await repo.delete_source(s, source_id)
        await s.commit()
    await _drop_news([news_id])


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
    test_source_refs()
    await test_article()
    await test_tags()
    await test_language()
    await test_render()
    await test_filters()
    await test_pipeline()
    await test_classify_full()
    await test_summaries()
    await test_end_to_end()
    await test_new_global_topic()
    await test_handlers()
    await test_user_sources()
    await test_hide_while_reading()
    await bot_and_dp()[0].session.close()

    print("\n" + ("💥 Провалено: " + ", ".join(failures) if failures else "✅ Все проверки пройдены"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
