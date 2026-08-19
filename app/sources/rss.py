"""Разбор RSS 2.0 / Atom без внешних зависимостей (xml.etree)."""
import html
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from . import RawItem, http_get

log = logging.getLogger(__name__)

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[ \t ]+")
BODY_LIMIT = 2000


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child(el, *names: str):
    wanted = {n.lower() for n in names}
    for c in el:
        if _local(c.tag) in wanted:
            return c
    return None


def _text(el, *names: str) -> str:
    c = _child(el, *names)
    if c is None or c.text is None:
        return ""
    return c.text.strip()


def clean(raw: str) -> str:
    """HTML-разметка ленты → плоский текст."""
    if not raw:
        return ""
    text = TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = WS_RE.sub(" ", text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip()).strip()


def parse_date(raw: str) -> datetime:
    raw = (raw or "").strip()
    if raw:
        try:
            dt = parsedate_to_datetime(raw)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, IndexError):
            pass
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _entry_link(entry) -> str:
    link = _text(entry, "link")
    if link:
        return link
    for c in entry:
        if _local(c.tag) == "link":
            href = c.get("href")
            rel = (c.get("rel") or "alternate").lower()
            if href and rel == "alternate":
                return href
    for c in entry:
        if _local(c.tag) == "link" and c.get("href"):
            return c.get("href")
    guid = _text(entry, "guid", "id")
    return guid if guid.startswith("http") else ""


def feed_title(root) -> str:
    channel = _child(root, "channel") or root
    return clean(_text(channel, "title"))[:128]


def parse(xml_text: str, limit: int) -> tuple[str, list[RawItem]]:
    """(заголовок ленты, элементы). Бросает ElementTree.ParseError на мусоре."""
    root = ElementTree.fromstring(xml_text.strip())
    title = feed_title(root)
    items: list[RawItem] = []
    for entry in root.iter():
        if _local(entry.tag) not in ("item", "entry"):
            continue
        url = _entry_link(entry).strip()
        name = clean(_text(entry, "title"))
        if not url or not name:
            continue
        body = clean(
            _text(entry, "description", "summary")
            or _text(entry, "encoded", "content")
        )
        published = parse_date(
            _text(entry, "pubdate", "published", "updated", "date")
        )
        items.append(
            RawItem(
                url=url,
                title=name[:400],
                body=body[:BODY_LIMIT],
                published_at=published,
            )
        )
        if len(items) >= limit:
            break
    return title, items


async def fetch(url: str, limit: int = 40) -> tuple[str, list[RawItem]]:
    """Скачивает и разбирает ленту. Бросает RuntimeError с понятной причиной."""
    try:
        text = await http_get(url)
    except Exception as e:  # сетевые ошибки aiohttp
        raise RuntimeError(f"сеть: {e}") from e
    if text is None:
        raise RuntimeError("источник ответил не 200")
    try:
        return parse(text, limit)
    except ElementTree.ParseError as e:
        raise RuntimeError(f"не похоже на RSS/Atom: {e}") from e


async def probe(url: str) -> tuple[str, int] | None:
    """Проверка ленты при добавлении источника: (заголовок, число элементов)."""
    try:
        title, items = await fetch(url, limit=10)
    except RuntimeError as e:
        log.info("Лента %s не прошла проверку: %s", url, e)
        return None
    if not items:
        return None
    return title or url, len(items)
