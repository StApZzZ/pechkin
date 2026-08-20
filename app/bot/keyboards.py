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

from .. import params
from ..config import settings
from ..db.models import Feed, Source, Topic
from ..timeutil import DAY_NAMES, parse_times

BTN_NEWS = "📰 Новости"
BTN_DIGEST = "📬 Моя сводка"
BTN_TOPICS = "🧩 Мои темы"
BTN_PLACES = "📣 Площадки"
BTN_ADMIN = "⚙️ Админка"
BTN_HELP = "ℹ️ Помощь"
BTN_PICK_CHANNEL = "📢 Выбрать канал"
BTN_PICK_GROUP = "👥 Выбрать группу"
BTN_CANCEL = "✖️ Отмена"

MENU_TEXTS = {
    BTN_NEWS, BTN_DIGEST, BTN_TOPICS, BTN_PLACES, BTN_ADMIN, BTN_HELP, BTN_CANCEL,
}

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


# --- Главное меню ---

def main_menu(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_NEWS), KeyboardButton(text=BTN_DIGEST)],
        [KeyboardButton(text=BTN_TOPICS), KeyboardButton(text=BTN_PLACES)],
    ]
    last = [KeyboardButton(text=BTN_HELP)]
    if is_admin:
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

def news_topics_kb(topics: list[Topic], counts: dict[int, int]) -> InlineKeyboardMarkup:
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
    return b.as_markup()


def news_page_kb(
    topic_id: int, page: int, pages: int, mode: str, action: str = "topic"
) -> InlineKeyboardMarkup:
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
    b.row(
        InlineKeyboardButton(
            text="🗂 К темам", callback_data=NewsCb(action="topics").pack()
        )
    )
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
    if feed.kind != "dm":
        b.button(text="🧵 Топик форума", callback_data=FeedCb(action="thread", id=feed.id))
    b.button(text="▶️ Опубликовать сейчас", callback_data=FeedCb(action="run", id=feed.id))
    b.button(
        text="⏸ Выключить" if feed.enabled else "✅ Включить",
        callback_data=FeedCb(action="toggle", id=feed.id),
    )
    b.button(text="🗑 Удалить", callback_data=FeedCb(action="del", id=feed.id))
    if feed.kind == "dm":
        b.adjust(2, 2, 2, 1, 2)
    else:
        b.adjust(2, 2, 2, 1, 1, 2)  # у чатов добавляется кнопка топика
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


def feed_delete_kb(feed_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Удалить площадку", callback_data=FeedCb(action="del_yes", id=feed_id))
    b.button(text="◀️ Отмена", callback_data=FeedCb(action="open", id=feed_id))
    b.adjust(1)
    return b.as_markup()


# --- Админка ---

def admin_menu_kb(pending: int, is_super: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗂 Темы пула", callback_data=AdmCb(action="topics"))
    b.button(
        text=f"📥 Заявки ({pending})" if pending else "📥 Заявки",
        callback_data=AdmCb(action="reqs"),
    )
    b.button(text="📡 Источники", callback_data=AdmCb(action="srcs"))
    b.button(text="📣 Все площадки", callback_data=AdmCb(action="feeds"))
    b.button(text="🎛 Параметры", callback_data=AdmCb(action="params"))
    b.button(text="📊 Статистика", callback_data=AdmCb(action="stats"))
    b.button(text="🔄 Собрать новости", callback_data=AdmCb(action="ingest"))
    b.button(text="♻️ Переразложить темы", callback_data=AdmCb(action="reclass"))
    b.adjust(2, 2, 2, 2)
    if is_super:
        b.row(
            InlineKeyboardButton(
                text="👑 Админы", callback_data=AdmCb(action="admins").pack()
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


def admin_sources_kb(sources: list[Source]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for src in sources:
        mark = "⚠️" if src.last_error else ("✅" if src.enabled else "⏸")
        b.button(text=f"{mark} {src.title or src.url}"[:60], callback_data=AdmCb(action="src", id=src.id))
    b.adjust(1)
    b.row(
        InlineKeyboardButton(text="➕ Добавить", callback_data=AdmCb(action="snew").pack()),
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack()),
    )
    return b.as_markup()


def admin_source_kb(src: Source) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(
        text="⏸ Выключить" if src.enabled else "✅ Включить",
        callback_data=AdmCb(action="stog", id=src.id),
    )
    b.button(text="🗑 Удалить", callback_data=AdmCb(action="sdel", id=src.id))
    b.adjust(2)
    b.row(
        InlineKeyboardButton(text="◀️ К источникам", callback_data=AdmCb(action="srcs").pack())
    )
    return b.as_markup()


def admin_source_delete_kb(src_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Удалить источник", callback_data=AdmCb(action="sdel_yes", id=src_id))
    b.button(text="◀️ Отмена", callback_data=AdmCb(action="src", id=src_id))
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


def admin_admins_kb(admins) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for user in admins:
        if user.id in settings.super_admins:
            continue
        name = f"@{user.username}" if user.username else (user.first_name or str(user.id))
        b.button(text=f"🗑 {name} ({user.id})"[:60], callback_data=AdmCb(action="adel", id=user.id))
    b.adjust(1)
    b.row(
        InlineKeyboardButton(text="➕ Добавить админа", callback_data=AdmCb(action="aadd").pack()),
        InlineKeyboardButton(text="◀️ В админку", callback_data=AdmCb(action="menu").pack()),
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

