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
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(256))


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
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    importance: Mapped[int] = mapped_column(Integer, default=3)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    classified: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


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
