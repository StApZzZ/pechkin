"""Саммари: одна фраза про каждую тему и одна про весь день.

Раньше обзорные фразы собирались в момент публикации: каждая площадка платила
своим запросом к ИИ за рассказ про один и тот же день, а пять площадок с одним
набором тем получали пять разных формулировок одного и того же. Теперь фраза
считается один раз — сразу после того, как разобраны все собранные новости, — и
лежит в базе (таблица topic_summaries). Площадка её только берёт.

Язык. Фразы пишутся на общем языке бота. Площадке с другим языком перевод
делается один раз и кладётся рядом строкой с другим `language`: второй выпуск
на том же языке уже ничего не просит у ИИ.

Фраза дня. Она про весь поток новостей, поэтому площадке, которая показывает
не все общие темы, она не подходит — там сказано и про разделы, которых в
выпуске нет. Такой площадке фразы дня просто не будет: соврать хуже, чем
промолчать.
"""
import logging
from datetime import datetime, timedelta, timezone

from . import classify, db, params
from .db import repo
from .db.models import DAY_SUMMARY

log = logging.getLogger(__name__)

# Сколько новостей темы показать ИИ, чтобы он понял, о чём раздел. Больше
# десятка не помогает: фраза всё равно одна, а запрос растёт.
ITEMS_PER_TOPIC = 8
# Потолок на число разделов в одном запросе: личных тем у пользователей может
# накопиться сколько угодно, а промпт не резиновый.
MAX_SECTIONS = 40
# Через сколько часов простоя фразы пересобираются, даже если новых новостей
# не приходило: окно периода едет само, и вчерашний раздел из него выпадает.
STALE_HOURS = 6


def _since(period_hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=period_hours)


async def rebuild() -> int:
    """Пересобирает саммари всех тем за период. Возвращает число разделов.

    Вызывается в конце сбора новостей — когда разбор уже закончился и лента
    полная. Отказ ИИ не считается бедой: в базе останутся прошлые фразы, а
    выпуск умеет обходиться и вовсе без них.
    """
    language = params.get_str("summary_language")
    period = params.get_int("digest_period_hours")
    since = _since(period)

    async with db.session() as s:
        topics = await repo.classifiable_topics(s)
        # общие темы вперёд: если разделов больше потолка, режем личные
        topics.sort(key=lambda t: (not t.is_global, t.position, t.id))
        sections = []
        for topic in topics:
            if len(sections) >= MAX_SECTIONS:
                break
            items = await repo.items_for_topic(
                s, topic.id, since, limit=ITEMS_PER_TOPIC, by_importance=True
            )
            if items:
                sections.append((topic, items))
        keep = {DAY_SUMMARY} | {t.id for t, _ in sections}
        await repo.prune_summaries(s, keep)
        await s.commit()

    if not sections:
        log.info("Саммари: за %s ч. новостей нет, пересборка пропущена", period)
        return 0

    texts = [
        [(i.summary or i.display_title) for i in items] for _, items in sections
    ]
    day, phrases = await classify.overview(
        [t.title for t, _ in sections], texts, language
    )
    global_ids = {t.id for t, _ in sections if t.is_global}

    async with db.session() as s:
        for (topic, items), phrase in zip(sections, phrases):
            if phrase.strip():
                await repo.save_summary(
                    s, topic.id, language, phrase, len(items), period
                )
        if day.strip():
            await repo.save_summary(
                s, DAY_SUMMARY, language, day, len(global_ids), period
            )
        await s.commit()
    log.info("Саммари пересобраны: разделов %s, язык «%s»", len(sections), language)
    return len(sections)


async def rebuild_if_needed(changed: bool) -> int:
    """Пересборка после сбора новостей — но не на каждом холостом проходе.

    Сборщик просыпается каждые полчаса, а новости приходят не всегда. Платить
    запросом к ИИ за пересказ ленты, которая с прошлого раза не изменилась,
    незачем; STALE_HOURS нужен только затем, чтобы за сутки тишины фразы всё же
    убрались вместе с уехавшим окном периода.
    """
    if changed or await _is_stale():
        return await rebuild()
    return 0


async def _is_stale() -> bool:
    language = params.get_str("summary_language")
    async with db.session() as s:
        rows = await repo.summaries(s, language)
    if not rows:
        # пересборка на пустой базе стоит один запрос в БД и ноль запросов к ИИ
        return True
    newest = max(row.built_at for row in rows.values())
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    return newest < datetime.now(timezone.utc) - timedelta(hours=STALE_HOURS)


async def covered_topic_ids() -> set[int]:
    """Общие темы, у которых саммари есть, — по ним считается «весь выпуск»."""
    language = params.get_str("summary_language")
    async with db.session() as s:
        rows = await repo.summaries(s, language)
        topics = await repo.global_topics(s)
    known = {t.id for t in topics}
    return {tid for tid in rows if tid != DAY_SUMMARY and tid in known}


async def for_topics(
    topic_ids: list[int], language: str, want_day: bool = True
) -> tuple[str, dict[int, str]]:
    """(фраза дня, {topic_id: фраза раздела}) на нужном языке.

    Чего на этом языке ещё нет — переводится один раз и складывается обратно в
    базу. ИИ недоступен — возвращаются исходные фразы на общем языке: свой
    текст лучше пустоты, а выпуск важнее языка.
    """
    base = params.get_str("summary_language")
    same = language.strip().casefold() == base.strip().casefold()
    wanted = set(topic_ids)
    if want_day:
        wanted.add(DAY_SUMMARY)

    async with db.session() as s:
        rows = await repo.summaries(s, base)
        localized = rows if same else await repo.summaries(s, language)

    have = {tid: row.text for tid, row in localized.items() if tid in wanted and row.text}
    missing = [tid for tid in wanted if tid not in have and rows.get(tid)]
    if missing and not same:
        translated = await classify.translate(
            [rows[tid].text for tid in missing], language
        )
        async with db.session() as s:
            for tid, text in zip(missing, translated):
                have[tid] = text
                if text.strip():
                    await repo.save_summary(
                        s,
                        tid,
                        language,
                        text,
                        rows[tid].news_count,
                        rows[tid].period_hours,
                    )
            await s.commit()
    elif missing:
        for tid in missing:
            have[tid] = rows[tid].text

    day = have.pop(DAY_SUMMARY, "") if want_day else ""
    have.pop(DAY_SUMMARY, None)
    return day, {tid: text for tid, text in have.items() if text.strip()}
