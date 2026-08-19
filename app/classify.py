"""Раскладка новостей по темам и краткая суть.

Основной путь — ИИ: одна пачка новостей за запрос, ответ JSON.
Запасной — ключевые слова темы (работает без ключа ИИ и когда провайдер лёг).
"""
import json
import logging
import re
from dataclasses import dataclass, field

from . import ai, params
from .db.models import Topic

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "Ты — редактор ленты ИТ-новостей. Тебе дают список тем и список новостей. "
    "Ты раскладываешь каждую новость по темам, пишешь её суть одной фразой "
    "по-русски и оцениваешь важность. Отвечаешь строго JSON без пояснений."
)

_WORD_EDGE = r"(?<![0-9a-zA-Zа-яёА-ЯЁ])"
MAX_FALLBACK_TOPICS = 2  # сколько тем максимум даёт разбор по ключевым словам


@dataclass
class Verdict:
    topic_ids: list[int] = field(default_factory=list)
    summary: str = ""
    importance: int = 3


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


def _build_prompt(items, topics: list[Topic]) -> str:
    lines = ["Темы:"]
    for t in topics:
        kw = ", ".join(str(k).rstrip("*") for k in (t.keywords or [])[:14])
        lines.append(f"- t{t.id} — {t.title}" + (f" (о чём: {kw})" if kw else ""))
    lines.append("\nНовости:")
    for idx, item in enumerate(items):
        body = " ".join((item.body or "").split())[:600]
        lines.append(f"[{idx}] {item.title}\n{body}")
    lines.append(
        "\nВерни JSON-массив, по объекту на каждую новость:\n"
        '{"i": <номер новости>, "topics": ["t<id>", ...], '
        '"summary": "<суть одной фразой по-русски, до 180 символов>", '
        '"importance": <1..5>}\n'
        "Правила: в topics только идентификаторы из списка тем (можно несколько "
        "или пустой массив, если ни одна тема не подходит); importance — "
        "значимость новости для ИТ-специалиста (5 — крупное событие, "
        "1 — проходная заметка); реклама и розыгрыши — importance 1 и пустые "
        "topics. Ответь только JSON."
    )
    return "\n".join(lines)


def _extract_json(raw: str):
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        raise ValueError("в ответе нет JSON-массива")
    return json.loads(raw[start : end + 1])


async def classify_batch(items, topics: list[Topic]) -> list[Verdict]:
    """Раскладывает пачку новостей. Всегда возвращает по вердикту на новость."""
    fallback = [match_by_keywords(i.title, i.body, topics) for i in items]
    if not items or not topics:
        return fallback
    if not params.get_bool("ai_enabled") or not ai.configured():
        return fallback
    try:
        raw = await ai.complete(SYSTEM_PROMPT, _build_prompt(items, topics))
        data = _extract_json(raw)
    except Exception as e:
        log.warning("ИИ-классификация не удалась (%s), работаю по ключевым словам", e)
        return fallback

    known = {f"t{t.id}": t.id for t in topics}
    verdicts = list(fallback)
    for entry in data if isinstance(data, list) else []:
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
        verdicts[idx] = Verdict(
            topic_ids=topic_ids or verdicts[idx].topic_ids,
            summary=summary or verdicts[idx].summary,
            importance=min(5, max(1, importance)),
        )
    return verdicts
