"""Мелкие миграции схемы.

`Base.metadata.create_all` умеет только создавать таблицы целиком: колонку,
добавленную после первого запуска, он в существующей базе не заведёт, а
Alembic на проект такого размера — лишний слой. Поэтому недостающие колонки
дописываются здесь, по одному идемпотентному ALTER на каждую.

Типы в DDL выбираются так, чтобы одинаково понимались и Postgres на проде, и
SQLite в офлайн-проверке: TEXT, VARCHAR(n), BIGINT, INTEGER. Колонок с датой
здесь намеренно нет — TIMESTAMPTZ и TIMESTAMP означают в этих двух базах
разное, и колонка приехала бы наивной там, где код ждёт время с зоной.
"""
import logging

from sqlalchemy import inspect

log = logging.getLogger(__name__)

# (таблица, колонка, тип, чем заполнить старые строки) — только добавление,
# ничего разрушающего. Заполнение выполняется один раз, сразу после ALTER.
NEW_COLUMNS: tuple[tuple[str, str, str, str], ...] = (
    ("feeds", "language", "VARCHAR(32)", ""),
    ("feeds", "thread_id", "BIGINT", ""),
    ("sources", "added_by", "BIGINT", "UPDATE sources SET added_by = 0"),
    ("news_items", "headline", "TEXT", "UPDATE news_items SET headline = ''"),
    ("news_items", "article", "TEXT", "UPDATE news_items SET article = ''"),
    # Архиву вычитывание не нужно: старые новости уже разобраны, а те, что не
    # успели, дойдут до ссылки в общем порядке. Иначе первый же запуск после
    # обновления пошёл бы качать всю базу.
    (
        "news_items",
        "read_state",
        "VARCHAR(8)",
        "UPDATE news_items SET read_state = CASE WHEN classified THEN 'skip' "
        "ELSE 'new' END WHERE read_state IS NULL",
    ),
    ("news_items", "read_error", "VARCHAR(200)", ""),
)

# (таблица, имя индекса, колонки) — для колонок, добавленных выше: create_all
# заводит индексы только вместе с новой таблицей.
NEW_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("news_items", "ix_news_items_read_state", "read_state"),
)


def apply(sync_conn) -> None:
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    for table, column, ddl, backfill in NEW_COLUMNS:
        if table not in tables:
            continue  # таблицу только что создал create_all — колонка уже есть
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column in existing:
            continue
        sync_conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        if backfill:
            sync_conn.exec_driver_sql(backfill)
        log.info("Схема: в таблицу %s добавлена колонка %s", table, column)
    for table, name, columns in NEW_INDEXES:
        if table not in tables:
            continue
        sync_conn.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})"
        )
