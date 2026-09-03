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
CHUNK = 64 * 1024
TIMEOUT = 20
# Короче этого текст не считается статьёй: столько выдаёт «страница-заглушка»,
# согласие на куки или пейволл. Лучше вернуть None и разобрать анонс из ленты,
# чем скормить ИИ «Подпишитесь, чтобы читать дальше».
MIN_CHARS = 260
STORE_LIMIT = 20_000  # сколько символов кладём в базу
# Насколько кандидат может уступить лучшему, чтобы его всё ещё предпочли за
# глубину: обёртка и статья внутри неё весят почти одинаково, нужна вторая.
CLOSE_ENOUGH = 0.9

# Теги, в которых текста статьи не бывает никогда.
NOISE_TAGS = (
    "script", "style", "noscript", "template", "svg", "canvas",
    "iframe", "button", "select",
)
# Теги-обвязка: обычно это меню и подвал, но не всегда. OpenNET, например,
# заворачивает статью в <form>, а иные — в <header>. Сносим их только когда
# в них лежит меньшинство текста страницы.
WRAP_TAGS = ("nav", "header", "footer", "aside", "form")
# Блоки-спутники статьи: комментарии, «читайте также», подписки, баннеры.
JUNK_RE = re.compile(
    r"comment|sidebar|side-bar|banner|promo|advert|adsbygoogle|related|share|"
    r"social|subscribe|newsletter|cookie|paywall|breadcrumb|pagination|"
    r"footer|header|menu|nav|widget|popup|modal|teaser|recommend|"
    r"about-author|author-bio|byline",
    re.IGNORECASE,
)
# Доля текста, начиная с которой блок считается не спутником статьи, а ею самой
MOSTLY = 0.5
BLOCK_TAGS = ("p", "li", "blockquote", "h2", "h3", "h4", "pre")
WS_RE = re.compile(r"[ \t ]+")


def _drop_tags(soup: BeautifulSoup) -> None:
    """Сносит скрипты и обвязку — но не то, в чём лежит сама страница."""
    for el in soup.find_all(NOISE_TAGS):
        el.decompose()
    whole = len(soup.get_text(" ", strip=True)) or 1
    for el in soup.find_all(WRAP_TAGS):
        if el.decomposed:
            continue
        if len(el.get_text(" ", strip=True)) > whole * MOSTLY:
            continue  # это не меню, а обёртка статьи
        el.decompose()


def _drop_junk(node) -> None:
    """Чистит мусор ВНУТРИ уже выбранного блока.

    Именно внутри, и только мелочь. Классы вроде `tm-page__main_has-sidebar`
    или `bdaia-header-default` висят на обёртках, в которых лежит сама статья:
    снос по совпадению подстроки уносил вместе с «мусором» всю страницу, и
    вычитывание не работало ни на одном крупном источнике.
    """
    whole = len(node.get_text(" ", strip=True)) or 1
    found = list(node.find_all(attrs={"class": JUNK_RE}))
    found += list(node.find_all(attrs={"id": JUNK_RE}))
    for el in found:
        if el.decomposed or el is node:
            continue
        # блок, в котором лежит половина текста, — это не «похожее»,
        # а сама статья: у неё просто неудачное имя класса
        if len(el.get_text(" ", strip=True)) > whole * MOSTLY:
            continue
        el.decompose()


def _link_density(node) -> float:
    """Доля текста внутри ссылок. У списка анонсов она под единицу, у статьи — мала."""
    total = len(node.get_text(" ", strip=True))
    if not total:
        return 1.0
    linked = sum(len(a.get_text(" ", strip=True)) for a in node.find_all("a"))
    return linked / total


def _score(node) -> int:
    """Вес кандидата — длина его текста со скидкой за ссылки.

    Абзацы и пункты списков считаются целиком, остальной текст — вполовину:
    у статьи он тоже есть (врезки, подписи, текст прямо в теге), но списком
    ссылок так не притвориться. Считать только `<p>` нельзя: половина сайтов
    (тот же Phoronix) абзацы в них не заворачивает, и статья получала ноль.
    """
    text = len(node.get_text(" ", strip=True))
    if not text:
        return 0
    rich = sum(len(el.get_text(" ", strip=True)) for el in node.find_all(("p", "li")))
    weight = min(rich, text) + max(0, text - rich) // 2
    density = _link_density(node)
    if density > 0.5:
        weight = int(weight * (1 - density))
    return weight


def _depth(node) -> int:
    return sum(1 for _ in node.parents)


def _pick(nodes) -> tuple[object | None, int]:
    """Лучший кандидат: с наибольшим весом, а среди сопоставимых — самый глубокий.

    Предок всегда весит не меньше потомка — он его содержит. Поэтому из
    близких по весу берём самый узкий блок: он и есть статья без обёрток.
    """
    ranked = [(score, node) for node in nodes if (score := _score(node)) > 0]
    if not ranked:
        return None, 0
    top = max(score for score, _ in ranked)
    close = [node for score, node in ranked if score >= top * CLOSE_ENOUGH]
    return max(close, key=_depth), top


def _best_container(soup: BeautifulSoup):
    """Самый «текстовый» блок страницы.

    Сначала пробуем разметку, которую сайт указал сам (article, main,
    role=main, itemprop=articleBody), и только если её нет или в ней пусто —
    перебираем контейнеры подряд.
    """
    marked = []
    marked += soup.find_all("article")
    marked += soup.find_all("main")
    marked += soup.find_all(attrs={"role": "main"})
    marked += soup.find_all(attrs={"itemprop": "articleBody"})
    best, score = _pick(marked)
    if best is not None and score >= MIN_CHARS:
        return best
    fallback, _ = _pick(soup.find_all(("div", "section", "td", "body")))
    return fallback or best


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
    # часть сайтов абзацы тегами не размечает — текст идёт голым, разделённый
    # <br>. Если по блокам собралось заметно меньше, чем есть в блоке,
    # берём его текст целиком: лучше лишняя строка, чем половина статьи
    whole = len(WS_RE.sub(" ", node.get_text(" ", strip=True)))
    if sum(len(ln) for ln in lines) < whole * 0.6:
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
    """Текст статьи из HTML-страницы. Пустая строка — вынуть не удалось.

    «Не удалось» — это и «нашлась пара слов»: короче MIN_CHARS текст статьёй не
    считается, и звать его так значит обмануть вызывающего.
    """
    if not html_text:
        return ""
    soup = BeautifulSoup(html_text, "html.parser")
    _drop_tags(soup)
    # блок выбирается ДО чистки мусорных классов: иначе снести можно обёртку,
    # в которой статья и лежит
    node = _best_container(soup)
    if node is not None:
        _drop_junk(node)
        text = _collect(node)
    else:
        text = ""
    if len(text) < MIN_CHARS:
        meta = _meta_fallback(soup)
        if len(meta) > len(text):
            text = meta
    return text[:STORE_LIMIT] if len(text) >= MIN_CHARS else ""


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


async def _read_capped(stream) -> bytes:
    """Тело ответа, но не больше MAX_BYTES.

    Читаем кусками сами, а не `stream.read(MAX_BYTES)`: тот отдаёт не N байт,
    а то, что уже успело прийти, — обычно первый пакет. Страница приезжала
    обрезанной на первых десятках килобайт, статьи в ней не оставалось, и
    вычитывание молча не работало ни на одном источнике.
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in stream.iter_chunked(CHUNK):
        chunks.append(chunk)
        size += len(chunk)
        if size >= MAX_BYTES:
            break
    return b"".join(chunks)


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
                raw = await _read_capped(r.content)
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
