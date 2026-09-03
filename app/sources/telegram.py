"""Публичные Telegram-каналы как источник — через веб-превью t.me/s/<username>.

MTProto-сессия и права администратора в канале не нужны; работают только
публичные каналы.
"""
import logging
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from . import TG_HOSTS, RawItem, http_get

log = logging.getLogger(__name__)

MAX_PAGES = 2  # ~20 постов на страницу
BODY_LIMIT = 2000

# Имя канала: буква, дальше буквы, цифры и подчёркивания. Телеграм требует от
# пяти символов, но у старых каналов бывает короче, поэтому нижняя граница
# мягкая: настоящую проверку делает probe — канала нет, источник не завели.
USERNAME_RE = re.compile(r"[a-z][a-z0-9_]{2,31}")

# Первый сегмент пути t.me, за которым публичного канала не бывает:
# приглашение в закрытый чат, внутренний id, служебные разделы. Принять их за
# имя канала нельзя, иначе бот завёл бы источник «joinchat» и ходил в никуда.
RESERVED = frozenset({
    "s", "c", "joinchat", "addlist", "addstickers", "addemoji", "addtheme",
    "proxy", "socks", "share", "iv", "login", "auth", "setlanguage",
    "confirmphone", "bg", "invoice", "giftcode", "boost", "contact",
})


def _username(name: str) -> str:
    """Голое имя → username в нижнем регистре либо пустая строка."""
    name = name.strip().lstrip("@").split("?", 1)[0].split("#", 1)[0].lower()
    if name in RESERVED or USERNAME_RE.fullmatch(name) is None:
        return ""
    return name


def _split_link(text: str) -> tuple[str, str]:
    """Ссылка → (хост, путь). Хост пустой — разобрать адрес не вышло."""
    if "//" not in text:
        text = "//" + text  # t.me/<канал> без схемы: чтобы urlsplit увидел хост
    try:
        parts = urlsplit(text)
    except ValueError:  # незакрытая скобка IPv6 и прочий мусор
        return "", ""
    return (parts.hostname or "").lower().removeprefix("www."), parts.path


def _from_link(text: str) -> str:
    """Ссылка → username канала. Пустая строка — ссылка ведёт не на канал."""
    host, path = _split_link(text)
    if host not in TG_HOSTS:
        return ""
    segments = [seg for seg in path.split("/") if seg]
    if segments and segments[0].lower() == "s":
        segments = segments[1:]  # t.me/s/<канал> — адрес самого веб-превью
    return _username(segments[0]) if segments else ""


def normalize(raw: str) -> str:
    """Что угодно про канал → его username.

    Ссылку на канал присылают в любом виде, и это основной способ поделиться
    каналом: https://t.me/<канал>, t.me/s/<канал>, telegram.me/<канал>/<пост>,
    tg://resolve?domain=<канал> — не только @упоминание и голое имя.

    Пустая строка значит «это не публичный канал»: приглашение в закрытый чат
    (t.me/+…, t.me/joinchat/…), t.me/c/<внутренний id>, служебный раздел или
    вообще не Telegram.
    """
    text = (raw or "").strip().strip("<>«»\"'")
    if not text:
        return ""
    if text.lower().startswith("tg:"):
        try:
            domain = parse_qs(urlsplit(text).query).get("domain", [""])[0]
        except ValueError:
            return ""
        return _username(domain)
    if "/" in text or "." in text:
        return _from_link(text)
    return _username(text)


def is_link(raw: str) -> bool:
    """Про Telegram ли адрес — даже если публичного канала за ним нет.

    Нужно, чтобы приглашение в закрытый чат не уехало в разбор RSS: оттуда оно
    вернётся невнятным «это не лента» вместо «канал не публичный», а заодно
    бот сходит по чужой ссылке за html-страницей приглашения.
    """
    text = (raw or "").strip().strip("<>«»\"'")
    if text.lower().startswith(("tg:", "@")):
        return True
    return _split_link(text)[0] in TG_HOSTS


def _parse_page(html_text: str, username: str) -> tuple[list[RawItem], int | None]:
    soup = BeautifulSoup(html_text, "html.parser")
    items: list[RawItem] = []
    min_id: int | None = None
    for w in soup.select(".tgme_widget_message"):
        data_post = w.get("data-post") or ""
        try:
            post_id = int(data_post.rsplit("/", 1)[1])
        except (IndexError, ValueError):
            continue
        min_id = post_id if min_id is None else min(min_id, post_id)
        time_el = w.select_one("time[datetime]")
        text_el = w.select_one(".tgme_widget_message_text")
        if time_el is None or text_el is None:
            continue
        try:
            published = datetime.fromisoformat(time_el["datetime"])
        except (ValueError, KeyError):
            published = datetime.now(timezone.utc)
        text = text_el.get_text("\n", strip=True)
        if not text:
            continue
        title = text.split("\n", 1)[0][:300]
        items.append(
            RawItem(
                url=f"https://t.me/{username}/{post_id}",
                title=title,
                body=text[:BODY_LIMIT],
                published_at=published,
            )
        )
    return items, min_id


async def fetch(username: str, limit: int = 40) -> tuple[str, list[RawItem]]:
    username = normalize(username)
    if not username:
        raise RuntimeError("это не адрес публичного Telegram-канала")
    collected: list[RawItem] = []
    before: int | None = None
    title = f"@{username}"
    for _ in range(MAX_PAGES):
        url = f"https://t.me/s/{username}"
        if before is not None:
            url += f"?before={before}"
        try:
            html_text = await http_get(url)
        except Exception as e:
            raise RuntimeError(f"сеть: {e}") from e
        if html_text is None:
            raise RuntimeError("канал недоступен или не публичный")
        if before is None:
            soup = BeautifulSoup(html_text, "html.parser")
            el = soup.select_one(".tgme_channel_info_header_title")
            if el is None:
                raise RuntimeError("это не публичный канал")
            title = el.get_text(strip=True)[:128]
        page_items, min_id = _parse_page(html_text, username)
        if not page_items:
            break
        collected = page_items + collected
        if len(collected) >= limit or min_id is None or min_id <= 1:
            break
        before = min_id
    collected.sort(key=lambda i: i.published_at, reverse=True)
    return title, collected[:limit]


async def probe(username: str) -> tuple[str, int] | None:
    try:
        title, items = await fetch(username, limit=10)
    except RuntimeError as e:
        log.info("Канал %s не прошёл проверку: %s", username, e)
        return None
    return title, len(items)
