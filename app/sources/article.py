"""Вычитывание полного текста новости по её ссылке.

Лента отдаёт анонс: два абзаца, нередко с обрезанным на полуслове предложением.
Заголовок и суть, написанные по такому анонсу, анонс же и пересказывают. Поэтому
перед разбором бот идёт по ссылке и вынимает текст статьи целиком — из него ИИ
пишет уже свой заголовок и своё краткое содержание.

Разбор эвристический и на bs4: готовые библиотеки извлечения тянут за собой lxml
и заметно утяжеляют образ, а на вёрстке новостных сайтов выигрывают немного.
Не получилось вынуть текст — возвращаем None, и разбор идёт по анонсу из ленты:
выпуск важнее полноты текста.
"""
import logging
import re
from urllib.parse import urlsplit

import aiohttp
from bs4 import BeautifulSoup

from . import HEADERS

log = logging.getLogger(__name__)

# Страница целиком в память не читается: у новостных сайтов бывают мегабайты
# разметки и рекламных скриптов, а нужен из них десяток абзацев.
MAX_BYTES = 1_500_000
TIMEOUT = 20
# Короче этого текст не считается статьёй: столько выдаёт «страница-заглушка»,
# согласие на куки или пейволл. Лучше вернуть None и разобрать анонс из ленты,
# чем скормить ИИ «Подпишитесь, чтобы читать дальше».
MIN_CHARS = 260
STORE_LIMIT = 20_000  # сколько символов кладём в базу

# Теги, которые к тексту статьи отношения не имеют ни на одном сайте.
DROP_TAGS = (
    "script", "style", "noscript", "template", "svg", "canvas", "form",
    "nav", "header", "footer", "aside", "iframe", "button", "select",
)
# Блоки-спутники статьи: комментарии, «читайте также», подписки, баннеры.
JUNK_RE = re.compile(
    r"comment|sidebar|side-bar|banner|promo|advert|adsbygoogle|related|share|"
    r"social|subscribe|newsletter|cookie|paywall|breadcrumb|pagination|"
    r"footer|header|menu|nav|widget|popup|modal|teaser|recommend",
    re.IGNORECASE,
)
BLOCK_TAGS = ("p", "li", "blockquote", "h2", "h3", "h4", "pre")
WS_RE = re.compile(r"[ \t ]+")


def _drop_noise(soup: BeautifulSoup) -> None:
    for el in soup.find_all(DROP_TAGS):
        el.decompose()
    for el in soup.find_all(attrs={"class": JUNK_RE}):
        el.decompose()
    for el in soup.find_all(attrs={"id": JUNK_RE}):
        el.decompose()


def _link_density(node) -> float:
    """Доля текста внутри ссылок. У списка анонсов она под единицу, у статьи — мала."""
    total = len(node.get_text(" ", strip=True))
    if not total:
        return 1.0
    linked = sum(len(a.get_text(" ", strip=True)) for a in node.find_all("a"))
    return linked / total


def _score(node) -> int:
    """Вес кандидата — суммарная длина его абзацев, со скидкой за ссылки."""
    paragraphs = node.find_all("p")
    if not paragraphs:
        return 0
    weight = sum(len(p.get_text(" ", strip=True)) for p in paragraphs)
    density = _link_density(node)
    if density > 0.5:
        weight = int(weight * (1 - density))
    return weight


def _best_container(soup: BeautifulSoup):
    """Самый «текстовый» блок страницы.

    Сначала пробуем разметку, которую сайт указал сам (article, main,
    role=main, itemprop=articleBody), и только если её нет или она пуста —
    перебираем контейнеры по весу абзацев.
    """
    marked = []
    marked += soup.find_all("article")
    marked += soup.find_all("main")
    marked += soup.find_all(attrs={"role": "main"})
    marked += soup.find_all(attrs={"itemprop": "articleBody"})
    best, best_score = None, 0
    for node in marked:
        score = _score(node)
        if score > best_score:
            best, best_score = node, score
    if best_score >= MIN_CHARS:
        return best
    for node in soup.find_all(("div", "section", "td", "body")):
        score = _score(node)
        if score > best_score:
            best, best_score = node, score
    return best


def _collect(node) -> str:
    """Абзацы, пункты списков и подзаголовки блока — по строке на каждый.

    Вложенные блоки пропускаем: иначе текст внешнего <li> приезжает вторым
    экземпляром вместе с текстом вложенного в него <p>.
    """
    lines: list[str] = []
    for el in node.find_all(BLOCK_TAGS):
        if el.find(BLOCK_TAGS) is not None:
            continue
        text = WS_RE.sub(" ", el.get_text(" ", strip=True)).strip()
        if len(text) >= 2:
            lines.append(text)
    if not lines:
        text = WS_RE.sub(" ", node.get_text("\n", strip=True))
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        # один и тот же абзац часто лежит и в статье, и в её кратком описании
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return "\n".join(out)


def _meta_fallback(soup: BeautifulSoup) -> str:
    """Хоть что-то осмысленное, если абзацев на странице не нашлось."""
    for attrs in (
        {"property": "og:description"},
        {"name": "description"},
        {"name": "twitter:description"},
    ):
        el = soup.find("meta", attrs=attrs)
        if el is not None and el.get("content"):
            return WS_RE.sub(" ", el["content"]).strip()
    return ""


def extract(html_text: str) -> str:
    """Текст статьи из HTML-страницы. Пустая строка — вынуть не удалось."""
    if not html_text:
        return ""
    soup = BeautifulSoup(html_text, "html.parser")
    _drop_noise(soup)
    node = _best_container(soup)
    text = _collect(node) if node is not None else ""
    if len(text) < MIN_CHARS:
        meta = _meta_fallback(soup)
        if len(meta) > len(text):
            text = meta
    return text[:STORE_LIMIT]


def is_fetchable(url: str) -> bool:
    """Только http(s) и только не-телеграм: у постов канала текст уже полный.

    Кривой адрес — не ошибка, а «читать нечего»: urlsplit умеет падать на
    незакрытой скобке IPv6, и ронять из-за этого проход сбора незачем.
    """
    try:
        parts = urlsplit((url or "").strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        host = parts.hostname.lower()
    except ValueError:
        return False
    return host not in ("t.me", "telegram.me", "telegram.dog")


async def download(url: str, timeout: int = TIMEOUT) -> str:
    """HTML страницы. RuntimeError — с понятной причиной для колонки read_error."""
    ct = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=ct) as http:
            async with http.get(url, headers=HEADERS, allow_redirects=True) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                kind = (r.headers.get("Content-Type") or "").lower()
                if kind and "html" not in kind and "xml" not in kind:
                    raise RuntimeError(f"не страница ({kind.split(';')[0]})")
                raw = await r.content.read(MAX_BYTES)
                encoding = r.charset or "utf-8"
    except RuntimeError:
        raise
    except Exception as e:  # сетевые ошибки aiohttp, битые редиректы, TLS
        raise RuntimeError(f"сеть: {type(e).__name__}: {e}"[:180]) from e
    try:
        return raw.decode(encoding, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


async def fetch(url: str, timeout: int = TIMEOUT) -> str:
    """Полный текст новости по ссылке. RuntimeError — почему не вышло."""
    if not is_fetchable(url):
        raise RuntimeError("ссылку не читаем")
    text = extract(await download(url, timeout))
    if len(text) < MIN_CHARS:
        raise RuntimeError("на странице не нашлось текста статьи")
    return text
