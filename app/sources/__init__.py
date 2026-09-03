"""Источники новостей: RSS/Atom-ленты и публичные Telegram-каналы."""
import ipaddress
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import aiohttp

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


async def probe(raw: str, strict: bool = False) -> tuple[str, str, str, int] | None:
    """Проверка адреса при добавлении источника.

    Возвращает (вид, нормализованный адрес, заголовок, сколько нашлось) либо
    None, если адрес не отвечает или это не лента. strict — адрес прислал
    пользователь, а не админ: тогда ещё и проверяем, куда он ведёт.
    """
    from . import rss, telegram

    raw = (raw or "").strip()
    if raw.lower().startswith("http"):
        if strict and not safe_url(raw):
            return None
        found = await rss.probe(raw)
        return ("rss", raw, found[0], found[1]) if found else None
    url = telegram.normalize(raw)
    if not url or "/" in url or len(url) < 3:
        return None
    found = await telegram.probe(url)
    return ("tg", url, found[0], found[1]) if found else None
