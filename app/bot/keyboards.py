"""Клавиатуры и callback-фабрики."""
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    ChatAdministratorRights,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .. import params, tags as tagging
from ..db.models import Feed, Source, Tag, Topic
from ..timeutil import DAY_NAMES, parse_times

BTN_NEWS = "📰 Новости"
BTN_DIGEST = "📬 Моя сводка"
BTN_TOPICS = "🧩 Мои темы"
BTN_SOURCES = "📡 Источники"
BTN_PLACES = "📣 Площадки"
BTN_ADMIN = "⚙️ Админка"
BTN_HELP = "ℹ️ Помощь"
BTN_PICK_CHANNEL = "📢 Выбрать канал"
BTN_PICK_GROUP = "👥 Выбрать группу"
BTN_CANCEL = "✖️ Отмена"

MENU_TEXTS = {
    BTN_NEWS, BTN_DIGEST, BTN_TOPICS, BTN_SOURCES, BTN_PLACES, BTN_ADMIN,
    BTN_HELP, BTN_CANCEL,
}

# Сколько строк влезает в экран, не превращая список в свиток
PAGE_SOURCES = 8
PAGE_ADMIN_SOURCES = 10
PAGE_TAGS = 12
# Сколько тегов текущей страницы предлагаем скрыть прямо под списком новостей:
# «сразу исключить» должно быть одним нажатием, а не походом в настройки
QUICK_HIDE = 3

TIME_PRESETS = ["07:00", "08:00", "09:00", "10:00", "12:00", "15:00", "18:00", "21:00"]
PERIOD_PRESETS = [6, 12, 24, 48, 72]
LANGUAGE_PRESETS = ["русский", "английский", "немецкий", "испанский"]
ITEMS_PRESETS = [1, 2, 3, 5, 7, 10]


# --- Callback-фабрики ---

class MenuCb(CallbackData, prefix="m"):
    action: str  # news | digest | topics | places | admin | close


class NewsCb(CallbackData, prefix="n"):
    action: str  # topics | topic | fresh
    topic_id: int = 0
    page: int = 0
    mode: str = "top"  # top | new


class UtCb(CallbackData, prefix="ut"):
    action: str  # list | add | open | del | del_yes
    id: int = 0


class ReqCb(CallbackData, prefix="rq"):
    action: str  # ok | no
    id: int = 0


class FeedCb(CallbackData, prefix="f", sep="|"):
    # значения времени содержат ':' — поэтому отдельный разделитель полей
    action: str
    id: int = 0
    val: str = ""


class AdmCb(CallbackData, prefix="a"):
    action: str
    id: int = 0
    page: int = 0


class ParamCb(CallbackData, prefix="pr"):
    action: str  # open | toggle | reset
    key: str = ""


class SrcCb(CallbackData, prefix="s", sep="|"):
    """Личный список источников: что читать, а что нет."""

    action: str  # list | tog | add | mine | all | none
    id: int = 0
    page: int = 0


class SrcReqCb(CallbackData, prefix="sq"):
    """Решение админа по заявке на источник."""

    action: str  # ok | no
    id: int = 0


class FltCb(CallbackData, prefix="fl", sep="|"):
    """Скрытие тегов и источников прямо во время листания новостей.

    Контекст страницы (тема, номер, порядок) едет в самой кнопке: после
    скрытия человек должен вернуться ровно туда, где был.
    """

    action: str  # hide | open | tag | src | my | reset | back
    ref: int = 0
    topic_id: int = 0
    page: int = 0
    mode: str = "top"
    view: str = "topic"  # topic | fresh | tag


class TagCb(CallbackData, prefix="t", sep="|"):
    """Теги: просмотр ленты по тегу и справочник в админке."""

    action: str  # list | news | admin | open | hide | kind | merge
    id: int = 0
    page: int = 0


class FeedFltCb(CallbackData, prefix="ff", sep="|"):
    """Фильтры площадки: свой набор тегов и источников у канала или чата."""

    action: str  # menu | tags | srcs | tag | src | reset
    id: int = 0   # площадка
    ref: int = 0  # тег или источник
    page: int = 0


# --- Главное меню ---

def main_menu(is_super: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_NEWS), KeyboardButton(text=BTN_DIGEST)],
        [KeyboardButton(text=BTN_TOPICS), KeyboardButton(text=BTN_SOURCES)],
        [KeyboardButton(text=BTN_PLACES)],
    ]
    last = [KeyboardButton(text=BTN_HELP)]
    if is_super:
        last.append(KeyboardButton(text=BTN_ADMIN))
    rows.append(last)
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def place_picker() -> ReplyKeyboardMarkup:
    """Нативный выбор чата: Telegram сам проверит, что пользователь там админ."""
    rights = ChatAdministratorRights(
        is_anonymous=False,
        can_manage_chat=True,
        can_delete_messages=False,
        can_manage_video_chats=False,
        can_restrict_members=False,
        can_promote_members=False,
        can_change_info=False,
        can_invite_users=False,
        can_post_messages=True,
        can_post_stories=False,
        can_edit_stories=False,
        can_delete_stories=False,
        # поле появилось в Bot API 7.10; без него свежая aiogram не собирает
        # объект прав — обязательные поля она не подставляет по умолчанию
        can_send_welcome_messages=False,
    )
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=BTN_PICK_CHANNEL,
                    request_chat=KeyboardButtonRequestChat(
                        request_id=1,
                        chat_is_channel=True,
                        bot_is_member=True,
                        request_title=True,
                        request_username=True,
                        user_administrator_rights=rights,
                    ),
                ),
                KeyboardButton(
                    text=BTN_PICK_GROUP,
                    request_chat=KeyboardButtonRequestChat(
                        request_id=2,
                        chat_is_channel=False,
                        bot_is_member=True,
                        request_title=True,
                        request_username=True,
                        user_administrator_rights=rights,
                    ),
                ),
            ],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
    )


def cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True
    )


# --- Новости в личке ---

def news_topics_kb(
    topics: list[Topic], counts: dict[int, int], filters_on: int = 0
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in topics:
        mark = "" if t.is_global else "★ "
        b.button(
            text=f"{mark}{t.emoji} {t.title} ({counts.get(t.id, 0)})".strip(),
            callback_data=NewsCb(action="topic", topic_id=t.id, page=0, mode="top"),
        )
    b.adjust(2)
    b.row(
        InlineKeyboardButton(
            text="🕓 Свежее по всем темам",
            callback_data=NewsCb(action="fresh", page=0).pack(),
        )
    )
    b.row(
        InlineKeyboardButton(
            text="🏷 По тегам", callback_data=TagCb(action="list", page=0).pack()
        ),
        InlineKeyboardButton(
            text=f"🎛 Мои фильтры ({filters_on})" if filters_on else "🎛 Мои фильтры",
            callback_data=FltCb(action="my").pack(),
        ),
    )
    return b.as_markup()


def news_page_kb(
    topic_id: int,
    page: int,
    pages: int,
    mode: str,
    action: str = "topic",
    quick: list[Tag] | None = None,
) -> InlineKeyboardMarkup:
    """Листалка новостей. quick — теги страницы, которые можно скрыть в одно
    нажатие: решение «это мне не интересно» приходит во время чтения, и
    отправлять за ним в отдельный раздел настроек — значит его не получить."""
    b = InlineKeyboardBuilder()
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="◀️",
                callback_data=NewsCb(
                    action=action, topic_id=topic_id, page=page - 1, mode=mode
                ).pack(),
            )
        )
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{max(pages, 1)}", callback_data="noop"))
    if page + 1 < pages:
        nav.append(
            InlineKeyboardButton(
                text="▶️",
                callback_data=NewsCb(
                    action=action, topic_id=topic_id, page=page + 1, mode=mode
                ).pack(),
            )
        )
    b.row(*nav)
    if action == "topic":
        other = "new" if mode == "top" else "top"
        b.row(
            InlineKeyboardButton(
                text="🕓 Сначала свежие" if other == "new" else "🔥 Сначала важные",
                callback_data=NewsCb(
                    action="topic", topic_id=topic_id, page=0, mode=other
                ).pack(),
            )
        )
    view = "topic" if action == "topic" else "fresh"
    hide = [
        InlineKeyboardButton(
            text=f"🙈 {t.label}"[:24],
            callback_data=FltCb(
                action="tag", ref=t.id, topic_id=topic_id, page=page,
                mode=mode, view=view,
            ).pack(),
        )
        for t in (quick or [])[:QUICK_HIDE]
    ]
    if hide:
        b.row(*hide)
    b.row(
        InlineKeyboardButton(
            text="🙈 Скрыть тег или источник",
            callback_data=FltCb(
                action="open", topic_id=topic_id, page=page, mode=mode, view=view
            ).pack(),
        )
    )
    b.row(
        InlineKeyboardButton(
            text="🗂 К темам", callback_data=NewsCb(action="topics").pack()
        )
    )
    return b.as_markup()


def hide_kb(
    tags: list[Tag],
    sources: list[Source],
    hidden_tags: set[int],
    hidden_sources: set[int],
    ctx: FltCb,
) -> InlineKeyboardMarkup:
    """Что из показанного на странице убрать из ленты навсегда."""
    # htag/hsrc, а не tag/src: с этого экрана обычно снимают несколько тегов
    # подряд, и после каждого нажатия человек должен оставаться здесь же
    b = InlineKeyboardBuilder()
    for t in tags:
        mark = "🚫" if t.id in hidden_tags else "🏷"
        b.button(
            text=f"{mark} {t.label}"[:32],
            callback_data=ctx.model_copy(update={"action": "htag", "ref": t.id}),
        )
    b.adjust(2)
    rows = InlineKeyboardBuilder()
    for src in sources:
        mark = "🚫" if src.id in hidden_sources else "📡"
        rows.button(
            text=f"{mark} {src.title or src.url}"[:40],
            callback_data=ctx.model_copy(update={"action": "hsrc", "ref": src.id}),
        )
    rows.adjust(1)
    b.attach(rows)
    b.row(
        InlineKeyboardButton(
            text="↩️ К новостям",
            callback_data=ctx.model_copy(update={"action": "back", "ref": 0}).pack(),
        )
    )
    return b.as_markup()


def my_filters_kb(tags: list[Tag], sources: list[Source]) -> InlineKeyboardMarkup:
    """Всё скрытое — с возможностью вернуть."""
    b = InlineKeyboardBuilder()
    for t in tags:
        b.button(
            text=f"↩️ 🏷 {t.label}"[:32],
            callback_data=FltCb(action="tag", ref=t.id, view="my"),
        )
    b.adjust(2)
    rows = InlineKeyboardBuilder()
    for src in sources:
        rows.button(
            text=f"↩️ 📡 {src.title or src.url}"[:40],
            callback_data=FltCb(action="src", ref=src.id, view="my"),
        )
    rows.adjust(1)
    b.attach(rows)
    if tags or sources:
        b.row(
            InlineKeyboardButton(
                text="♻️ Вернуть всё",
                callback_data=FltCb(action="reset", view="my").pack(),
            )
        )
    b.row(
        InlineKeyboardButton(
            text="🗂 К темам", callback_data=NewsCb(action="topics").pack()
        )
    )
    return b.as_markup()


def _pager(builder: InlineKeyboardBuilder, page: int, pages: int, make) -> None:
    """Стрелки листания, если страниц больше одной."""
    if pages <= 1:
        return
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=make(page - 1)))
    nav.append(
        InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop")
    )
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=make(page + 1)))
    builder.row(*nav)


def tags_browse_kb(
    tags: list[Tag], page: int, pages: int, hidden: set[int]
) -> InlineKeyboardMarkup:
    """Теги за период: открыть ленту по тегу или сразу его скрыть."""
    b = InlineKeyboardBuilder()
    for t in tags:
        mark = "🚫" if t.id in hidden else tagging.KINDS.get(t.kind, ("", "🏷"))[1]
        b.button(
            text=f"{mark} {t.label}"[:32],
            callback_data=TagCb(action="news", id=t.id, page=0),
        )
    b.adjust(2)
    _pager(b, page, pages, lambda p: TagCb(action="list", page=p).pack())
    b.row(
        InlineKeyboardButton(
            text="🗂 К темам", callback_data=NewsCb(action="topics").pack()
        )
    )
    return b.as_markup()


def tag_news_kb(tag_id: int, page: int, pages: int, hidden: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    _pager(b, page, pages, lambda p: TagCb(action="news", id=tag_id, page=p).pack())
    b.row(
        InlineKeyboardButton(
            text="↩️ Вернуть в ленту" if hidden else "🙈 Скрыть этот тег",
            # topic_id здесь — id тега: во view=tag лента листается по нему
            callback_data=FltCb(
                action="tag", ref=tag_id, topic_id=tag_id, page=page, view="tag"
            ).pack(),
        )
    )
    b.row(
        InlineKeyboardButton(
            text="🏷 К тегам", callback_data=TagCb(action="list", page=0).pack()
        ),
        InlineKeyboardButton(
            text="🗂 К темам", callback_data=NewsCb(action="topics").pack()
        ),
    )
    return b.as_markup()


# --- Личные источники ---

def sources_kb(
    sources: list[Source],
    muted: set[int],
    page: int,
    pages: int,
    can_add: bool,
    pending: int = 0,
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for src in sources:
        mark = "🚫" if src.id in muted else "✅"
        b.button(
            text=f"{mark} {src.title or src.url}"[:60],
            callback_data=SrcCb(action="tog", id=src.id, page=page),
        )
    b.adjust(1)
    _pager(b, page, pages, lambda p: SrcCb(action="list", page=p).pack())
    if muted:
        b.row(
            InlineKeyboardButton(
                text="♻️ Включить все",
                callback_data=SrcCb(action="all", page=page).pack(),
            )
        )
    if can_add:
        b.row(
            InlineKeyboardButton(
                text="➕ Предложить источник",
                callback_data=SrcCb(action="add").pack(),
            )
        )
    if pending:
        b.row(
            InlineKeyboardButton(
                text=f"⏳ Мои заявки ({pending})",
                callback_data=SrcCb(action="mine").pack(),
            )
        )
    return b.as_markup()


def source_request_kb(req_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Добавить источник", callback_data=SrcReqCb(action="ok", id=req_id))
    b.button(text="❌ Отклонить", callback_data=SrcReqCb(action="no", id=req_id))
    return b.as_markup()


def back_to_sources_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="◀️ К источникам", callback_data=SrcCb(action="list", page=0))
    return b.as_markup()


# --- Личные темы пользователя ---

def my_topics_kb(topics: list[Topic], can_add: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in topics:
        b.button(text=f"🗑 {t.emoji} {t.title}".strip(), callback_data=UtCb(action="del", id=t.id))
    b.adjust(1)
    if can_add:
        b.row(
            InlineKeyboardButton(
                text="➕ Добавить тему", callback_data=UtCb(action="add").pack()
            )
        )
    return b.as_markup()


def confirm_topic_delete_kb(topic_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Удалить", callback_data=UtCb(action="del_yes", id=topic_id))
    b.button(text="◀️ Отмена", callback_data=UtCb(action="list"))
    return b.as_markup()


def request_kb(req_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Добавить в пул", callback_data=ReqCb(action="ok", id=req_id))
    b.button(text="❌ Отклонить", callback_data=ReqCb(action="no", id=req_id))
    return b.as_markup()


# --- Площадки ---

def feeds_list_kb(feeds: list[Feed], can_add: bool = True) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for f in feeds:
        mark = "✅" if f.enabled else "⏸"
        title = f.chat_title or ("Личная сводка" if f.kind == "dm" else str(f.chat_id))
        b.button(text=f"{mark} {title}"[:60], callback_data=FeedCb(action="open", id=f.id))
    b.adjust(1)
    if can_add:
        b.row(
            InlineKeyboardButton(
                text="➕ Добавить площадку", callback_data=FeedCb(action="new").pack()
            )
        )
    return b.as_markup()


def feed_card_kb(feed: Feed, with_back: bool = True) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗂 Темы", callback_data=FeedCb(action="topics", id=feed.id))
    b.button(text="🕓 Время", callback_data=FeedCb(action="times", id=feed.id))
    b.button(text="📅 Дни", callback_data=FeedCb(action="days", id=feed.id))
    b.button(text="⏱ Период", callback_data=FeedCb(action="period", id=feed.id))
    b.button(text="🔢 Новостей в теме", callback_data=FeedCb(action="items", id=feed.id))
    b.button(text="🌐 Язык", callback_data=FeedCb(action="lang", id=feed.id))
    b.button(text="🎯 Фильтры", callback_data=FeedFltCb(action="menu", id=feed.id))
    if feed.kind != "dm":
        b.button(text="🧵 Топик форума", callback_data=FeedCb(action="thread", id=feed.id))
    b.button(text="▶️ Опубликовать сейчас", callback_data=FeedCb(action="run", id=feed.id))
    b.button(
        text="⏸ Выключить" if feed.enabled else "✅ Включить",
        callback_data=FeedCb(action="toggle", id=feed.id),
    )
    b.button(text="🗑 Удалить", callback_data=FeedCb(action="del", id=feed.id))
    if feed.kind == "dm":
        b.adjust(2, 2, 2, 1, 1, 2)
    else:
        b.adjust(2, 2, 2, 2, 1, 2)  # у чатов добавляется кнопка топика
    if with_back and feed.kind != "dm":
        b.row(
            InlineKeyboardButton(
                text="◀️ К списку", callback_data=FeedCb(action="list").pack()
            )
        )
    return b.as_markup()


def feed_topics_kb(feed_id: int, topics: list[Topic], selected: set[int]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in topics:
        mark = "✅" if t.id in selected else "☐"
        b.button(
            text=f"{mark} {t.emoji} {t.title}".strip(),
            callback_data=FeedCb(action="ttog", id=feed_id, val=str(t.id)),
        )
    b.adjust(2)
    b.row(
        InlineKeyboardButton(
            text="✔️ Готово", callback_data=FeedCb(action="open", id=feed_id).pack()
        )
    )
    return b.as_markup()


def feed_times_kb(feed: Feed) -> InlineKeyboardMarkup:
    current = [f"{h:02d}:{m:02d}" for h, m in parse_times(feed.times)]
    b = InlineKeyboardBuilder()
    for t in current:
        b.button(text=f"🗑 {t}", callback_data=FeedCb(action="tdel", id=feed.id, val=t))
    b.adjust(3)
    presets = [t for t in TIME_PRESETS if t not in current]
    row = InlineKeyboardBuilder()
    for t in presets:
        row.button(text=f"➕ {t}", callback_data=FeedCb(action="tadd", id=feed.id, val=t))
    row.adjust(4)
    b.attach(row)
    b.row(
        InlineKeyboardButton(
            text="✍️ Своё время", callback_data=FeedCb(action="tcustom", id=feed.id).pack()
        ),
        InlineKeyboardButton(
            text="✔️ Готово", callback_data=FeedCb(action="open", id=feed.id).pack()
        ),
    )
    return b.as_markup()


def feed_days_kb(feed: Feed) -> InlineKeyboardMarkup:
    days = {int(x) for x in feed.days.split(",") if x != ""}
    b = InlineKeyboardBuilder()
    for i, name in enumerate(DAY_NAMES):
        mark = "✅" if i in days else "☐"
        b.button(
            text=f"{mark} {name}",
            callback_data=FeedCb(action="dtog", id=feed.id, val=str(i)),
        )
    b.adjust(4, 3)
    b.row(
        InlineKeyboardButton(
            text="Каждый день",
            callback_data=FeedCb(action="dpreset", id=feed.id, val="daily").pack(),
        ),
        InlineKeyboardButton(
            text="Будни",
            callback_data=FeedCb(action="dpreset", id=feed.id, val="weekdays").pack(),
        ),
        InlineKeyboardButton(
            text="Выходные",
            callback_data=FeedCb(action="dpreset", id=feed.id, val="weekend").pack(),
        ),
    )
    b.row(
        InlineKeyboardButton(
            text="✔️ Готово", callback_data=FeedCb(action="open", id=feed.id).pack()
        )
    )
    return b.as_markup()


def feed_period_kb(feed: Feed) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    default = params.get_int("digest_period_hours")
    for h in PERIOD_PRESETS:
        mark = "✅ " if feed.period_hours == h else ""
        b.button(text=f"{mark}{h} ч.", callback_data=FeedCb(action="setperiod", id=feed.id, val=str(h)))
    b.adjust(3)
    b.row(
        InlineKeyboardButton(
            text=("✅ " if feed.period_hours is None else "")
            + f"Как в настройках ({default} ч.)",
            callback_data=FeedCb(action="setperiod", id=feed.id, val="0").pack(),
        )
    )
    b.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=FeedCb(action="open", id=feed.id).pack()
        )
    )
    return b.as_markup()


def feed_items_kb(feed: Feed) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    default = params.get_int("items_per_topic")
    for n in ITEMS_PRESETS:
        mark = "✅ " if feed.items_per_topic == n else ""
        b.button(text=f"{mark}{n}", callback_data=FeedCb(action="setitems", id=feed.id, val=str(n)))
    b.adjust(6)
    b.row(
        InlineKeyboardButton(
            text=("✅ " if feed.items_per_topic is None else "")
            + f"Как в настройках ({default})",
            callback_data=FeedCb(action="setitems", id=feed.id, val="0").pack(),
        )
    )
    b.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=FeedCb(action="open", id=feed.id).pack()
        )
    )
    return b.as_markup()


def feed_language_kb(feed: Feed) -> InlineKeyboardMarkup:
    current = (feed.language or "").casefold()
    b = InlineKeyboardBuilder()
    for lang in LANGUAGE_PRESETS:
        mark = "✅ " if current == lang.casefold() else ""
        b.button(
            text=f"{mark}{lang.capitalize()}",
            callback_data=FeedCb(action="setlang", id=feed.id, val=lang),
        )
    b.adjust(2)
    b.row(
        InlineKeyboardButton(
            text=("✅ " if feed.language is None else "")
            + f"Как в настройках ({params.get_str('summary_language')})",
            callback_data=FeedCb(action="setlang", id=feed.id, val="-").pack(),
        )
    )
    b.row(
        InlineKeyboardButton(
            text="✍️ Другой язык",
            callback_data=FeedCb(action="langcustom", id=feed.id).pack(),
        ),
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=FeedCb(action="open", id=feed.id).pack()
        ),
    )
    return b.as_markup()


def feed_thread_kb(feed: Feed) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text="✍️ Указать топик", callback_data=FeedCb(action="threadset", id=feed.id)
    )
    if feed.thread_id:
        b.button(
            text="🚫 Убрать (писать в общий поток)",
            callback_data=FeedCb(action="threadclear", id=feed.id),
        )
    b.adjust(1)
    b.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=FeedCb(action="open", id=feed.id).pack()
        )
    )
    return b.as_markup()


def feed_filters_kb(feed: Feed, tags_on: int, sources_off: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text=f"🏷 Теги ({tags_on})" if tags_on else "🏷 Теги",
        callback_data=FeedFltCb(action="tags", id=feed.id, page=0),
    )
    b.button(
        text=f"📡 Источники ({sources_off})" if sources_off else "📡 Источники",
        callback_data=FeedFltCb(action="srcs", id=feed.id, page=0),
    )
    b.adjust(2)
    if tags_on or sources_off:
        b.row(
            InlineKeyboardButton(
                text="♻️ Снять все фильтры",
                callback_data=FeedFltCb(action="reset", id=feed.id).pack(),
            )
        )
    b.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=FeedCb(action="open", id=feed.id).pack()
        )
    )
    return b.as_markup()


def feed_tags_kb(
    feed_id: int,
    tags: list[Tag],
    include: set[int],
    exclude: set[int],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    """Три состояния тега по кругу: ☐ не важен → ✅ только он → 🚫 скрыть."""
    b = InlineKeyboardBuilder()
    for t in tags:
        mark = "✅" if t.id in include else "🚫" if t.id in exclude else "☐"
        b.button(
            text=f"{mark} {t.label}"[:32],
            callback_data=FeedFltCb(action="tag", id=feed_id, ref=t.id, page=page),
        )
    b.adjust(2)
    _pager(
        b, page, pages,
        lambda p: FeedFltCb(action="tags", id=feed_id, page=p).pack(),
    )
    b.row(
        InlineKeyboardButton(
            text="◀️ К фильтрам",
            callback_data=FeedFltCb(action="menu", id=feed_id).pack(),
        )
    )
    return b.as_markup()


def feed_sources_kb(
    feed_id: int, sources: list[Source], muted: set[int], page: int, pages: int
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for src in sources:
        mark = "🚫" if src.id in muted else "✅"
        b.button(
            text=f"{mark} {src.title or src.url}"[:60],
            callback_data=FeedFltCb(action="src", id=feed_id, ref=src.id, page=page),
        )
    b.adjust(1)
    _pager(
        b, page, pages,
        lambda p: FeedFltCb(action="srcs", id=feed_id, page=p).pack(),
    )
    b.row(
        InlineKeyboardButton(
            text="◀️ К фильтрам",
            callback_data=FeedFltCb(action="menu", id=feed_id).pack(),
        )
    )
    return b.as_markup()


def feed_delete_kb(feed_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Удалить площадку", callback_data=FeedCb(action="del_yes", id=feed_id))
    b.button(text="◀️ Отмена", callback_data=FeedCb(action="open", id=feed_id))
    b.adjust(1)
    return b.as_markup()


# --- Админка ---

def admin_menu_kb(pending: int, is_super: bool = True) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗂 Темы пула", callback_data=AdmCb(action="topics"))
    b.button(
        text=f"📥 Заявки ({pending})" if pending else "📥 Заявки",
        callback_data=AdmCb(action="reqs"),
    )
    b.button(text="📡 Источники", callback_data=AdmCb(action="srcs"))
    b.button(text="🏷 Теги", callback_data=TagCb(action="admin", page=0))
    b.button(text="📣 Все площадки", callback_data=AdmCb(action="feeds"))
    b.button(text="🎛 Параметры", callback_data=AdmCb(action="params"))
    b.button(text="📊 Статистика", callback_data=AdmCb(action="stats"))
    b.button(text="🔄 Собрать новости", callback_data=AdmCb(action="ingest"))
    b.button(text="♻️ Переразложить темы", callback_data=AdmCb(action="reclass"))
    b.button(text="🧠 Пересобрать саммари", callback_data=AdmCb(action="resum"))
    b.button(text="🔁 Перечитать статьи", callback_data=AdmCb(action="reread"))
    b.adjust(2, 2, 2, 2, 2)
    b.row(
        InlineKeyboardButton(
            text="👑 Супер-админы", callback_data=AdmCb(action="admins").pack()
        )
    )
    return b.as_markup()


def admin_tags_kb(tags: list[Tag], page: int, pages: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in tags:
        mark = "⏸" if t.hidden else tagging.KINDS.get(t.kind, ("", "🏷"))[1]
        b.button(
            text=f"{mark} {t.label} · {t.uses}"[:40],
            callback_data=TagCb(action="open", id=t.id, page=page),
        )
    b.adjust(2)
    _pager(b, page, pages, lambda p: TagCb(action="admin", page=p).pack())
    b.row(
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack())
    )
    return b.as_markup()


def admin_tag_kb(tag: Tag, page: int = 0) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text="👁 Показать" if tag.hidden else "⏸ Скрыть",
        callback_data=TagCb(action="hide", id=tag.id, page=page),
    )
    b.button(text="🔀 Вид тега", callback_data=TagCb(action="kind", id=tag.id, page=page))
    b.button(text="🔗 Склеить с другим", callback_data=TagCb(action="merge", id=tag.id, page=page))
    b.adjust(2, 1)
    b.row(
        InlineKeyboardButton(
            text="◀️ К тегам", callback_data=TagCb(action="admin", page=page).pack()
        )
    )
    return b.as_markup()


def admin_back_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="◀️ В админку", callback_data=AdmCb(action="menu"))
    return b.as_markup()


def admin_topics_kb(topics: list[Topic]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in topics:
        mark = "✅" if t.enabled else "⏸"
        b.button(text=f"{mark} {t.emoji} {t.title}".strip(), callback_data=AdmCb(action="topic", id=t.id))
    b.adjust(2)
    b.row(
        InlineKeyboardButton(text="➕ Новая тема", callback_data=AdmCb(action="tnew").pack()),
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack()),
    )
    return b.as_markup()


def admin_topic_kb(topic: Topic) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✏️ Название", callback_data=AdmCb(action="tname", id=topic.id))
    b.button(text="🔤 Ключевые слова", callback_data=AdmCb(action="tkw", id=topic.id))
    b.button(
        text="⏸ Выключить" if topic.enabled else "✅ Включить",
        callback_data=AdmCb(action="ttog", id=topic.id),
    )
    b.button(text="🗑 Удалить", callback_data=AdmCb(action="tdel", id=topic.id))
    b.adjust(2, 2)
    b.row(
        InlineKeyboardButton(text="◀️ К темам", callback_data=AdmCb(action="topics").pack())
    )
    return b.as_markup()


def admin_topic_delete_kb(topic_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Удалить тему", callback_data=AdmCb(action="tdel_yes", id=topic_id))
    b.button(text="◀️ Отмена", callback_data=AdmCb(action="topic", id=topic_id))
    b.adjust(1)
    return b.as_markup()


def admin_sources_kb(
    sources: list[Source], page: int = 0, pages: int = 1
) -> InlineKeyboardMarkup:
    """Список источников страницами: их заводят пачкой, и на сотне кнопок
    Telegram отказался бы рисовать клавиатуру целиком."""
    b = InlineKeyboardBuilder()
    for src in sources:
        mark = "⚠️" if src.last_error else ("✅" if src.enabled else "⏸")
        b.button(
            text=f"{mark} {src.title or src.url}"[:60],
            callback_data=AdmCb(action="src", id=src.id, page=page),
        )
    b.adjust(1)
    _pager(b, page, pages, lambda p: AdmCb(action="srcs", page=p).pack())
    b.row(
        InlineKeyboardButton(text="➕ Добавить", callback_data=AdmCb(action="snew").pack()),
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack()),
    )
    return b.as_markup()


def admin_source_kb(src: Source, page: int = 0) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text="⏸ Выключить" if src.enabled else "✅ Включить",
        callback_data=AdmCb(action="stog", id=src.id, page=page),
    )
    b.button(text="🗑 Удалить", callback_data=AdmCb(action="sdel", id=src.id, page=page))
    b.adjust(2)
    b.row(
        InlineKeyboardButton(
            text="◀️ К источникам",
            callback_data=AdmCb(action="srcs", page=page).pack(),
        )
    )
    return b.as_markup()


def admin_source_delete_kb(src_id: int, page: int = 0) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text="🗑 Удалить источник",
        callback_data=AdmCb(action="sdel_yes", id=src_id, page=page),
    )
    b.button(text="◀️ Отмена", callback_data=AdmCb(action="src", id=src_id, page=page))
    b.adjust(1)
    return b.as_markup()


def admin_params_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for spec in params.SPECS:
        b.button(
            text=f"{spec.title}: {params.display(spec.key)}"[:60],
            callback_data=ParamCb(action="open", key=spec.key),
        )
    b.adjust(1)
    b.row(
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack())
    )
    return b.as_markup()


def param_kb(key: str) -> InlineKeyboardMarkup:
    spec = params.BY_KEY[key]
    b = InlineKeyboardBuilder()
    if spec.kind == "bool":
        b.button(
            text="🔁 Переключить", callback_data=ParamCb(action="toggle", key=key)
        )
    else:
        b.button(text="✏️ Изменить", callback_data=ParamCb(action="edit", key=key))
    b.button(text="↩️ По умолчанию", callback_data=ParamCb(action="reset", key=key))
    b.adjust(2)
    b.row(
        InlineKeyboardButton(text="◀️ К параметрам", callback_data=AdmCb(action="params").pack())
    )
    return b.as_markup()


def admin_feeds_kb(feeds: list[Feed]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for f in feeds:
        mark = "✅" if f.enabled else "⏸"
        kind = "👤" if f.kind == "dm" else "📣"
        title = f.chat_title or str(f.chat_id)
        b.button(text=f"{mark}{kind} {title}"[:60], callback_data=FeedCb(action="open", id=f.id))
    b.adjust(1)
    b.row(
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack())
    )
    return b.as_markup()

