"""Мелкие миграции схемы.

`Base.metadata.create_all` умеет только создавать таблицы целиком: колонку,
добавленную после первого запуска, он в существующей базе не заведёт, а
Alembic на проект такого размера — лишний слой. Поэтому недостающие колонки
дописываются здесь, по одному идемпотентному ALTER на каждую.
"""
import logging

from sqlalchemy import inspect

log = logging.getLogger(__name__)

# (таблица, колонка, тип) — только добавление, ничего разрушающего
NEW_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("feeds", "language", "VARCHAR(32)"),
    ("feeds", "thread_id", "BIGINT"),
)


def apply(sync_conn) -> None:
    inspector = inspect(sync_conn)
    tables = set(inspector.get_table_names())
    for table, column, ddl in NEW_COLUMNS:
        if table not in tables:
            continue  # таблицу только что создал create_all — колонка уже есть
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column in existing:
            continue
        sync_conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        log.info("Схема: в таблицу %s добавлена колонка %s", table, column)
