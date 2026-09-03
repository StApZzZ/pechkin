"""Общие помощники хендлеров: права, карточки, безопасное редактирование."""
import html
import logging
import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from .. import db, params
from ..config import settings
from ..db import repo
from ..db.models import Feed, NewsItem, Topic
from ..digest import feed_items_per_topic, feed_language, feed_period
from ..timeutil import fmt_local, humanize_days, parse_times

log = logging.getLogger(__name__)


# t.me/c/<внутренний id>/<топик>[/<сообщение>] и t.me/<username>/<топик>[/…]
TOPIC_LINK_RE = re.compile(
    r"t\.me/(?:c/(?P<internal>\d+)|(?P<username>[A-Za-z]\w{3,31}))/(?P<thread>\d+)"
)


def parse_topic_ref(text: str) -> tuple[int | None, int | None]:
    """(chat_id, thread_id) из ссылки на топик либо из голого номера.

    chat_id возвращается только для ссылок вида t.me/c/… — по ним видно, в тот
    ли чат целится пользователь.
    """
    text = (text or "").strip()
    if text.isdigit():
        return None, int(text)
    m = TOPIC_LINK_RE.search(text)
    if m is None:
        return None, None
    chat_id = int(f"-100{m.group('internal')}") if m.group("internal") else None
    return chat_id, int(m.group("thread"))


async def reply_in_dm(message, text: str, markup=None) -> bool:
    """Отвечает в личку тому, кто написал в чат. False — личка недоступна.

    Всё, что не новости, живёт в личке: чат не должен превращаться в панель
    управления ботом.
    """
    try:
        await message.bot.send_message(message.from_user.id, text, reply_markup=markup)
        return True
    except Exception as e:
        log.info("Личка пользователя %s недоступна: %s", message.from_user.id, e)
        return False


async def erase(message) -> bool:
    """Убирает сообщение из чата. Требует у бота права удалять сообщения."""
    try:
        await message.delete()
        return True
    except Exception as e:
        log.info("Не удалось удалить сообщение в чате %s: %s", message.chat.id, e)
        return False


def is_super(user_id: int) -> bool:
    """Супер-админ — только из .env: он распоряжается самим ботом."""
    return user_id in settings.super_admins


def super_admin_ids() -> list[int]:
    return sorted(settings.super_admins)


async def notify_admins(
    bot: Bot, text: str, markup: InlineKeyboardMarkup | None = None
) -> None:
    for uid in super_admin_ids():
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except Exception as e:
            log.info("Не доставлено супер-админу %s: %s", uid, e)


def can_manage_feed(user_id: int, feed: Feed) -> bool:
    """Право настраивать площадку.

    Настройками бота в чате распоряжается тот, кто его туда добавил, — и
    больше никто, кроме супер-админов. Остальные админы чата управляют чатом,
    а не ботом: иначе любой из них мог бы переписать чужое расписание.
    """
    if is_super(user_id) or feed.owner_id == user_id:
        return True
    return feed.kind == "dm" and feed.chat_id == user_id


async def is_chat_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    """Админ ли пользователь в самом Telegram-чате — проверка при заведении
    площадки: подключить бота к чату может только его администратор."""
    if is_super(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception:
        return False
    return member.status in ("creator", "administrator")


async def feed_owner_name(bot: Bot, feed: Feed) -> str:
    """Как назвать владельца площадки в отказе «нет прав»."""
    async with db.session() as s:
        user = await repo.get_user_row(s, feed.owner_id)
    if user and user.username:
        return f"@{user.username}"
    if user and user.first_name:
        return html.escape(user.first_name)
    return f"<code>{feed.owner_id}</code>"


def topics_line(topics: list[Topic]) -> str:
    if not topics:
        return "не выбраны"
    return ", ".join(f"{t.emoji} {html.escape(t.title)}".strip() for t in topics)


def feed_card_text(feed: Feed, topics: list[Topic]) -> str:
    title = feed.chat_title or ("Личная сводка" if feed.kind == "dm" else str(feed.chat_id))
    icon = "👤" if feed.kind == "dm" else "📣"
    times = ", ".join(f"{h:02d}:{m:02d}" for h, m in parse_times(feed.times)) or "—"
    period_note = "" if feed.period_hours else " (общий)"
    items_note = "" if feed.items_per_topic else " (общий)"
    lines = [
        f"{icon} <b>{html.escape(title)}</b>",
    ]
    if feed.kind != "dm":
        thread = f" · топик <code>{feed.thread_id}</code>" if feed.thread_id else ""
        lines.append(f"ID чата: <code>{feed.chat_id}</code>{thread}")
    lines += [
        "",
        f"🗂 Темы ({len(topics)}): {topics_line(topics)}",
        f"🕓 Время: {times} ({settings.tz_name})",
        f"📅 Дни: {humanize_days(feed.days)}",
        (
            f"⏱ Период: {feed_period(feed)} ч.{period_note} · "
            f"🔢 Новостей в теме: {feed_items_per_topic(feed)}{items_note}"
        ),
        f"🌐 Язык саммари: {html.escape(feed_language(feed))}"
        + ("" if feed.language else " (общий)"),
        f"Статус: {'✅ включена' if feed.enabled else '⏸ выключена'}",
        f"Следующий выпуск: {fmt_local(feed.next_run_at) if feed.enabled else '—'}",
        f"Последний выпуск: {fmt_local(feed.last_run_at)}",
    ]
    return "\n".join(lines)


def news_line(
    index: int, item: NewsItem, show_summary: bool = True, tags: list | None = None
) -> str:
    """Новость в списке лички.

    Заголовок — свой, написанный ботом по полному тексту статьи; заголовок
    источника остаётся по ссылке. Теги показываются всегда: именно по ним в
    личке скрывают неинтересное, и невидимый тег скрыть невозможно.
    """
    title = html.escape(" ".join(item.display_title.split())[:180])
    url = html.escape(item.url, quote=True)
    source = html.escape(item.source_title or "")
    when = fmt_local(item.published_at)
    text = f"{index}. <a href=\"{url}\">{title}</a>\n    <i>{source} · {when}</i>"
    if show_summary and item.summary:
        text += f"\n    {html.escape(' '.join(item.summary.split())[:220])}"
    marks = " · ".join(html.escape(t.label) for t in (tags or [])[:5])
    if marks:
        text += f"\n    🏷 <i>{marks}</i>"
    return text


async def safe_edit(
    cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None
) -> None:
    """edit_text, не падающий на «message is not modified» и на старых сообщениях."""
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            return
        try:
            await cb.message.answer(text, reply_markup=markup)
        except Exception:
            log.info("Не удалось обновить сообщение: %s", e)


async def replace_note(message, note, text: str, markup=None) -> None:
    """Отчёт вместо «проверяю…»: то сообщение убираем, отчёт присылаем новым.

    Проверка пачки адресов лезет в сеть и занимает секунды — без «проверяю»
    бот выглядит зависшим, а после отчёта эта строчка в чате уже мусор.
    Правкой на месте не обойтись: с отчётом возвращается клавиатура меню, а
    её Telegram в готовое сообщение не подставляет.
    """
    if note is not None:
        try:
            await note.delete()
        except Exception as e:
            log.info("Сообщение проверки не убралось: %s", e)
    await message.answer(text, reply_markup=markup)


def bot_link() -> str:
    return f"@{settings.bot_username}"


def period_hours() -> int:
    return params.get_int("digest_period_hours")
