"""Операции с БД. Каждая функция принимает открытую AsyncSession."""
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    DAY_SUMMARY,
    FILTER_SOURCE,
    FILTER_TAG,
    GLOBAL,
    MODE_EXCLUDE,
    MODE_INCLUDE,
    READ_NEW,
    READ_OK,
    READ_SKIP,
    SCOPE_FEED,
    SCOPE_USER,
    Feed,
    FeedSent,
    FeedTopic,
    Filter,
    NewsItem,
    NewsTag,
    NewsTopic,
    Source,
    SourceRequest,
    Tag,
    Topic,
    TopicRequest,
    TopicSummary,
    User,
    utcnow,
)

# --- Пользователи и права ---


async def get_or_create_user(s: AsyncSession, tg_user) -> User:
    user = await s.get(User, tg_user.id)
    if user is None:
        user = User(
            id=tg_user.id,
            username=tg_user.username,
            first_name=tg_user.first_name,
        )
        s.add(user)
        await s.flush()
    else:
        user.username = tg_user.username or user.username
        user.first_name = tg_user.first_name or user.first_name
    return user


async def ensure_user(s: AsyncSession, user_id: int) -> User:
    user = await s.get(User, user_id)
    if user is None:
        user = User(id=user_id)
        s.add(user)
        await s.flush()
    return user


async def get_user_row(s: AsyncSession, user_id: int) -> User | None:
    return await s.get(User, user_id)


async def set_admin(s: AsyncSession, user_id: int, flag: bool) -> User:
    user = await ensure_user(s, user_id)
    user.is_admin = flag
    return user


async def admin_users(s: AsyncSession) -> list[User]:
    return list(
        (
            await s.execute(select(User).where(User.is_admin.is_(True)).order_by(User.id))
        ).scalars().all()
    )


async def find_user_by_username(s: AsyncSession, username: str) -> User | None:
    username = username.lstrip("@").lower()
    return (
        await s.execute(select(User).where(func.lower(User.username) == username))
    ).scalar_one_or_none()


# --- Темы ---


async def get_topic(s: AsyncSession, topic_id: int) -> Topic | None:
    return await s.get(Topic, topic_id)


async def topic_by_slug(s: AsyncSession, slug: str, owner_id: int = GLOBAL) -> Topic | None:
    return (
        await s.execute(
            select(Topic).where(Topic.slug == slug, Topic.owner_id == owner_id)
        )
    ).scalar_one_or_none()


async def global_topics(s: AsyncSession, enabled_only: bool = True) -> list[Topic]:
    q = select(Topic).where(Topic.owner_id == GLOBAL)
    if enabled_only:
        q = q.where(Topic.enabled.is_(True))
    return list((await s.execute(q.order_by(Topic.position, Topic.id))).scalars().all())


async def user_topics(s: AsyncSession, user_id: int) -> list[Topic]:
    return list(
        (
            await s.execute(
                select(Topic).where(Topic.owner_id == user_id).order_by(Topic.id)
            )
        ).scalars().all()
    )


async def visible_topics(s: AsyncSession, user_id: int) -> list[Topic]:
    """Общий пул + личные темы пользователя."""
    return await global_topics(s) + await user_topics(s, user_id)


async def classifiable_topics(s: AsyncSession) -> list[Topic]:
    """Все включённые темы (общие и личные) — по ним раскладываются новости."""
    return list(
        (
            await s.execute(
                select(Topic)
                .where(Topic.enabled.is_(True))
                .order_by(Topic.owner_id, Topic.position, Topic.id)
            )
        ).scalars().all()
    )


async def create_topic(
    s: AsyncSession,
    slug: str,
    title: str,
    keywords: list[str],
    emoji: str = "",
    owner_id: int = GLOBAL,
) -> Topic:
    position = (
        await s.execute(
            select(func.coalesce(func.max(Topic.position), 0)).where(
                Topic.owner_id == owner_id
            )
        )
    ).scalar_one()
    topic = Topic(
        slug=slug,
        title=title,
        keywords=keywords,
        emoji=emoji,
        owner_id=owner_id,
        position=position + 1,
    )
    s.add(topic)
    await s.flush()
    if owner_id == GLOBAL:
        await attach_to_default_feeds(s, topic.id)
    return topic


async def attach_to_default_feeds(s: AsyncSession, topic_id: int) -> int:
    """Новая общая тема сама попадает в площадки, где набор тем не меняли.

    Площадка при создании получает все общие темы, поэтому «не меняли» — это
    «в наборе есть все остальные общие темы». Если владелец что-то отключил,
    набор у него свой, и новая тема туда не лезет: пусть включит руками.
    """
    others = {t.id for t in await global_topics(s)} - {topic_id}
    rows = (await s.execute(select(FeedTopic.feed_id, FeedTopic.topic_id))).all()
    picked: dict[int, set[int]] = {}
    for feed_id, tid in rows:
        picked.setdefault(feed_id, set()).add(tid)
    added = 0
    for feed_id in (await s.execute(select(Feed.id))).scalars().all():
        chosen = picked.get(feed_id, set())
        if topic_id in chosen or not others <= chosen:
            continue
        s.add(FeedTopic(feed_id=feed_id, topic_id=topic_id))
        added += 1
    await s.flush()
    return added


async def delete_topic(s: AsyncSession, topic_id: int) -> None:
    await s.execute(delete(Topic).where(Topic.id == topic_id))


# --- Заявки на темы ---


async def create_request(
    s: AsyncSession, user_id: int, topic_id: int | None, title: str, keywords: list[str]
) -> TopicRequest:
    req = TopicRequest(
        user_id=user_id, topic_id=topic_id, title=title, keywords=keywords
    )
    s.add(req)
    await s.flush()
    return req


async def get_request(s: AsyncSession, req_id: int) -> TopicRequest | None:
    return await s.get(TopicRequest, req_id)


async def pending_requests(s: AsyncSession) -> list[TopicRequest]:
    return list(
        (
            await s.execute(
                select(TopicRequest)
                .where(TopicRequest.status == "pending")
                .order_by(TopicRequest.id)
            )
        ).scalars().all()
    )


# --- Источники ---


async def sources(s: AsyncSession, enabled_only: bool = False) -> list[Source]:
    q = select(Source)
    if enabled_only:
        q = q.where(Source.enabled.is_(True))
    return list((await s.execute(q.order_by(Source.id))).scalars().all())


async def get_source(s: AsyncSession, source_id: int) -> Source | None:
    return await s.get(Source, source_id)


async def source_by_url(s: AsyncSession, url: str) -> Source | None:
    return (
        await s.execute(select(Source).where(Source.url == url))
    ).scalar_one_or_none()


async def create_source(
    s: AsyncSession, kind: str, url: str, title: str, added_by: int = 0
) -> Source:
    src = Source(kind=kind, url=url, title=title, added_by=added_by)
    s.add(src)
    await s.flush()
    return src


async def delete_source(s: AsyncSession, source_id: int) -> None:
    await s.execute(delete(Source).where(Source.id == source_id))
    # у источника нет внешнего ключа из filters — чистим ссылки вручную,
    # иначе фильтр «скрыть источник 7» переедет на будущий источник с тем же id
    await s.execute(
        delete(Filter).where(Filter.kind == FILTER_SOURCE, Filter.ref_id == source_id)
    )


# --- Заявки на источники ---


async def create_source_request(
    s: AsyncSession, user_id: int, kind: str, url: str, title: str
) -> SourceRequest:
    req = SourceRequest(user_id=user_id, kind=kind, url=url, title=title)
    s.add(req)
    await s.flush()
    return req


async def get_source_request(s: AsyncSession, req_id: int) -> SourceRequest | None:
    return await s.get(SourceRequest, req_id)


async def pending_source_requests(s: AsyncSession) -> list[SourceRequest]:
    return list(
        (
            await s.execute(
                select(SourceRequest)
                .where(SourceRequest.status == "pending")
                .order_by(SourceRequest.id)
            )
        ).scalars().all()
    )


async def source_request_by_url(
    s: AsyncSession, url: str, status: str = "pending"
) -> SourceRequest | None:
    return (
        await s.execute(
            select(SourceRequest)
            .where(SourceRequest.url == url, SourceRequest.status == status)
            .limit(1)
        )
    ).scalar_one_or_none()


async def user_source_requests(
    s: AsyncSession, user_id: int, status: str = "pending"
) -> list[SourceRequest]:
    return list(
        (
            await s.execute(
                select(SourceRequest)
                .where(SourceRequest.user_id == user_id, SourceRequest.status == status)
                .order_by(SourceRequest.id)
            )
        ).scalars().all()
    )


# --- Фильтры ленты: что не показывать, а что показывать только ---


@dataclass(frozen=True)
class Filters:
    """Разрешённый набор фильтров одного читателя или одной площадки.

    sources/tags — что вычесть из ленты; only_tags — если непусто, оставить
    только новости хотя бы с одним из этих тегов. Пустой набор — фильтров нет,
    и запросы остаются ровно такими же, как были до появления фильтров.
    """

    sources: frozenset[int] = field(default_factory=frozenset)
    tags: frozenset[int] = field(default_factory=frozenset)
    only_tags: frozenset[int] = field(default_factory=frozenset)

    def __bool__(self) -> bool:
        return bool(self.sources or self.tags or self.only_tags)


NO_FILTERS = Filters()


def _has_tag(tag_ids):
    """EXISTS-подзапрос «у новости есть один из этих тегов»."""
    return (
        select(NewsTag.id)
        .where(NewsTag.news_id == NewsItem.id, NewsTag.tag_id.in_(tag_ids))
        .exists()
    )


def _apply_filters(q, flt: "Filters | None"):
    if not flt:
        return q
    if flt.sources:
        # source_id обнуляется при удалении источника: без явной проверки на
        # NULL сравнение NOT IN даёт NULL, и такие новости молча пропадают
        q = q.where(
            or_(NewsItem.source_id.is_(None), NewsItem.source_id.notin_(flt.sources))
        )
    if flt.tags:
        q = q.where(~_has_tag(flt.tags))
    if flt.only_tags:
        q = q.where(_has_tag(flt.only_tags))
    return q


async def filters(s: AsyncSession, scope: str, scope_id: int) -> list[Filter]:
    return list(
        (
            await s.execute(
                select(Filter)
                .where(Filter.scope == scope, Filter.scope_id == scope_id)
                .order_by(Filter.kind, Filter.id)
            )
        ).scalars().all()
    )


async def resolve_filters(s: AsyncSession, scope: str, scope_id: int) -> Filters:
    rows = await filters(s, scope, scope_id)
    sources = {r.ref_id for r in rows if r.kind == FILTER_SOURCE and r.mode == MODE_EXCLUDE}
    tags = {r.ref_id for r in rows if r.kind == FILTER_TAG and r.mode == MODE_EXCLUDE}
    only = {r.ref_id for r in rows if r.kind == FILTER_TAG and r.mode == MODE_INCLUDE}
    return Filters(frozenset(sources), frozenset(tags - only), frozenset(only))


async def user_filters(s: AsyncSession, user_id: int) -> Filters:
    return await resolve_filters(s, SCOPE_USER, user_id)


async def feed_filters(s: AsyncSession, feed: Feed) -> Filters:
    """Фильтры площадки.

    Личная сводка живёт настройками своего владельца: человек один раз скрыл
    источник в личке — и в его же сводке этого источника тоже нет. У чата и
    канала набор свой, его правит тот, кто привёл туда бота.
    """
    if feed.kind == "dm":
        return await resolve_filters(s, SCOPE_USER, feed.owner_id)
    return await resolve_filters(s, SCOPE_FEED, feed.id)


async def filter_ids(
    s: AsyncSession, scope: str, scope_id: int, kind: str, mode: str = MODE_EXCLUDE
) -> set[int]:
    return set(
        (
            await s.execute(
                select(Filter.ref_id).where(
                    Filter.scope == scope,
                    Filter.scope_id == scope_id,
                    Filter.kind == kind,
                    Filter.mode == mode,
                )
            )
        ).scalars().all()
    )


async def toggle_filter(
    s: AsyncSession,
    scope: str,
    scope_id: int,
    kind: str,
    ref_id: int,
    mode: str = MODE_EXCLUDE,
) -> bool:
    """Ставит или снимает фильтр. True — после вызова фильтр стоит.

    Строка на пару (scope, scope_id, kind, ref_id) одна: включить тег в выпуск
    и одновременно его же скрыть нельзя, поэтому смена режима перезаписывает
    существующую строку, а не заводит вторую.
    """
    row = (
        await s.execute(
            select(Filter).where(
                Filter.scope == scope,
                Filter.scope_id == scope_id,
                Filter.kind == kind,
                Filter.ref_id == ref_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        s.add(Filter(scope=scope, scope_id=scope_id, kind=kind, ref_id=ref_id, mode=mode))
        await s.flush()
        return True
    if row.mode != mode:
        row.mode = mode
        await s.flush()
        return True
    await s.delete(row)
    await s.flush()
    return False


async def clear_filters(
    s: AsyncSession, scope: str, scope_id: int, kind: str | None = None
) -> int:
    q = delete(Filter).where(Filter.scope == scope, Filter.scope_id == scope_id)
    if kind:
        q = q.where(Filter.kind == kind)
    return (await s.execute(q)).rowcount or 0


# --- Новости ---


async def known_hashes(s: AsyncSession, url_hashes: list[str]) -> set[str]:
    if not url_hashes:
        return set()
    rows = (
        await s.execute(
            select(NewsItem.url_hash).where(NewsItem.url_hash.in_(url_hashes))
        )
    ).scalars().all()
    return set(rows)


async def title_hash_exists(s: AsyncSession, title_hash: str, since: datetime) -> bool:
    row = (
        await s.execute(
            select(NewsItem.id)
            .where(NewsItem.title_hash == title_hash, NewsItem.published_at >= since)
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def add_item(s: AsyncSession, item: NewsItem) -> NewsItem:
    s.add(item)
    await s.flush()
    return item


async def unread_items(s: AsyncSession, limit: int) -> list[NewsItem]:
    """Новости, по ссылкам которых бот ещё не ходил. Свежие — первыми.

    Порядок по дате, а не по id: если источник разом отдал сотню старых
    записей, свежая новость не должна ждать, пока бот дочитает весь архив.
    """
    return list(
        (
            await s.execute(
                select(NewsItem)
                .where(NewsItem.read_state == READ_NEW)
                .order_by(NewsItem.published_at.desc())
                .limit(limit)
            )
        ).scalars().all()
    )


async def unclassified_items(s: AsyncSession, limit: int) -> list[NewsItem]:
    """Разобранное берём только после вычитывания: иначе ИИ напишет заголовок
    по анонсу из ленты за минуту до того, как приедет полный текст."""
    return list(
        (
            await s.execute(
                select(NewsItem)
                .where(NewsItem.classified.is_(False), NewsItem.read_state != READ_NEW)
                .order_by(NewsItem.published_at.desc())
                .limit(limit)
            )
        ).scalars().all()
    )


async def mark_unread_skipped(s: AsyncSession) -> int:
    """Снимает с очереди вычитывания всё, что в ней стоит."""
    return (
        await s.execute(
            update(NewsItem)
            .where(NewsItem.read_state == READ_NEW)
            .values(read_state=READ_SKIP)
        )
    ).rowcount or 0


async def mark_for_reread(s: AsyncSession, since: datetime) -> int:
    """Возвращает свежие новости в очередь вычитывания."""
    return (
        await s.execute(
            update(NewsItem)
            .where(NewsItem.published_at >= since, NewsItem.read_state != READ_OK)
            .values(read_state=READ_NEW, read_error=None)
        )
    ).rowcount or 0


async def count_unread(s: AsyncSession) -> int:
    return (
        await s.execute(
            select(func.count(NewsItem.id)).where(NewsItem.read_state == READ_NEW)
        )
    ).scalar_one()


async def set_item_topics(s: AsyncSession, news_id: int, topic_ids: list[int]) -> None:
    await s.execute(delete(NewsTopic).where(NewsTopic.news_id == news_id))
    for tid in dict.fromkeys(topic_ids):
        s.add(NewsTopic(news_id=news_id, topic_id=tid))
    await s.flush()


async def link_topic(s: AsyncSession, news_id: int, topic_id: int) -> bool:
    """Привязывает новость к теме, если связи ещё нет."""
    exists = (
        await s.execute(
            select(NewsTopic.id).where(
                NewsTopic.news_id == news_id, NewsTopic.topic_id == topic_id
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        return False
    s.add(NewsTopic(news_id=news_id, topic_id=topic_id))
    return True


async def count_for_topic(
    s: AsyncSession,
    topic_id: int,
    since: datetime,
    exclude_ids: set[int] | None = None,
    flt: Filters | None = None,
) -> int:
    """Сколько новостей темы за период. exclude_ids и flt — те же исключения,
    что и у items_for_topic: иначе выпуск обещает новости, которых не покажет."""
    q = (
        select(func.count(NewsItem.id))
        .join(NewsTopic, NewsTopic.news_id == NewsItem.id)
        .where(NewsTopic.topic_id == topic_id, NewsItem.published_at >= since)
    )
    if exclude_ids:
        q = q.where(NewsItem.id.notin_(exclude_ids))
    return (await s.execute(_apply_filters(q, flt))).scalar_one()


async def items_for_topic(
    s: AsyncSession,
    topic_id: int,
    since: datetime,
    limit: int,
    offset: int = 0,
    by_importance: bool = False,
    exclude_ids: set[int] | None = None,
    flt: Filters | None = None,
) -> list[NewsItem]:
    order = (
        (NewsItem.importance.desc(), NewsItem.published_at.desc())
        if by_importance
        else (NewsItem.published_at.desc(),)
    )
    q = (
        select(NewsItem)
        .join(NewsTopic, NewsTopic.news_id == NewsItem.id)
        .where(NewsTopic.topic_id == topic_id, NewsItem.published_at >= since)
    )
    if exclude_ids:
        q = q.where(NewsItem.id.notin_(exclude_ids))
    q = _apply_filters(q, flt).order_by(*order).limit(limit).offset(offset)
    return list((await s.execute(q)).scalars().all())


async def latest_items(
    s: AsyncSession,
    since: datetime,
    limit: int,
    offset: int = 0,
    flt: Filters | None = None,
):
    q = select(NewsItem).where(NewsItem.published_at >= since)
    q = _apply_filters(q, flt)
    q = q.order_by(NewsItem.published_at.desc()).limit(limit).offset(offset)
    return list((await s.execute(q)).scalars().all())


async def count_since(
    s: AsyncSession, since: datetime, flt: Filters | None = None
) -> int:
    q = select(func.count(NewsItem.id)).where(NewsItem.published_at >= since)
    return (await s.execute(_apply_filters(q, flt))).scalar_one()


async def purge_items_before(s: AsyncSession, before: datetime) -> int:
    result = await s.execute(delete(NewsItem).where(NewsItem.published_at < before))
    return result.rowcount or 0


# --- Теги ---


async def get_tag(s: AsyncSession, tag_id: int) -> Tag | None:
    return await s.get(Tag, tag_id)


async def tag_by_slug(s: AsyncSession, slug: str) -> Tag | None:
    return (
        await s.execute(select(Tag).where(Tag.slug == slug))
    ).scalar_one_or_none()


async def _canonical(s: AsyncSession, tag: Tag) -> Tag:
    """Тег, к которому склеили этот. Цепочку разворачиваем не глубже трёх
    шагов: склейка склейки — уже подозрительно, а цикл повесил бы сборщик."""
    seen: set[int] = set()
    for _ in range(3):
        if tag.alias_of is None or tag.alias_of in seen:
            return tag
        seen.add(tag.id)
        target = await s.get(Tag, tag.alias_of)
        if target is None:
            return tag
        tag = target
    return tag


async def ensure_tag(s: AsyncSession, slug: str, title: str, kind: str) -> Tag:
    """Тег по канону: находит существующий (с учётом склеек) либо заводит новый."""
    tag = await tag_by_slug(s, slug)
    if tag is None:
        tag = Tag(slug=slug, title=title[:64], kind=kind)
        s.add(tag)
        await s.flush()
        return tag
    if not tag.title and title:
        tag.title = title[:64]
    return await _canonical(s, tag)


async def set_item_tags(
    s: AsyncSession, news_id: int, entries: list[tuple[str, str, str]]
) -> list[Tag]:
    """Проставляет новости теги (slug, title, kind), заменяя прежние."""
    await s.execute(delete(NewsTag).where(NewsTag.news_id == news_id))
    out: list[Tag] = []
    linked: set[int] = set()
    for slug, title, kind in entries:
        tag = await ensure_tag(s, slug, title, kind)
        if tag.id in linked:
            continue  # два синонима склеились в один тег
        linked.add(tag.id)
        tag.uses += 1
        s.add(NewsTag(news_id=news_id, tag_id=tag.id))
        out.append(tag)
    await s.flush()
    return out


async def tags_for_items(
    s: AsyncSession, news_ids: list[int], with_hidden: bool = False
) -> dict[int, list[Tag]]:
    """Теги пачки новостей одним запросом — иначе список из пяти новостей
    превращается в пять запросов на каждой перелистанной странице."""
    if not news_ids:
        return {}
    q = (
        select(NewsTag.news_id, Tag)
        .join(Tag, Tag.id == NewsTag.tag_id)
        .where(NewsTag.news_id.in_(news_ids))
    )
    if not with_hidden:
        q = q.where(Tag.hidden.is_(False))
    out: dict[int, list[Tag]] = {}
    for news_id, tag in (await s.execute(q.order_by(NewsTag.id))).all():
        out.setdefault(news_id, []).append(tag)
    return out


async def tags_page(
    s: AsyncSession,
    limit: int,
    offset: int = 0,
    kind: str | None = None,
    with_hidden: bool = False,
) -> list[Tag]:
    """Справочник тегов: сначала частые, дальше по алфавиту."""
    q = select(Tag).where(Tag.alias_of.is_(None))
    if not with_hidden:
        q = q.where(Tag.hidden.is_(False))
    if kind:
        q = q.where(Tag.kind == kind)
    q = q.order_by(Tag.uses.desc(), Tag.slug).limit(limit).offset(offset)
    return list((await s.execute(q)).scalars().all())


async def count_tags(
    s: AsyncSession, kind: str | None = None, with_hidden: bool = False
) -> int:
    q = select(func.count(Tag.id)).where(Tag.alias_of.is_(None))
    if not with_hidden:
        q = q.where(Tag.hidden.is_(False))
    if kind:
        q = q.where(Tag.kind == kind)
    return (await s.execute(q)).scalar_one()


async def tags_since(s: AsyncSession, since: datetime, limit: int = 40) -> list[Tag]:
    """Теги, встречавшиеся за период, — по убыванию числа новостей.

    Именно они годятся для выбора: справочник помнит всё, что попадалось за
    месяцы, а фильтровать человек хочет то, что видит сегодня.
    """
    counts = (
        select(NewsTag.tag_id, func.count(NewsTag.id).label("n"))
        .join(NewsItem, NewsItem.id == NewsTag.news_id)
        .where(NewsItem.published_at >= since)
        .group_by(NewsTag.tag_id)
        .subquery()
    )
    q = (
        select(Tag)
        .join(counts, counts.c.tag_id == Tag.id)
        .where(Tag.hidden.is_(False))
        .order_by(counts.c.n.desc(), Tag.slug)
        .limit(limit)
    )
    return list((await s.execute(q)).scalars().all())


async def tags_by_ids(s: AsyncSession, tag_ids) -> list[Tag]:
    ids = list(tag_ids)
    if not ids:
        return []
    return list(
        (await s.execute(select(Tag).where(Tag.id.in_(ids)).order_by(Tag.slug)))
        .scalars().all()
    )


async def refresh_tag_uses(s: AsyncSession) -> None:
    """Пересчитывает «на скольких новостях стоит тег» по факту связей."""
    counter = (
        select(func.count(NewsTag.id))
        .where(NewsTag.tag_id == Tag.id)
        .scalar_subquery()
    )
    await s.execute(update(Tag).where(Tag.alias_of.is_(None)).values(uses=counter))


async def purge_unused_tags(s: AsyncSession) -> int:
    """Удаляет теги, за которые больше ничего не держится.

    Синонимы и теги, на которые у кого-то стоит фильтр, остаются: без них
    «скрыть kubernetes» превратилось бы в фильтр по несуществующему id.
    """
    used = select(Filter.ref_id).where(Filter.kind == FILTER_TAG)
    aliased = select(Tag.alias_of).where(Tag.alias_of.is_not(None))
    return (
        await s.execute(
            delete(Tag).where(
                Tag.uses == 0,
                Tag.alias_of.is_(None),
                Tag.id.notin_(used),
                Tag.id.notin_(aliased),
                ~select(NewsTag.id).where(NewsTag.tag_id == Tag.id).exists(),
            )
        )
    ).rowcount or 0


async def merge_tags(s: AsyncSession, src_id: int, dst_id: int) -> int:
    """Склеивает тег src в dst: связи переезжают, сам тег становится синонимом.

    Тег не удаляется намеренно: на него могут стоять фильтры пользователей, и
    строка-синоним даёт им доехать до нового тега вместо тихой пропажи.
    """
    if src_id == dst_id:
        return 0
    src = await s.get(Tag, src_id)
    dst = await s.get(Tag, dst_id)
    if src is None or dst is None:
        return 0
    known = set(
        (
            await s.execute(select(NewsTag.news_id).where(NewsTag.tag_id == dst_id))
        ).scalars().all()
    )
    moved = 0
    rows = (
        await s.execute(select(NewsTag).where(NewsTag.tag_id == src_id))
    ).scalars().all()
    for row in rows:
        if row.news_id in known:
            await s.delete(row)
            continue
        row.tag_id = dst_id
        known.add(row.news_id)
        moved += 1
    dst.uses += moved
    src.uses = 0
    src.alias_of = dst_id
    src.hidden = True
    await s.execute(
        update(Filter)
        .where(Filter.kind == FILTER_TAG, Filter.ref_id == src_id)
        .values(ref_id=dst_id)
    )
    await s.flush()
    return moved


# --- Саммари тем ---


async def save_summary(
    s: AsyncSession,
    topic_id: int,
    language: str,
    text: str,
    news_count: int = 0,
    period_hours: int = 24,
) -> None:
    row = (
        await s.execute(
            select(TopicSummary).where(
                TopicSummary.topic_id == topic_id, TopicSummary.language == language
            )
        )
    ).scalar_one_or_none()
    now = utcnow()
    if row is None:
        s.add(
            TopicSummary(
                topic_id=topic_id,
                language=language,
                text=text,
                news_count=news_count,
                period_hours=period_hours,
                built_at=now,
            )
        )
    else:
        row.text = text
        row.news_count = news_count
        row.period_hours = period_hours
        row.built_at = now
    await s.flush()


async def summaries(s: AsyncSession, language: str) -> dict[int, TopicSummary]:
    rows = (
        await s.execute(
            select(TopicSummary).where(TopicSummary.language == language)
        )
    ).scalars().all()
    return {row.topic_id: row for row in rows}


async def drop_summaries(s: AsyncSession, topic_id: int | None = None) -> int:
    q = delete(TopicSummary)
    if topic_id is not None:
        q = q.where(TopicSummary.topic_id == topic_id)
    return (await s.execute(q)).rowcount or 0


async def prune_summaries(s: AsyncSession, keep_ids) -> int:
    """Убирает фразы тем, по которым за период новостей уже нет.

    Иначе раздел, замолчавший неделю назад, продолжал бы показывать позапрошлое
    саммари — а это ровно та ошибка, которую труднее всего заметить.
    """
    ids = list(keep_ids) or [DAY_SUMMARY]
    return (
        await s.execute(delete(TopicSummary).where(TopicSummary.topic_id.notin_(ids)))
    ).rowcount or 0


# --- Площадки ---


async def get_feed(s: AsyncSession, feed_id: int) -> Feed | None:
    return await s.get(Feed, feed_id)


async def feed_for_chat(s: AsyncSession, chat_id: int) -> Feed | None:
    """Площадка чата. Берём самую раннюю: на один чат их должно быть не больше
    одной, но переезд группы в супергруппу может свести две в одну — падать
    из-за этого посреди публикации нельзя."""
    return (
        await s.execute(
            select(Feed).where(Feed.chat_id == chat_id).order_by(Feed.id).limit(1)
        )
    ).scalar_one_or_none()


async def feeds_for_chat(s: AsyncSession, chat_id: int) -> list[Feed]:
    return list(
        (
            await s.execute(
                select(Feed).where(Feed.chat_id == chat_id).order_by(Feed.id)
            )
        ).scalars().all()
    )


async def merge_feed_sent(s: AsyncSession, src_id: int, dst_id: int) -> None:
    """Переносит историю отправок перед удалением дубля площадки, иначе уже
    показанные новости уйдут в чат повторно."""
    known = await sent_ids(s, dst_id)
    for news_id in await sent_ids(s, src_id):
        if news_id not in known:
            s.add(FeedSent(feed_id=dst_id, news_id=news_id))
    await s.flush()


async def move_feed_to_chat(s: AsyncSession, feed_id: int, chat_id: int) -> int:
    """Переносит площадку в новый чат. Если там уже есть площадка — сливает в
    неё историю и убирает дубль. Возвращает id той, что осталась."""
    feed = await s.get(Feed, feed_id)
    if feed is None:
        return feed_id
    existing = await feed_for_chat(s, chat_id)
    if existing is not None and existing.id != feed_id:
        await merge_feed_sent(s, feed_id, existing.id)
        if feed.thread_id and not existing.thread_id:
            existing.thread_id = feed.thread_id
        await s.execute(delete(Feed).where(Feed.id == feed_id))
        return existing.id
    feed.chat_id = chat_id
    return feed_id


async def create_feed(
    s: AsyncSession,
    chat_id: int,
    owner_id: int,
    kind: str,
    chat_title: str = "",
    topic_ids: list[int] | None = None,
    thread_id: int | None = None,
) -> Feed:
    feed = Feed(
        chat_id=chat_id,
        owner_id=owner_id,
        kind=kind,
        chat_title=chat_title,
        thread_id=thread_id,
    )
    s.add(feed)
    await s.flush()
    for tid in topic_ids or []:
        s.add(FeedTopic(feed_id=feed.id, topic_id=tid))
    await s.flush()
    # объект только что создан: без refresh обращение к feed.topics ушло бы
    # в синхронный lazy-load, недоступный async-драйверу (MissingGreenlet)
    await s.refresh(feed, attribute_names=["topics"])
    return feed


async def user_feeds(s: AsyncSession, user_id: int) -> list[Feed]:
    return list(
        (
            await s.execute(
                select(Feed).where(Feed.owner_id == user_id).order_by(Feed.id)
            )
        ).scalars().all()
    )


async def all_feeds(s: AsyncSession, kind: str | None = None) -> list[Feed]:
    q = select(Feed)
    if kind:
        q = q.where(Feed.kind == kind)
    return list((await s.execute(q.order_by(Feed.id))).scalars().all())


async def delete_feed(s: AsyncSession, feed_id: int) -> None:
    await s.execute(delete(Feed).where(Feed.id == feed_id))
    # у filters нет внешнего ключа на площадку (таблица общая с фильтрами
    # пользователей) — чистим сами, иначе набор переедет к будущей площадке
    await s.execute(
        delete(Filter).where(Filter.scope == SCOPE_FEED, Filter.scope_id == feed_id)
    )


async def due_feeds(s: AsyncSession, now: datetime) -> list[Feed]:
    return list(
        (
            await s.execute(
                select(Feed).where(
                    Feed.enabled.is_(True),
                    Feed.next_run_at.is_not(None),
                    Feed.next_run_at <= now,
                )
            )
        ).scalars().all()
    )


async def toggle_feed_topic(s: AsyncSession, feed_id: int, topic_id: int) -> bool:
    """Переключает тему площадки. True — тема включена после вызова."""
    row = (
        await s.execute(
            select(FeedTopic).where(
                FeedTopic.feed_id == feed_id, FeedTopic.topic_id == topic_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        s.add(FeedTopic(feed_id=feed_id, topic_id=topic_id))
        await s.flush()
        return True
    await s.delete(row)
    await s.flush()
    return False


async def feed_topic_ids(s: AsyncSession, feed_id: int) -> list[int]:
    return list(
        (
            await s.execute(
                select(FeedTopic.topic_id)
                .where(FeedTopic.feed_id == feed_id)
                .order_by(FeedTopic.id)
            )
        ).scalars().all()
    )


async def feed_topics(s: AsyncSession, feed_id: int) -> list[Topic]:
    rows = (
        await s.execute(
            select(FeedTopic).where(FeedTopic.feed_id == feed_id).order_by(FeedTopic.id)
        )
    ).scalars().all()
    return [r.topic for r in rows if r.topic is not None]


# --- История отправок ---


async def sent_ids(s: AsyncSession, feed_id: int) -> set[int]:
    return set(
        (
            await s.execute(select(FeedSent.news_id).where(FeedSent.feed_id == feed_id))
        ).scalars().all()
    )


async def mark_sent(s: AsyncSession, feed_id: int, news_ids: list[int]) -> None:
    if not news_ids:
        return
    known = await sent_ids(s, feed_id)
    for nid in news_ids:
        if nid not in known:
            s.add(FeedSent(feed_id=feed_id, news_id=nid))
    await s.flush()


async def prune_sent(s: AsyncSession, before: datetime) -> None:
    await s.execute(delete(FeedSent).where(FeedSent.created_at < before))


# --- Сводная статистика ---


async def stats(s: AsyncSession, since: datetime) -> dict:
    async def count(model, *where):
        q = select(func.count()).select_from(model)
        for w in where:
            q = q.where(w)
        return (await s.execute(q)).scalar_one()

    pending_topics = await count(TopicRequest, TopicRequest.status == "pending")
    pending_sources = await count(SourceRequest, SourceRequest.status == "pending")
    return {
        "news_period": await count(NewsItem, NewsItem.published_at >= since),
        "news_total": await count(NewsItem),
        "topics_global": await count(Topic, Topic.owner_id == GLOBAL),
        "topics_personal": await count(Topic, Topic.owner_id != GLOBAL),
        "tags": await count(Tag, Tag.alias_of.is_(None), Tag.hidden.is_(False)),
        "sources_on": await count(Source, Source.enabled.is_(True)),
        "sources_bad": await count(Source, Source.last_error.is_not(None)),
        "feeds": await count(Feed),
        "feeds_on": await count(Feed, Feed.enabled.is_(True)),
        "users": await count(User),
        "pending_topics": pending_topics,
        "pending_sources": pending_sources,
        "pending": pending_topics + pending_sources,
        "unclassified": await count(NewsItem, NewsItem.classified.is_(False)),
        "unread": await count(NewsItem, NewsItem.read_state == READ_NEW),
    }
