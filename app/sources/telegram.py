"""Публичные Telegram-каналы как источник — через веб-превью t.me/s/<username>.

MTProto-сессия и права администратора в канале не нужны; работают только
публичные каналы.
"""
import logging
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from . import RawItem, http_get

log = logging.getLogger(__name__)

MAX_PAGES = 2  # ~20 постов на страницу
BODY_LIMIT = 2000


def _normalize(username: str) -> str:
    username = username.strip().lower()
    for prefix in ("https://", "http://", "t.me/", "telegram.me/", "s/", "@"):
        username = username.removeprefix(prefix)
    return username.split("/")[0].split("?")[0]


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
    username = _normalize(username)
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
