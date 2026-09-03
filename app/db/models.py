from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

GLOBAL = 0  # owner_id темы: 0 = общий пул админа, иначе id пользователя

# Состояния вычитывания новости по ссылке (NewsItem.read_state)
READ_NEW = "new"
READ_OK = "ok"
READ_FAIL = "fail"
READ_SKIP = "skip"

# Фильтры ленты (Filter): чьи и на что
SCOPE_USER = "user"
SCOPE_FEED = "feed"
FILTER_SOURCE = "source"
FILTER_TAG = "tag"
MODE_EXCLUDE = "exclude"
MODE_INCLUDE = "include"

DAY_SUMMARY = 0  # topic_id саммари, которое про весь выпуск, а не про раздел


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram user id
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Setting(Base):
    """Параметры, правящиеся из бота (см. app/params.py)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Topic(Base):
    """Тема новостей. owner_id = 0 — общий пул (задаёт админ), иначе личная тема."""

    __tablename__ = "topics"
    __table_args__ = (UniqueConstraint("slug", "owner_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(48), index=True)
    title: Mapped[str] = mapped_column(String(64))
    emoji: Mapped[str] = mapped_column(String(8), default="")
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, default=GLOBAL, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def is_global(self) -> bool:
        return self.owner_id == GLOBAL

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.title}".strip()


class TopicRequest(Base):
    """Заявка пользователя на добавление личной темы в общий пул."""

    __tablename__ = "topic_requests"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    topic_id: Mapped[int | None] = mapped_column(
        ForeignKey("topics.id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(String(64))
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_by: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Source(Base):
    """Источник новостей: RSS/Atom-лента или публичный Telegram-канал."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8), default="rss")  # rss | tg
    url: Mapped[str] = mapped_column(String(512), unique=True)   # URL ленты либо @username
    title: Mapped[str] = mapped_column(String(128), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # кто предложил источник; 0 — завёл админ или стартовое наполнение
    added_by: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(256))


class SourceRequest(Base):
    """Заявка пользователя на новый источник — зеркало TopicRequest.

    Источник, в отличие от личной темы, до одобрения не заводится совсем:
    опрашивать чужой адрес по первой просьбе бот не должен.
    """

    __tablename__ = "source_requests"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(String(8), default="rss")  # rss | tg
    url: Mapped[str] = mapped_column(String(512))
    title: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_by: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("sources.id", ondelete="SET NULL")
    )


class NewsItem(Base):
    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("sources.id", ondelete="SET NULL"), index=True
    )
    source_title: Mapped[str] = mapped_column(String(128), default="")
    url: Mapped[str] = mapped_column(Text)
    url_hash: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    title_hash: Mapped[str] = mapped_column(String(40), index=True)
    title: Mapped[str] = mapped_column(Text)          # заголовок источника
    headline: Mapped[str] = mapped_column(Text, default="")  # заголовок от бота
    body: Mapped[str] = mapped_column(Text, default="")      # анонс из ленты
    article: Mapped[str] = mapped_column(Text, default="")   # текст по ссылке
    summary: Mapped[str] = mapped_column(Text, default="")
    importance: Mapped[int] = mapped_column(Integer, default=3)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # new — ещё не ходили по ссылке, ok — текст вычитан, fail — не отдался,
    # skip — ходить незачем (Telegram-пост, выключенное вычитывание, архив)
    read_state: Mapped[str] = mapped_column(String(8), default=READ_NEW, index=True)
    read_error: Mapped[str | None] = mapped_column(String(200))
    classified: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    @property
    def display_title(self) -> str:
        """Заголовок для показа: свой, а если бот его не написал — источника."""
        return (self.headline or "").strip() or self.title

    @property
    def full_text(self) -> str:
        """Текст для разбора: вычитанная статья, иначе анонс из ленты."""
        return (self.article or "").strip() or (self.body or "")


class NewsTopic(Base):
    __tablename__ = "news_topics"
    __table_args__ = (UniqueConstraint("news_id", "topic_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    news_id: Mapped[int] = mapped_column(
        ForeignKey("news_items.id", ondelete="CASCADE"), index=True
    )
    topic_id: Mapped[int] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE"), index=True
    )


class Tag(Base):
    """Тег новости: технология, инструмент, методология или роль.

    Второй, мелкий уровень разметки под темой. Словарь растёт сам: теги
    предлагает ИИ при разборе, а app/tags.py приводит их к канону. Админ потом
    прячет мусор и склеивает синонимы — через alias_of, чтобы уже проставленные
    фильтры пользователей не осыпались вместе с исчезнувшим тегом.
    """

    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(64), default="")
    kind: Mapped[str] = mapped_column(String(8), default="tech")  # tech|tool|method|role
    uses: Mapped[int] = mapped_column(Integer, default=0)   # на скольких новостях
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    alias_of: Mapped[int | None] = mapped_column(
        ForeignKey("tags.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def label(self) -> str:
        return self.title or self.slug


class NewsTag(Base):
    __tablename__ = "news_tags"
    __table_args__ = (UniqueConstraint("news_id", "tag_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    news_id: Mapped[int] = mapped_column(
        ForeignKey("news_items.id", ondelete="CASCADE"), index=True
    )
    tag_id: Mapped[int] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), index=True
    )


class Filter(Base):
    """Что не показывать (или что показывать только) — у пользователя и у площадки.

    Таблица одна на оба случая: правила разрешения фильтра общие, различается
    только владелец, а две почти одинаковые таблицы означали бы и два комплекта
    почти одинаковых запросов. Внешнего ключа на площадку поэтому нет —
    repo.delete_feed убирает её фильтры сам.

    mode=exclude — вычесть из ленты; mode=include — оставить только это (если
    include-строк по тегам нет, ограничения нет вовсе).
    """

    __tablename__ = "filters"
    __table_args__ = (UniqueConstraint("scope", "scope_id", "kind", "ref_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(4), index=True)   # user | feed
    scope_id: Mapped[int] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(String(6))                # source | tag
    ref_id: Mapped[int] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String(8), default="exclude")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TopicSummary(Base):
    """Саммари темы за период, посчитанное один раз после разбора всех новостей.

    Раньше обзорные фразы собирались при публикации, и каждая площадка платила
    за свой запрос к ИИ — притом что рассказывают они об одном и том же дне.
    Теперь фраза считается по всей ленте сразу после сбора и лежит здесь;
    площадка её только берёт, а при своём языке — переводит и кладёт обратно
    строкой с другим language.

    topic_id = DAY_SUMMARY (0) — фраза про весь выпуск, а не про раздел.
    """

    __tablename__ = "topic_summaries"
    __table_args__ = (UniqueConstraint("topic_id", "language"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    topic_id: Mapped[int] = mapped_column(Integer, index=True)
    language: Mapped[str] = mapped_column(String(32), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    news_count: Mapped[int] = mapped_column(Integer, default=0)
    period_hours: Mapped[int] = mapped_column(Integer, default=24)
    built_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class Feed(Base):
    """Площадка публикации: личная сводка (kind=dm) либо чат/канал (kind=chat)."""

    __tablename__ = "feeds"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    # топик форума (message_thread_id); None — общий поток чата
    thread_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_title: Mapped[str] = mapped_column(String(256), default="")
    kind: Mapped[str] = mapped_column(String(8), default="chat")  # dm | chat
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    times: Mapped[str] = mapped_column(String(64), default="09:00")   # CSV ЧЧ:ММ
    days: Mapped[str] = mapped_column(String(20), default="0,1,2,3,4,5,6")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    period_hours: Mapped[int | None] = mapped_column(Integer)      # None = общий параметр
    items_per_topic: Mapped[int | None] = mapped_column(Integer)   # None = общий параметр
    header: Mapped[str | None] = mapped_column(String(128))        # None = общий параметр
    footer: Mapped[str | None] = mapped_column(Text)               # None = общий параметр
    language: Mapped[str | None] = mapped_column(String(32))       # None = общий параметр
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    topics: Mapped[list["FeedTopic"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )


class FeedTopic(Base):
    __tablename__ = "feed_topics"
    __table_args__ = (UniqueConstraint("feed_id", "topic_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    feed_id: Mapped[int] = mapped_column(
        ForeignKey("feeds.id", ondelete="CASCADE"), index=True
    )
    topic_id: Mapped[int] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE")
    )

    topic: Mapped[Topic] = relationship(lazy="joined")


class FeedSent(Base):
    """Что уже уходило в площадку — чтобы не повторять новости между выпусками."""

    __tablename__ = "feed_sent"
    __table_args__ = (UniqueConstraint("feed_id", "news_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    feed_id: Mapped[int] = mapped_column(
        ForeignKey("feeds.id", ondelete="CASCADE"), index=True
    )
    news_id: Mapped[int] = mapped_column(
        ForeignKey("news_items.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
