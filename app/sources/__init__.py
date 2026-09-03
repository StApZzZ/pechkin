"""Источники новостей: RSS/Atom-ленты и публичные Telegram-каналы."""
import asyncio
import ipaddress
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger(__name__)

# Хосты Telegram: и веб-превью канала (t.me/s/<канал>), и ссылка на пост.
TG_HOSTS = ("t.me", "telegram.me", "telegram.dog")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.8",
}


@dataclass
class RawItem:
    url: str
    title: str
    body: str
    published_at: datetime


async def http_get(url: str, timeout: int = 25) -> str | None:
    """GET с текстовым ответом. None — если статус не 200."""
    ct = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=ct) as http:
        async with http.get(url, headers=HEADERS, allow_redirects=True) as r:
            if r.status != 200:
                return None
            return await r.text(errors="replace")


# Куда пользовательская ссылка вести не должна: адрес внутри сети, где стоит
# бот, — это не источник новостей, а способ посмотреть чужими глазами. Проверка
# грубая (редирект она не догоняет), но отсекает и localhost, и метаданные
# облака, а дальше стоит модерация: без одобрения админа адрес не опрашивается.
LOCAL_SUFFIXES = (".local", ".internal", ".localdomain", ".home", ".lan")
ALLOWED_PORTS = (80, 443, None)


def safe_url(url: str) -> bool:
    """Годится ли ссылка как источник, предложенный пользователем.

    Адрес приходит от человека, поэтому разбор целиком в try: urlsplit падает
    и на «http://[::1/», и на порте, который не число, — а падать посреди
    заявки бот не должен.
    """
    try:
        parts = urlsplit((url or "").strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if parts.port not in ALLOWED_PORTS:
            return False
        host = parts.hostname.lower().rstrip(".")
    except ValueError:
        return False
    if host in ("localhost", "localhost6") or host.endswith(LOCAL_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host  # доменное имя: точка обязательна
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


# Сколько адресов проверяем одновременно, когда их прислали пачкой. Проверка
# лезет в сеть, и последовательно дюжину каналов приходится ждать минуту, а
# всей пачкой — секунды. Больше пяти — и бот стучится в t.me как сканер.
PROBE_CONCURRENCY = 5
# Больше адресов за одно сообщение не берём: и проверка растянется, и отчёт по
# ней перестанет влезать в сообщение Telegram.
MAX_REFS = 30

SPLIT_RE = re.compile(r"[\s,;]+")
# Чем адрес обрастает в переписке: скобки, кавычки, точка в конце фразы.
TRIM = " \t.,;:!?()[]<>«»\"'"


def split_refs(text: str) -> list[str]:
    """Сообщение с адресами → список адресов, без повторов и в порядке ввода.

    Пачку присылают как придётся: по одному в строке, через запятую, вперемешку
    ссылок и @упоминаний. Повторы одного и того же канала в разной записи
    (@durov и https://t.me/durov) здесь не видны — их отсеет уже проверка на
    нормализованном адресе.
    """
    out: list[str] = []
    seen: set[str] = set()
    for chunk in SPLIT_RE.split(text or ""):
        chunk = chunk.strip(TRIM)
        if not chunk or chunk.lower() in seen:
            continue
        seen.add(chunk.lower())
        out.append(chunk)
    return out


def parse_ref(raw: str) -> tuple[str, str] | None:
    """Один адрес → (вид, что запоминаем) либо None, если это не адрес.

    Telegram-канал распознаётся раньше http-ветки, и это главное: t.me —
    обычный https-адрес, поэтому ссылка на канал без такой проверки уезжала бы
    в разбор RSS и всякий раз оказывалась «не лентой». Пользователь же делится
    каналом именно ссылкой, а не @упоминанием.
    """
    from . import telegram

    raw = (raw or "").strip()
    if not raw:
        return None
    name = telegram.normalize(raw)
    if name:
        return "tg", name
    if telegram.is_link(raw):
        return None  # адрес про Telegram, но публичного канала за ним нет
    if raw.lower().startswith(("http://", "https://")):
        return "rss", raw
    if "." in raw and " " not in raw:
        # ссылку часто присылают без схемы: example.com/feed.xml
        return "rss", "https://" + raw.removeprefix("//")
    return None


async def probe(raw: str, strict: bool = False) -> tuple[str, str, str, int] | None:
    """Проверка адреса при добавлении источника.

    Возвращает (вид, нормализованный адрес, заголовок, сколько нашлось) либо
    None, если адрес не отвечает или это не лента. strict — адрес прислал
    пользователь, а не админ: тогда ещё и проверяем, куда он ведёт.
    """
    from . import rss, telegram

    ref = parse_ref(raw)
    if ref is None:
        return None
    kind, url = ref
    if kind == "tg":
        found = await telegram.probe(url)
        return ("tg", url, found[0], found[1]) if found else None
    if strict and not safe_url(url):
        return None
    found = await rss.probe(url)
    return ("rss", url, found[0], found[1]) if found else None


async def probe_many(
    raws: list[str], strict: bool = False
) -> list[tuple[str, tuple[str, str, str, int] | None]]:
    """Проверка пачки адресов: [(как прислали, результат probe)] в том же порядке.

    Порядок важен: по нему собирается отчёт, и человек видит свой список, а не
    тот, в котором ленты успели ответить.
    """
    gate = asyncio.Semaphore(PROBE_CONCURRENCY)

    async def guarded(raw: str) -> tuple[str, str, str, int] | None:
        async with gate:
            try:
                return await probe(raw, strict=strict)
            except Exception as e:  # чужой адрес может уронить проверку чем угодно
                log.info("Адрес %s не прошёл проверку: %s", raw, e)
                return None

    found = await asyncio.gather(*(guarded(raw) for raw in raws))
    return list(zip(raws, found))
