"""Операции с БД. Каждая функция принимает открытую AsyncSession."""
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    GLOBAL,
    Feed,
    FeedSent,
    FeedTopic,
    NewsItem,
    NewsTopic,
    Source,
    Topic,
    TopicRequest,
    User,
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


async def create_source(s: AsyncSession, kind: str, url: str, title: str) -> Source:
    src = Source(kind=kind, url=url, title=title)
    s.add(src)
    await s.flush()
    return src


async def delete_source(s: AsyncSession, source_id: int) -> None:
    await s.execute(delete(Source).where(Source.id == source_id))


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


async def unclassified_items(s: AsyncSession, limit: int) -> list[NewsItem]:
    return list(
        (
            await s.execute(
                select(NewsItem)
                .where(NewsItem.classified.is_(False))
                .order_by(NewsItem.id)
                .limit(limit)
            )
        ).scalars().all()
    )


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
) -> int:
    """Сколько новостей темы за период. exclude_ids — те же исключения, что и
    у items_for_topic: иначе выпуск обещает новости, которые уже показаны."""
    q = (
        select(func.count(NewsItem.id))
        .join(NewsTopic, NewsTopic.news_id == NewsItem.id)
        .where(NewsTopic.topic_id == topic_id, NewsItem.published_at >= since)
    )
    if exclude_ids:
        q = q.where(NewsItem.id.notin_(exclude_ids))
    return (await s.execute(q)).scalar_one()


async def items_for_topic(
    s: AsyncSession,
    topic_id: int,
    since: datetime,
    limit: int,
    offset: int = 0,
    by_importance: bool = False,
    exclude_ids: set[int] | None = None,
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
    q = q.order_by(*order).limit(limit).offset(offset)
    return list((await s.execute(q)).scalars().all())


async def latest_items(s: AsyncSession, since: datetime, limit: int, offset: int = 0):
    return list(
        (
            await s.execute(
                select(NewsItem)
                .where(NewsItem.published_at >= since)
                .order_by(NewsItem.published_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).scalars().all()
    )


async def count_since(s: AsyncSession, since: datetime) -> int:
    return (
        await s.execute(
            select(func.count(NewsItem.id)).where(NewsItem.published_at >= since)
        )
    ).scalar_one()


async def purge_items_before(s: AsyncSession, before: datetime) -> int:
    result = await s.execute(delete(NewsItem).where(NewsItem.published_at < before))
    return result.rowcount or 0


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

    return {
        "news_period": await count(NewsItem, NewsItem.published_at >= since),
        "news_total": await count(NewsItem),
        "topics_global": await count(Topic, Topic.owner_id == GLOBAL),
        "topics_personal": await count(Topic, Topic.owner_id != GLOBAL),
        "sources_on": await count(Source, Source.enabled.is_(True)),
        "sources_bad": await count(Source, Source.last_error.is_not(None)),
        "feeds": await count(Feed),
        "feeds_on": await count(Feed, Feed.enabled.is_(True)),
        "users": await count(User),
        "pending": await count(TopicRequest, TopicRequest.status == "pending"),
        "unclassified": await count(NewsItem, NewsItem.classified.is_(False)),
    }
