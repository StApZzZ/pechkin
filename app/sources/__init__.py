"""Источники новостей: RSS/Atom-ленты и публичные Telegram-каналы."""
from dataclasses import dataclass
from datetime import datetime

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
