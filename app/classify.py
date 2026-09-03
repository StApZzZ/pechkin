"""Разбор новости: свой заголовок, суть, темы и теги.

Основной путь — ИИ: одна пачка новостей за запрос, ответ JSON. На вход идёт
полный текст статьи, вычитанный по ссылке (app/sources/article.py), а не анонс
из ленты: по анонсу заголовок получается пересказом анонса.

Запасной путь — ключевые слова темы: работает без ключа ИИ и когда провайдер
лёг. Своего заголовка и тегов он не даёт — только темы и обрезанный текст в
качестве сути; выпуск от этого беднее, но выходит.
"""
import logging
import re
from dataclasses import dataclass, field

from . import ai, params, tags as tagging
from .db.models import Topic

log = logging.getLogger(__name__)

def system_prompt() -> str:
    return (
        "Ты — редактор ленты ИТ-новостей. Тебе дают список тем и тексты новостей. "
        "По каждой новости ты пишешь свой заголовок и её суть одной фразой "
        f"на языке «{params.get_str('summary_language')}», раскладываешь новость "
        "по темам, проставляешь теги и оцениваешь важность. "
        "Отвечаешь строго JSON без пояснений."
    )

# Схема ответа: codex требует её файлом (--output-schema), HTTP API получает
# текстом в системном промпте — так одна и та же форма ответа работает у всех.
SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "title": {"type": "string"},
                    "topics": {"type": "array", "items": {"type": "string"}},
                    "tags": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "kind": {"type": "string"},
                            },
                        },
                    },
                    "summary": {"type": "string"},
                    "importance": {"type": "integer"},
                },
            },
        }
    },
}

_WORD_EDGE = r"(?<![0-9a-zA-Zа-яёА-ЯЁ])"
MAX_FALLBACK_TOPICS = 2  # сколько тем максимум даёт разбор по ключевым словам
HEADLINE_LIMIT = 120


@dataclass
class Verdict:
    topic_ids: list[int] = field(default_factory=list)
    headline: str = ""
    summary: str = ""
    importance: int = 3
    # (slug, title, kind) — уже приведённые к канону app/tags.py
    tags: list[tuple[str, str, str]] = field(default_factory=list)


def _kw_pattern(keyword: str) -> re.Pattern | None:
    keyword = keyword.strip().lower()
    if not keyword:
        return None
    open_end = keyword.endswith("*")
    core = keyword.rstrip("*")
    if not core:
        return None
    parts = [re.escape(p) for p in core.split()]
    body = r"[\s\-]+".join(parts)
    tail = "" if open_end else r"(?![0-9a-zA-Zа-яёА-ЯЁ])"
    try:
        return re.compile(_WORD_EDGE + body + tail, re.IGNORECASE)
    except re.error:
        return None


_pattern_cache: dict[str, list[re.Pattern]] = {}


def topic_patterns(topic: Topic) -> list[re.Pattern]:
    key = f"{topic.id}:{len(topic.keywords or [])}:{hash(tuple(topic.keywords or ()))}"
    cached = _pattern_cache.get(key)
    if cached is None:
        cached = [p for p in (_kw_pattern(k) for k in (topic.keywords or [])) if p]
        _pattern_cache[key] = cached
    return cached


def short_summary(text: str, limit: int = 200) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in (". ", "! ", "? "):
        pos = cut.rfind(sep)
        if pos > limit // 2:
            return cut[: pos + 1].strip()
    return cut.rsplit(" ", 1)[0] + "…"


def match_by_keywords(title: str, body: str, topics: list[Topic]) -> Verdict:
    haystack = f"{title}\n{body}".lower()
    hits: list[tuple[int, int]] = []
    for topic in topics:
        count = sum(1 for p in topic_patterns(topic) if p.search(haystack))
        if count:
            hits.append((count, topic.id))
    hits.sort(reverse=True)
    importance = 3 if not hits else min(5, 2 + hits[0][0])
    # без ИИ совпадений по словам обычно много и они шумные: оставляем
    # только сильнейшие темы, иначе новость попадёт разом во все разделы
    best = hits[0][0] if hits else 0
    chosen = [tid for count, tid in hits if count * 2 >= best][:MAX_FALLBACK_TOPICS]
    return Verdict(
        topic_ids=chosen,
        summary=short_summary(body or title),
        importance=importance,
    )


def item_text(item) -> str:
    """Текст новости для разбора: вычитанная статья, иначе анонс из ленты."""
    article = (getattr(item, "article", "") or "").strip()
    return article or (getattr(item, "body", "") or "")


def _kinds_line() -> str:
    return ", ".join(f"{k} — {title.lower()}" for k, (title, _) in tagging.KINDS.items())


def _build_prompt(items, topics: list[Topic]) -> str:
    limit = max(400, params.get_int("article_chars"))
    max_tags = max(1, params.get_int("max_tags_per_item"))
    lines = ["Темы:"]
    for t in topics:
        kw = ", ".join(str(k).rstrip("*") for k in (t.keywords or [])[:14])
        lines.append(f"- t{t.id} — {t.title}" + (f" (о чём: {kw})" if kw else ""))
    lines.append("\nНовости:")
    for idx, item in enumerate(items):
        source = getattr(item, "source_title", "") or ""
        body = " ".join(item_text(item).split())[:limit]
        head = f"[{idx}] Заголовок источника: {item.title}"
        if source:
            head += f"\nИсточник: {source}"
        lines.append(f"{head}\nТекст:\n{body}")
    lines.append(
        f"\nЗаголовок и суть пиши на языке «{params.get_str('summary_language')}» "
        "независимо от языка исходной новости."
        "\nВерни объект с полем items — по элементу на каждую новость:\n"
        '{"items": [{"i": <номер новости>, '
        '"title": "<свой заголовок, до 90 символов>", '
        '"summary": "<суть одной фразой, до 180 символов>", '
        '"topics": ["t<id>", ...], '
        '"tags": [{"name": "<тег>", "kind": "<вид>"}], '
        '"importance": <1..5>}]}\n'
        "Правила.\n"
        "title — свой заголовок по тексту новости, а не копия заголовка "
        "источника: что произошло и с чем. Без кликбейта, без вопросов, без "
        "многоточий и кавычек по краям.\n"
        "summary — что из этого следует читателю, одной фразой; не повторяй "
        "заголовок дословно.\n"
        "topics — только идентификаторы из списка тем, можно несколько или "
        "пустой массив. Не притягивай новость к теме: если она не про ИТ или "
        "подходит лишь отдалённо, оставь topics пустым, это нормальный ответ.\n"
        f"tags — до {max_tags} штук, вид (kind) один из: {_kinds_line()}. "
        "Тег — конкретное имя: kubernetes, postgres, go, terraform, gitops, "
        "code review, sre, бэкенд-разработчик. Общие слова («технологии», "
        "«разработка», «новости») тегами не бывают: их отбрасывают. Ничего "
        "конкретного в новости нет — верни пустой массив.\n"
        "importance — значимость новости для ИТ-специалиста (5 — крупное "
        "событие, 1 — проходная заметка); реклама и розыгрыши — importance 1 и "
        "пустые topics.\n"
        "Ответь только JSON."
    )
    return "\n".join(lines)


async def classify_batch(items, topics: list[Topic]) -> list[Verdict]:
    """Разбирает пачку новостей. Всегда возвращает по вердикту на новость."""
    fallback = [match_by_keywords(i.title, item_text(i), topics) for i in items]
    if not items or not topics:
        return fallback
    if not params.get_bool("ai_enabled") or not ai.any_available():
        return fallback
    try:
        data, provider = await ai.complete_json(
            system_prompt(), _build_prompt(items, topics), SCHEMA
        )
    except Exception as e:
        log.warning("ИИ-разбор не удался (%s), работаю по ключевым словам", e)
        return fallback
    log.info("Разбор %s новостей выполнил провайдер %s", len(items), provider)

    known = {f"t{t.id}": t.id for t in topics}
    max_tags = max(1, params.get_int("max_tags_per_item"))
    verdicts = list(fallback)
    entries = data.get("items") if isinstance(data, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("i"))
        except (TypeError, ValueError):
            continue
        if not 0 <= idx < len(items):
            continue
        topic_ids = [
            known[str(t).strip()]
            for t in entry.get("topics") or []
            if str(t).strip() in known
        ]
        try:
            importance = int(entry.get("importance", 3))
        except (TypeError, ValueError):
            importance = 3
        summary = short_summary(str(entry.get("summary") or ""), 220)
        headline = short_summary(str(entry.get("title") or ""), HEADLINE_LIMIT)
        verdicts[idx] = Verdict(
            topic_ids=topic_ids or verdicts[idx].topic_ids,
            headline=headline,
            summary=summary or verdicts[idx].summary,
            importance=min(5, max(1, importance)),
            tags=tagging.parse(entry.get("tags"), max_tags),
        )
    return verdicts


# --- Перевод готовых описаний ---

TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "text": {"type": "string"},
                },
            },
        }
    },
}

TRANSLATE_SYSTEM = (
    "Ты — переводчик новостного дайджеста. Тебе дают короткие описания новостей. "
    "Ты переводишь каждое на указанный язык, сохраняя смысл, названия продуктов, "
    "версии и имена собственные. Отвечаешь строго JSON без пояснений."
)


async def translate(texts: list[str], language: str) -> list[str]:
    """Переводит описания на нужный язык.

    Нужен площадкам, у которых язык отличается от общего: сами описания пишутся
    один раз при разборе новости и делятся между всеми выпусками. При отказе ИИ
    возвращаются исходные строки — выпуск важнее языка.
    """
    if not texts or not params.get_bool("ai_enabled") or not ai.any_available():
        return texts
    numbered = "\n".join(f"[{i}] {text}" for i, text in enumerate(texts) if text.strip())
    if not numbered:
        return texts
    user = (
        f"Язык перевода: «{language}».\n\nОписания:\n{numbered}\n\n"
        'Верни объект с полем items — по элементу на каждое описание: '
        '{"items": [{"i": <номер>, "text": "<перевод>"}]}'
    )
    try:
        data, provider = await ai.complete_json(TRANSLATE_SYSTEM, user, TRANSLATE_SCHEMA)
    except Exception as e:
        log.warning("Перевод на «%s» не удался (%s), оставляю как есть", language, e)
        return texts
    out = list(texts)
    entries = data.get("items") if isinstance(data, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("i"))
        except (TypeError, ValueError):
            continue
        text = str(entry.get("text") or "").strip()
        if 0 <= idx < len(out) and text:
            out[idx] = short_summary(text, 220)
    log.info("Перевод %s описаний на «%s» выполнил провайдер %s", len(texts), language, provider)
    return out


# --- Обзорные фразы: про весь день и про каждый раздел ---

OVERVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "day": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "text": {"type": "string"},
                },
            },
        },
    },
}

OVERVIEW_SYSTEM = (
    "Ты — редактор новостного дайджеста. Тебе дают разделы выпуска и короткие "
    "описания новостей в каждом. Ты пишешь обзорную фразу про весь выпуск и по "
    "одной на каждый раздел: по ним читатель понимает, о чём сегодняшняя "
    "подборка. Отвечаешь строго JSON без пояснений."
)


async def overview(
    titles: list[str], sections: list[list[str]], language: str
) -> tuple[str, list[str]]:
    """(фраза про весь выпуск, фразы по разделам).

    Один запрос на весь выпуск: и день, и разделы. Если ИИ выключен или отказал
    — возвращаются пустые строки: выпуск уйдёт без обзоров, а не сломается.
    Ответ разбирается по частям, поэтому кривой день не отменяет разделы и
    наоборот.
    """
    empty = [""] * len(titles)
    if not titles or not params.get_bool("ai_enabled") or not ai.any_available():
        return "", empty
    lines = []
    for idx, (title, items) in enumerate(zip(titles, sections)):
        lines.append(f"[{idx}] Раздел «{title}»:")
        lines.extend(f"- {text}" for text in items if text.strip())
    user = (
        f"Язык фраз: «{language}».\n\n" + "\n".join(lines) + "\n\n"
        "Верни объект: поле day — одна фраза про весь выпуск, поле items — по "
        "элементу на каждый раздел:\n"
        '{"day": "<про весь выпуск>", '
        '"items": [{"i": <номер раздела>, "text": "<про раздел>"}]}\n'
        "Правила: каждая фраза — до 180 символов, о чём именно сегодняшняя "
        "подборка (общая тема, главный сюжет), без вводных «в этом выпуске» и "
        "без перечисления заголовков. В day — общая картина выпуска: что "
        "происходит и что связывает разделы. Только факты: без оценок и "
        "советов — ни «стоит открыть», ни «самый важный раздел», ни «ничего "
        "интересного». Читатель решает сам. Ответь только JSON."
    )
    try:
        data, provider = await ai.complete_json(OVERVIEW_SYSTEM, user, OVERVIEW_SCHEMA)
    except Exception as e:
        log.warning("Обзорные фразы не собрались (%s), выпуск идёт без них", e)
        return "", empty
    if not isinstance(data, dict):
        return "", empty
    day = short_summary(str(data.get("day") or "").strip(), 200)
    out = list(empty)
    entries = data.get("items")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("i"))
        except (TypeError, ValueError):
            continue
        text = str(entry.get("text") or "").strip()
        if 0 <= idx < len(out) and text:
            out[idx] = short_summary(text, 200)
    log.info("Обзорные фразы для %s разделов собрал провайдер %s", len(titles), provider)
    return day, out
