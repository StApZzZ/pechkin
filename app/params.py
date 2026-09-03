"""Параметры бота, которые админ правит прямо из интерфейса.

Значение берётся из таблицы settings, а если там пусто — из .env (app/config.py).
Кэш загружается на старте и обновляется при каждой записи, поэтому чтение
параметра — обычный доступ к словарю и не требует запроса в БД.
"""
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from . import db
from .config import settings
from .db.models import Setting

log = logging.getLogger(__name__)


def _ai_default() -> bool:
    """Импорт внутри функции: app.ai тянет config, а params — не должен
    зависеть от порядка импортов на старте."""
    from . import ai

    return ai.any_available()


@dataclass(frozen=True)
class Spec:
    key: str
    title: str
    kind: str  # int | bool | str
    default: Callable[[], Any]
    hint: str = ""
    minimum: int = 0
    maximum: int = 0


SPECS: tuple[Spec, ...] = (
    Spec("digest_period_hours", "Период сбора новостей, ч.", "int",
         lambda: settings.digest_period_hours,
         "За сколько часов брать новости в выпуск", 1, 168),
    Spec("items_per_topic", "Новостей в теме", "int",
         lambda: settings.items_per_topic,
         "Сколько новостей показывать в каждой теме выпуска", 1, 10),
    Spec("max_user_topics", "Личных тем на пользователя", "int",
         lambda: settings.max_user_topics,
         "Сколько своих тем можно завести в личке", 0, 10),
    Spec("ingest_interval_minutes", "Интервал опроса источников, мин.", "int",
         lambda: settings.ingest_interval_minutes, "", 5, 720),
    Spec("max_items_per_source", "Новостей за один опрос источника", "int",
         lambda: settings.max_items_per_source, "", 5, 200),
    Spec("news_page_size", "Новостей на странице в личке", "int",
         lambda: settings.news_page_size, "", 3, 20),
    Spec("ai_batch_size", "Размер пачки для ИИ-разбора", "int",
         lambda: settings.ai_batch_size,
         "Сколько новостей уходит в один запрос к ИИ", 1, 50),
    Spec("ai_batch_chars", "Объём пачки для ИИ-разбора, символов", "int",
         lambda: settings.ai_batch_chars,
         "Второй предел пачки: полный текст статьи в десятки раз длиннее "
         "анонса, и пятнадцать лонгридов в один запрос не влезают", 2000, 200000),
    Spec("article_fetch", "Вычитывать статью по ссылке", "bool",
         lambda: settings.article_fetch,
         "Бот открывает ссылку новости и берёт текст целиком — из него ИИ "
         "пишет свой заголовок. Выкл. — разбор идёт по анонсу из ленты"),
    Spec("article_read_limit", "Статей за один проход", "int",
         lambda: settings.article_read_limit,
         "Сколько ссылок бот открывает за один цикл сбора", 5, 500),
    Spec("article_chars", "Символов статьи для ИИ", "int",
         lambda: settings.article_chars,
         "Сколько текста статьи уходит в запрос к ИИ", 500, 20000),
    Spec("max_tags_per_item", "Тегов на новость", "int",
         lambda: settings.max_tags_per_item,
         "Сколько тегов ИИ проставляет одной новости; 0 — не проставлять", 0, 10),
    Spec("user_sources", "Приём заявок на источники", "bool",
         lambda: settings.user_sources,
         "Кнопка «Предложить источник» в личке. Выкл. — пользователи только "
         "отключают лишнее из общего списка"),
    Spec("max_user_source_requests", "Заявок на источник в работе", "int",
         lambda: settings.max_user_source_requests,
         "Сколько нерассмотренных заявок можно держать одному пользователю",
         1, 20),
    Spec("sent_history_days", "Хранить историю отправок, дней", "int",
         lambda: settings.sent_history_days, "", 1, 365),
    Spec("summary_language", "Язык саммари", "str",
         lambda: settings.summary_language,
         "На каком языке ИИ пишет суть новостей. У площадки язык можно "
         "переопределить в её карточке"),
    Spec("digest_header", "Заголовок выпуска", "str",
         lambda: settings.digest_header, "Шапка сводки"),
    Spec("digest_footer", "Подпись выпуска", "str",
         lambda: settings.digest_footer,
         "Можно использовать {bot} — подставится @username бота"),
    Spec("digest_show_summary", "Показывать суть новости", "bool",
         lambda: settings.digest_show_summary,
         "Суть новости первой строкой в выпуске; выкл. — только заголовок"),
    Spec("digest_show_overview", "Обзорная фраза раздела", "bool",
         lambda: settings.digest_show_overview,
         "Строка под шапкой темы: о чём сегодняшняя подборка"),
    Spec("digest_show_day_overview", "Саммари дня", "bool",
         lambda: settings.digest_show_day_overview,
         "Фраза в шапке выпуска: общая картина дня. Вместе с обзорами "
         "разделов — один запрос к ИИ на выпуск"),
    Spec("digest_collapse_quotes", "Сворачивать новости раздела", "bool",
         lambda: settings.digest_collapse_quotes,
         "Список раздела прячется в раскрывающуюся цитату — выпуск занимает "
         "меньше экрана. Выкл. — каждая новость отдельной цитатой"),
    Spec("digest_show_tags", "Теги в выпуске", "bool",
         lambda: settings.digest_show_tags,
         "Строка тегов под новостью в выпуске. В личке теги видны всегда — "
         "там по ним фильтруют"),
    Spec("ai_enabled", "Использовать ИИ", "bool",
         _ai_default,
         "Выкл. — классификация и суть только по ключевым словам"),
)

BY_KEY = {s.key: s for s in SPECS}

_cache: dict[str, Any] = {}


def _cast(spec: Spec, raw: str) -> Any:
    if spec.kind == "int":
        return int(raw)
    if spec.kind == "bool":
        return str(raw).strip().lower() in ("1", "true", "yes", "on", "да", "вкл")
    return raw


async def load() -> None:
    """Загружает параметры из БД в кэш (вызывается на старте)."""
    _cache.clear()
    for spec in SPECS:
        _cache[spec.key] = spec.default()
    async with db.session() as s:
        rows = (await s.execute(select(Setting))).scalars().all()
    for row in rows:
        spec = BY_KEY.get(row.key)
        if spec is None:
            continue
        try:
            _cache[spec.key] = _cast(spec, row.value)
        except ValueError:
            log.warning("Некорректное значение параметра %s: %r", row.key, row.value)


def get(key: str) -> Any:
    if key not in _cache:
        spec = BY_KEY[key]
        _cache[key] = spec.default()
    return _cache[key]


def get_int(key: str) -> int:
    return int(get(key))


def get_str(key: str) -> str:
    return str(get(key))


def get_bool(key: str) -> bool:
    return bool(get(key))


def validate(key: str, raw: str) -> tuple[Any, str | None]:
    """Проверяет пользовательский ввод. Возвращает (значение, текст ошибки)."""
    spec = BY_KEY[key]
    raw = raw.strip()
    if spec.kind == "int":
        if not raw.lstrip("-").isdigit():
            return None, "Нужно целое число."
        value = int(raw)
        if spec.minimum or spec.maximum:
            if value < spec.minimum or value > spec.maximum:
                return None, f"Допустимо от {spec.minimum} до {spec.maximum}."
        return value, None
    if spec.kind == "bool":
        return _cast(spec, raw), None
    if not raw:
        return None, "Пустое значение недопустимо."
    return raw, None


async def set_value(key: str, value: Any) -> None:
    spec = BY_KEY[key]
    raw = "1" if (spec.kind == "bool" and value) else "0" if spec.kind == "bool" else str(value)
    async with db.session() as s:
        row = await s.get(Setting, key)
        if row is None:
            s.add(Setting(key=key, value=raw))
        else:
            row.value = raw
        await s.commit()
    _cache[key] = _cast(spec, raw)


async def reset(key: str) -> None:
    async with db.session() as s:
        row = await s.get(Setting, key)
        if row is not None:
            await s.delete(row)
            await s.commit()
    _cache[key] = BY_KEY[key].default()


def display(key: str) -> str:
    spec = BY_KEY[key]
    value = get(key)
    if spec.kind == "bool":
        return "вкл" if value else "выкл"
    return str(value)
